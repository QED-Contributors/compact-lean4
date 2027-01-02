/*
 * Cross-platform early pre-mapper and memory telemetry helper for compact-lean4.
 *
 * Maps `bundle.bin` read-only at its fixed virtual address BEFORE Lean initializes
 * its allocator or task manager (zero page faults on file payload, zero overwrites).
 * Retries up to 5 fresh execv() attempts on VA collision before returning exit 75
 * so the wrapper can fall back to stock `lean`.
 *
 * Licensed under the Apache License, Version 2.0.
 */

#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#include <mach/mach.h>
#else
/* Use _POSIX_C_SOURCE + _DEFAULT_SOURCE (not _GNU_SOURCE) so glibc 2.38+
 * keeps classic strtol/strtoull/sscanf symbols compatible with Lean's bundled libc. */
#define _POSIX_C_SOURCE 200809L
#define _DEFAULT_SOURCE
#endif

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <lean/lean.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#define MAX_META_BYTES (1024U * 1024U)

typedef struct {
    int      ready;
    int      is_fork;
    int      lock_fd;
    char     bundle_dir[4096];
    char     bundle_path[4096];
    char     incr_path[4096];
    char     meta_path[4096];
    uint64_t bundle_base;
    uint64_t bundle_size;
    uint64_t incr_base;
    uint64_t incr_size;
} PremapState;

static PremapState g_pm;

static char *read_file_bounded(const char *path, size_t max_bytes) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) return NULL;
    struct stat st;
    if (fstat(fd, &st) < 0 || !S_ISREG(st.st_mode) || st.st_size <= 0 || (uint64_t)st.st_size > (uint64_t)max_bytes) {
        close(fd);
        return NULL;
    }
    size_t cap = (size_t)st.st_size + 1;
    char *buf = (char *)malloc(cap);
    if (!buf) {
        close(fd);
        return NULL;
    }
    size_t got = 0;
    while (got < cap - 1) {
        ssize_t n = read(fd, buf + got, cap - 1 - got);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) {
            free(buf);
            close(fd);
            return NULL;
        }
        if (n == 0) break;
        got += (size_t)n;
    }
    char extra;
    ssize_t more;
    do { more = read(fd, &extra, 1); } while (more < 0 && errno == EINTR);
    close(fd);
    if (more > 0 || got == 0) {
        free(buf);
        return NULL; /* Reject growing/truncated or empty metadata */
    }
    buf[got] = '\0';
    return buf;
}

static int json_get_u64(const char *json, const char *key, uint64_t *out) {
    char pat[128];
    int pn = snprintf(pat, sizeof(pat), "\"%s\"", key);
    if (pn <= 0 || (size_t)pn >= sizeof(pat)) return 0;
    const char *p = json;
    while ((p = strstr(p, pat)) != NULL) {
        const char *q = p + (size_t)pn;
        while (*q == ' ' || *q == '\t' || *q == '\r' || *q == '\n') q++;
        if (*q != ':') {
            p = q;
            continue;
        }
        q++;
        while (*q == ' ' || *q == '\t' || *q == '\r' || *q == '\n') q++;
        int quoted = 0;
        if (*q == '"') { quoted = 1; q++; }
        if (*q == '-' || *q == '+' || *q == '\0') return 0;
        errno = 0;
        char *end = NULL;
        unsigned long long v = strtoull(q, &end, 0);
        if (errno != 0 || end == q) return 0;
        if (quoted) {
            if (*end != '"') return 0;
            end++;
        }
        while (*end == ' ' || *end == '\t' || *end == '\r' || *end == '\n') end++;
        if (*end != ',' && *end != '}' && *end != '\0') return 0;
        *out = (uint64_t)v;
        return 1;
    }
    return 0;
}

static void *map_fixed_no_overwrite(int fd, uint64_t base, uint64_t len, int prot) {
    int flags = MAP_PRIVATE;
#if defined(__linux__) && !defined(MAP_FIXED_NOREPLACE)
#define MAP_FIXED_NOREPLACE 0x100000
#endif
#if defined(MAP_FIXED_NOREPLACE)
    flags |= MAP_FIXED_NOREPLACE;
#endif
    void *addr = mmap((void *)(uintptr_t)base, (size_t)len, prot, flags, fd, 0);
    if (addr == MAP_FAILED) return MAP_FAILED;
    if ((uint64_t)(uintptr_t)addr != base) {
        munmap(addr, (size_t)len);
        errno = EEXIST;
        return MAP_FAILED;
    }
    return addr;
}

static int probe_range_free(uint64_t base, uint64_t len) {
    int flags = MAP_PRIVATE | MAP_ANONYMOUS;
#if defined(MAP_FIXED_NOREPLACE)
    flags |= MAP_FIXED_NOREPLACE;
#endif
    void *addr = mmap((void *)(uintptr_t)base, (size_t)len, PROT_NONE, flags, -1, 0);
    if (addr == MAP_FAILED) return 0;
    int ok = ((uint64_t)(uintptr_t)addr == base);
    munmap(addr, (size_t)len);
    return ok;
}

static void close_lock_fd(void) {
    if (g_pm.lock_fd >= 0) {
        close(g_pm.lock_fd);
        g_pm.lock_fd = -1;
    }
}

static void maybe_retry_exec(char **argv) {
    close_lock_fd();
    const char *v = getenv("COMPACT_RETRY");
    int retry = v ? atoi(v) : 0;
    if (retry >= 0 && retry < 5) {
        char next[16];
        snprintf(next, sizeof(next), "%d", retry + 1);
        setenv("COMPACT_RETRY", next, 1);
        execvp(argv[0], argv);
    }
}

static int join_path(char *dst, size_t cap, const char *dir, const char *name) {
    int n = snprintf(dst, cap, "%s/%s", dir, name);
    return (n > 0 && (size_t)n < cap);
}

static int check_olean_header_mode(const char *path, uint64_t expected_size, uint64_t expected_base, int allow_v2) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) return 0;
    struct stat st;
    if (fstat(fd, &st) < 0 || !S_ISREG(st.st_mode) || (uint64_t)st.st_size != expected_size || expected_size < 104) {
        close(fd);
        return 0;
    }
    uint8_t hdr[104];
    size_t got = 0;
    while (got < sizeof(hdr)) {
        ssize_t nr = read(fd, hdr + got, sizeof(hdr) - got);
        if (nr < 0 && errno == EINTR) continue;
        if (nr <= 0) break;
        got += (size_t)nr;
    }
    close(fd);
    if (got < 104 || memcmp(hdr, "olean", 5) != 0) return 0;
    if (hdr[5] != 3 && !(allow_v2 && hdr[5] == 2)) return 0;
    uint64_t base = 0;
    memcpy(&base, hdr + 80, 8);
    return base == expected_base;
}

static int check_olean_v3_header(const char *path, uint64_t expected_size, uint64_t expected_base) {
    return check_olean_header_mode(path, expected_size, expected_base, 0);
}

int compact_premap_early(int argc, char **argv) {
    memset(&g_pm, 0, sizeof(g_pm));
    g_pm.lock_fd = -1;

    const char *bundle_dir = getenv("COMPACT_BUNDLE_DIR");
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--") == 0) {
            break;
        } else if (strcmp(argv[i], "--bundle-dir") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "compact-lean-bin: missing value for --bundle-dir\n");
                return 74;
            }
            bundle_dir = argv[i + 1];
            i++;
        } else if (strcmp(argv[i], "fork") == 0) {
            g_pm.is_fork = 1;
        }
    }
    if (!bundle_dir || !*bundle_dir) {
        fprintf(stderr, "compact-lean-bin: missing --bundle-dir or COMPACT_BUNDLE_DIR\n");
        return 74;
    }
    int dn = snprintf(g_pm.bundle_dir, sizeof(g_pm.bundle_dir), "%s", bundle_dir);
    if (dn <= 0 || (size_t)dn >= sizeof(g_pm.bundle_dir)) return 74;

    if (!join_path(g_pm.meta_path, sizeof(g_pm.meta_path), g_pm.bundle_dir, "bundle.json") ||
        !join_path(g_pm.bundle_path, sizeof(g_pm.bundle_path), g_pm.bundle_dir, "bundle.bin") ||
        !join_path(g_pm.incr_path, sizeof(g_pm.incr_path), g_pm.bundle_dir, "bundled_incr")) {
        return 74;
    }

    /* Hold a shared flock on the generation's .lock file (if present) so concurrent
     * garbage collection never removes this generation while we open and map it. */
    char lock_path[4096];
    if (join_path(lock_path, sizeof(lock_path), g_pm.bundle_dir, ".lock")) {
        int lfd = open(lock_path, O_RDONLY | O_CLOEXEC);
        if (lfd >= 0) {
            if (flock(lfd, LOCK_SH | LOCK_NB) == 0) {
                g_pm.lock_fd = lfd;
            } else {
                close(lfd);
                if (!getenv("COMPACT_QUIET")) fprintf(stderr, "compact-lean: bundle generation is being collected\n");
                return 74;
            }
        }
    }

    char *meta = read_file_bounded(g_pm.meta_path, MAX_META_BYTES);
    if (!meta) {
        if (!getenv("COMPACT_QUIET")) fprintf(stderr, "compact-lean: missing or oversized %s\n", g_pm.meta_path);
        close_lock_fd();
        return 74;
    }
    int meta_ok = (
        json_get_u64(meta, "bundle_base", &g_pm.bundle_base) &&
        json_get_u64(meta, "bundle_size", &g_pm.bundle_size) &&
        json_get_u64(meta, "incr_base", &g_pm.incr_base) &&
        json_get_u64(meta, "incr_size", &g_pm.incr_size) &&
        g_pm.bundle_base != 0 && g_pm.bundle_size >= 104 &&
        g_pm.incr_base != 0 && g_pm.incr_size >= 104 &&
        g_pm.bundle_base <= UINT64_MAX - g_pm.bundle_size &&
        g_pm.incr_base <= UINT64_MAX - g_pm.incr_size &&
        (g_pm.bundle_base + g_pm.bundle_size <= g_pm.incr_base ||
         g_pm.incr_base + g_pm.incr_size <= g_pm.bundle_base)
    );
    free(meta);
    if (!meta_ok) {
        if (!getenv("COMPACT_QUIET")) fprintf(stderr, "compact-lean: invalid metadata in %s\n", g_pm.meta_path);
        close_lock_fd();
        return 74;
    }

    if (!check_olean_v3_header(g_pm.incr_path, g_pm.incr_size, g_pm.incr_base)) {
        if (!getenv("COMPACT_QUIET")) fprintf(stderr, "compact-lean: invalid bundled_incr header\n");
        close_lock_fd();
        return 74;
    }
    if (!check_olean_header_mode(g_pm.bundle_path, g_pm.bundle_size, g_pm.bundle_base, 1)) {
        if (!getenv("COMPACT_QUIET")) fprintf(stderr, "compact-lean: invalid bundle.bin header\n");
        close_lock_fd();
        return 74;
    }

    int bfd = open(g_pm.bundle_path, O_RDONLY);
    if (bfd < 0) {
        if (!getenv("COMPACT_QUIET")) fprintf(stderr, "compact-lean: cannot open %s\n", g_pm.bundle_path);
        close_lock_fd();
        return 74;
    }
    struct stat bst;
    if (fstat(bfd, &bst) < 0 || !S_ISREG(bst.st_mode) || (uint64_t)bst.st_size != g_pm.bundle_size) {
        if (!getenv("COMPACT_QUIET")) fprintf(stderr, "compact-lean: bundle size mismatch\n");
        close(bfd);
        close_lock_fd();
        return 74;
    }

    void *addr = map_fixed_no_overwrite(bfd, g_pm.bundle_base, g_pm.bundle_size, PROT_READ);
    close(bfd);
    if (addr == MAP_FAILED) {
        if (!getenv("COMPACT_QUIET")) {
            fprintf(stderr, "compact-lean: bundle mmap conflict at 0x%" PRIx64 ": %s\n",
                g_pm.bundle_base, strerror(errno));
        }
        maybe_retry_exec(argv);
        close_lock_fd();
        return 75;
    }

    /* Check incr VA range is unoccupied before Lean initializes its heap/allocator. */
    if (!probe_range_free(g_pm.incr_base, g_pm.incr_size)) {
        if (!getenv("COMPACT_QUIET")) {
            fprintf(stderr, "compact-lean: incr VA conflict at 0x%" PRIx64 "\n", g_pm.incr_base);
        }
        munmap(addr, (size_t)g_pm.bundle_size);
        maybe_retry_exec(argv);
        close_lock_fd();
        return 75;
    }

    g_pm.ready = 1;
    return 0;
}

LEAN_EXPORT lean_obj_res compact_get_bundle_region(void) {
    if (!g_pm.ready) {
        return lean_io_result_mk_error(lean_mk_io_user_error(lean_mk_string("bundle not premapped")));
    }
    lean_object *path_obj = lean_mk_string(g_pm.bundle_path);
    /* Lean 4.36 CompactedRegion layout:
     *   objs: filePath(0), root(1)
     *   scalars: size(USize), baseAddr(USize), bufferOffset(USize), isMemoryMapped(Bool) */
    lean_object *cr = lean_alloc_ctor(0, 2, 3 * sizeof(size_t) + 1);
    lean_ctor_set(cr, 0, path_obj);
    uint8_t *first_hdr = (uint8_t *)(uintptr_t)g_pm.bundle_base;
    size_t hdr_off = (first_hdr[5] == 3) ? 104 : 96;
    lean_ctor_set(cr, 1, (lean_object *)(uintptr_t)(g_pm.bundle_base + hdr_off));
    lean_ctor_set_usize(cr, 2, (size_t)g_pm.bundle_size);
    lean_ctor_set_usize(cr, 3, (size_t)g_pm.bundle_base);
    lean_ctor_set_usize(cr, 4, hdr_off);
    lean_ctor_set_uint8(cr, 5 * sizeof(size_t), 1);
    return lean_io_result_mk_ok(cr);
}

LEAN_EXPORT lean_obj_res compact_get_incr_path(void) {
    if (!g_pm.ready) {
        return lean_io_result_mk_error(lean_mk_io_user_error(lean_mk_string("bundle not premapped")));
    }
    return lean_io_result_mk_ok(lean_mk_string(g_pm.incr_path));
}

void compact_sample_mem(uint64_t *rss, uint64_t *rss_max, uint64_t *footprint,
                        uint64_t *peak_footprint, uint64_t *dirty, uint64_t *shared) {
    *rss = *rss_max = *footprint = *peak_footprint = *dirty = *shared = 0;
#if defined(__APPLE__)
    struct mach_task_basic_info info;
    mach_msg_type_number_t count = MACH_TASK_BASIC_INFO_COUNT;
    if (task_info(mach_task_self(), MACH_TASK_BASIC_INFO, (task_info_t)&info, &count) == KERN_SUCCESS) {
        *rss = (uint64_t)info.resident_size;
        *rss_max = (uint64_t)info.resident_size_max;
    }
    struct task_vm_info vm;
    mach_msg_type_number_t vm_count = TASK_VM_INFO_COUNT;
    if (task_info(mach_task_self(), TASK_VM_INFO, (task_info_t)&vm, &vm_count) == KERN_SUCCESS) {
        *footprint = (uint64_t)vm.phys_footprint;
        *peak_footprint = (uint64_t)vm.ledger_phys_footprint_peak;
        *dirty = (uint64_t)vm.internal;
        *shared = (uint64_t)vm.external;
    }
#else
    char line[256];
    FILE *f = fopen("/proc/self/status", "r");
    if (f) {
        while (fgets(line, sizeof(line), f)) {
            unsigned long long kb = 0;
            if (sscanf(line, "VmRSS: %llu kB", &kb) == 1) *rss = (uint64_t)kb * 1024ULL;
            else if (sscanf(line, "VmHWM: %llu kB", &kb) == 1) *rss_max = (uint64_t)kb * 1024ULL;
        }
        fclose(f);
    }
    f = fopen("/proc/self/smaps_rollup", "r");
    if (f) {
        unsigned long long pss_kb = 0, pd_kb = 0, sc_kb = 0;
        while (fgets(line, sizeof(line), f)) {
            unsigned long long kb = 0;
            if (sscanf(line, "Pss: %llu kB", &kb) == 1) pss_kb = kb;
            else if (sscanf(line, "Private_Dirty: %llu kB", &kb) == 1) pd_kb = kb;
            else if (sscanf(line, "Shared_Clean: %llu kB", &kb) == 1) sc_kb = kb;
        }
        fclose(f);
        *footprint = (uint64_t)pss_kb * 1024ULL;
        *peak_footprint = *footprint;
        *dirty = (uint64_t)pd_kb * 1024ULL;
        *shared = (uint64_t)sc_kb * 1024ULL;
    }
#endif
}

LEAN_EXPORT lean_obj_res compact_mem_json(void) {
    uint64_t rss, rss_max, fp, peak_fp, dirty, shared;
    compact_sample_mem(&rss, &rss_max, &fp, &peak_fp, &dirty, &shared);
    char buf[512];
#if defined(__APPLE__)
    snprintf(buf, sizeof(buf),
        "{\"rss_mib\":%.1f,\"rss_max_mib\":%.1f,\"phys_mib\":%.1f,\"peak_phys_mib\":%.1f,\"internal_mib\":%.1f,\"external_mib\":%.1f}",
        rss / 1048576.0, rss_max / 1048576.0, fp / 1048576.0, peak_fp / 1048576.0,
        dirty / 1048576.0, shared / 1048576.0);
#else
    unsigned long vma_count = 0;
    FILE *mf = fopen("/proc/self/maps", "r");
    if (mf) {
        int c;
        while ((c = fgetc(mf)) != EOF) if (c == '\n') vma_count++;
        fclose(mf);
    }
    snprintf(buf, sizeof(buf),
        "{\"rss_mib\":%.1f,\"rss_max_mib\":%.1f,\"pss_mib\":%.1f,\"private_dirty_mib\":%.1f,\"shared_clean_mib\":%.1f,\"vma_count\":%lu}",
        rss / 1048576.0, rss_max / 1048576.0, fp / 1048576.0,
        dirty / 1048576.0, shared / 1048576.0, vma_count);
#endif
    return lean_io_result_mk_ok(lean_mk_string(buf));
}

LEAN_EXPORT lean_obj_res compact_raw_exit(uint32_t code) {
    fflush(stdout);
    fflush(stderr);
    _exit((int)code);
    return lean_io_result_mk_ok(lean_box(0));
}
