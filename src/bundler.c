/*
 * Streaming linear O(N) relocator & bundler for Lean 4.36 CompactedRegions
 * (.olean, .olean.server, .olean.private, .ir.sig, .ir, and .incr).
 *
 * Packs all required dependency regions into a single contiguous read-only
 * bundle file mapped at a fixed virtual base (`--bundle-base`), and relocates
 * the pre-merged header snapshot (.incr) to `--incr-base`.
 *
 * Zero std::unordered_map, zero max_sharing, bounded memory (<64 MiB typical),
 * strict bounds/overflow validation, and fail-closed on unmatched pointers or
 * non-root references to excluded regions.
 *
 * Licensed under the Apache License, Version 2.0.
 */

#if defined(__APPLE__)
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE
#endif
#else
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#endif

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define DEFAULT_BUNDLE_BASE 0x200000000000ULL
#define DEFAULT_INCR_BASE   0x210000000000ULL
#define CHUNK_ALIGN         64ULL
#define DEFAULT_PAGE_ALIGN  16384ULL

static inline uint64_t align_up(uint64_t x, uint64_t a) {
    uint64_t rem = x % a;
    if (rem == 0) return x;
    uint64_t add = a - rem;
    if (x > UINT64_MAX - add) {
        fprintf(stderr, "[FATAL] alignment overflow\n");
        exit(2);
    }
    return x + add;
}

static inline int u64_add_ok(uint64_t a, uint64_t b, uint64_t *out) {
    if (a > UINT64_MAX - b) return 0;
    *out = a + b;
    return 1;
}

static inline int u64_mul_ok(uint64_t a, uint64_t b, uint64_t *out) {
    if (b != 0 && a > UINT64_MAX / b) return 0;
    *out = a * b;
    return 1;
}

typedef struct {
    uint64_t orig_base;
    uint64_t orig_end;    /* orig_base + data_end */
    uint64_t new_base;    /* bundle_base + bundle_off (0 if excluded) */
    uint64_t orig_root;
    uint64_t bundle_off;
    uint64_t file_size;
    uint64_t data_end;    /* end offset of Lean objects inside original file */
    uint32_t hdr_sz;      /* 96 for v2, 104 for v3 */
    uint8_t  ver;
    uint8_t  included;
    char    *path;
    char     kind[24];
} RegionRec;

typedef struct {
    RegionRec *regs;
    size_t     nregs;
    size_t     capregs;
    uint32_t  *sorted_idx;

    uint64_t   bundle_base;
    uint64_t   incr_base;
    uint64_t   page_align;

    uint64_t   hits_self;
    uint64_t   hits_cache;
    uint64_t   hits_bsearch;
    uint64_t   excluded_roots_zeroed;
    uint64_t   excluded_roots_other;
    uint64_t   excluded_nonroots;
    uint64_t   unmatched;
    /* Track where excluded roots appear in .incr for strict auditing */
    uint64_t   exc_root_tag0_f1;   /* CompactedRegion.root field (ctor tag=0, field=1) */
    uint64_t   exc_root_other_site;
    uint64_t   first_other_tag;
    uint64_t   first_other_field;
    uint64_t   first_other_cs_sz;
    uint64_t   first_other_nobj;
    int        saw_other_site;
    int        strict_exc_site;
} Bundler;

static Bundler g_b;

static int cmp_reg_base(const void *a, const void *b) {
    uint32_t ia = *(const uint32_t *)a;
    uint32_t ib = *(const uint32_t *)b;
    uint64_t ba = g_b.regs[ia].orig_base;
    uint64_t bb = g_b.regs[ib].orig_base;
    if (ba < bb) return -1;
    if (ba > bb) return 1;
    return 0;
}

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static int parse_u64_arg(const char *s, uint64_t *out) {
    if (!s || !*s) return 0;
    errno = 0;
    char *end = NULL;
    unsigned long long v = strtoull(s, &end, 0);
    if (errno != 0 || end == s || *end != '\0') return 0;
    *out = (uint64_t)v;
    return 1;
}

static void record_excluded_site(uint8_t obj_tag, uint16_t cs_sz, uint8_t nobj, uint64_t field_idx) {
    /* In Lean 4.36 CompactedRegion layout is 8B hdr + 2*8B objs (filePath=0, root=1)
     * + 3*8B USize scalars + 1B Bool padded to 8B = 56B, tag=0. */
    if (obj_tag == 0 && nobj == 2 && cs_sz == 56 && field_idx == 1) {
        g_b.exc_root_tag0_f1++;
    } else {
        g_b.exc_root_other_site++;
        if (!g_b.saw_other_site) {
            g_b.saw_other_site = 1;
            g_b.first_other_tag = obj_tag;
            g_b.first_other_field = field_idx;
            g_b.first_other_cs_sz = cs_sz;
            g_b.first_other_nobj = nobj;
        }
    }
}

#ifdef COMPACT_LAYOUT
static uint64_t layout_pointer(uint64_t);
static void layout_object(uint8_t *, uint64_t, uint64_t);
#endif

static inline uint64_t relocate_ptr(
    uint64_t p,
    const RegionRec *self,
    uint64_t self_new_base,
    const RegionRec **hint,
    int allow_zero_excluded,
    uint8_t obj_tag,
    uint16_t cs_sz,
    uint8_t nobj,
    uint64_t field_idx,
    const char *ctx_name
) {
    if (p == 0 || (p & 1ULL)) return p;

#ifdef COMPACT_LAYOUT
    return layout_pointer(p);
#endif
    /* Fast path: internal pointer inside self region */
    if (self && p >= self->orig_base && p < self->orig_end) {
        g_b.hits_self++;
        return self_new_base + (p - self->orig_base);
    }

    /* 1-slot MRU hint */
    if (*hint) {
        const RegionRec *h = *hint;
        if (p >= h->orig_base && p < h->orig_end) {
            g_b.hits_cache++;
            if (h->included) return h->new_base + (p - h->orig_base);
            if (allow_zero_excluded && p == h->orig_root) {
                g_b.excluded_roots_zeroed++;
                record_excluded_site(obj_tag, cs_sz, nobj, field_idx);
                return 1ULL; /* lean_box(0) */
            }
            g_b.excluded_nonroots++;
            fprintf(stderr, "[FATAL] non-root ref from %s (tag=%u field=%" PRIu64 ") to excluded %s (%s) ptr=0x%" PRIx64 " off=0x%" PRIx64 "\n",
                ctx_name, obj_tag, field_idx, h->kind, h->path, p, p - h->orig_base);
            return p;
        }
    }

    /* Binary search across all known regions (included + excluded) */
    size_t lo = 0, hi = g_b.nregs;
    while (lo < hi) {
        size_t mid = lo + (hi - lo) / 2;
        const RegionRec *r = &g_b.regs[g_b.sorted_idx[mid]];
        if (p < r->orig_base) {
            hi = mid;
        } else if (p >= r->orig_end) {
            lo = mid + 1;
        } else {
            g_b.hits_bsearch++;
            *hint = r;
            if (r->included) return r->new_base + (p - r->orig_base);
            if (allow_zero_excluded && p == r->orig_root) {
                g_b.excluded_roots_zeroed++;
                record_excluded_site(obj_tag, cs_sz, nobj, field_idx);
                return 1ULL; /* lean_box(0) */
            }
            g_b.excluded_nonroots++;
            fprintf(stderr, "[FATAL] non-root ref from %s (tag=%u field=%" PRIu64 ") to excluded %s (%s) ptr=0x%" PRIx64 " off=0x%" PRIx64 "\n",
                ctx_name, obj_tag, field_idx, r->kind, r->path, p, p - r->orig_base);
            return p;
        }
    }

    g_b.unmatched++;
    fprintf(stderr, "[FATAL] unmatched ptr 0x%" PRIx64 " in %s (tag=%u cs_sz=%u nobj=%u field=%" PRIu64 ")\n",
        p, ctx_name, obj_tag, cs_sz, nobj, field_idx);
    return p;
}

static void relocate_buffer(
    uint8_t *buf,
    const RegionRec *self,
    uint64_t self_new_base,
    int allow_zero_excluded,
    const char *ctx_name
) {
    if (self->hdr_sz > self->data_end || self->data_end > self->file_size) {
        fprintf(stderr, "[FATAL] bad region bounds in %s: hdr=%u data_end=%" PRIu64 " file_size=%" PRIu64 "\n",
            ctx_name, self->hdr_sz, self->data_end, self->file_size);
        exit(3);
    }

    uint64_t off = self->hdr_sz;
    uint64_t end = self->data_end;
    const RegionRec *hint = NULL;

    while (off < end) {
        uint64_t rem = end - off;
        if (rem < 8ULL) {
            fprintf(stderr, "[FATAL] truncated object header in %s at off=%" PRIu64 " rem=%" PRIu64 "\n",
                ctx_name, off, rem);
            exit(3);
        }

        uint16_t cs_sz;
        uint8_t other = buf[off + 6];
        uint8_t tag = buf[off + 7];
        memcpy(&cs_sz, buf + off + 4, 2);
        uint64_t osz = 0;

        if (tag <= 243) {
            uint64_t min_sz = 8ULL + (uint64_t)other * 8ULL;
            osz = cs_sz;
            if (osz < min_sz || osz > rem) {
                fprintf(stderr, "[FATAL] bad ctor in %s at off=%" PRIu64 " tag=%u cs_sz=%u other=%u rem=%" PRIu64 "\n",
                    ctx_name, off, tag, cs_sz, other, rem);
                exit(3);
            }
            for (unsigned i = 0; i < other; i++) {
                uint64_t p;
                memcpy(&p, buf + off + 8 + (size_t)i * 8, 8);
                uint64_t np = relocate_ptr(p, self, self_new_base, &hint, allow_zero_excluded,
                                           tag, cs_sz, other, i, ctx_name);
                if (np != p) memcpy(buf + off + 8 + (size_t)i * 8, &np, 8);
            }
        } else if (tag == 245) { /* LeanClosure */
            if (rem < 24ULL) {
                fprintf(stderr, "[FATAL] truncated closure in %s at off=%" PRIu64 "\n", ctx_name, off);
                exit(3);
            }
            uint16_t nfix;
            memcpy(&nfix, buf + off + 18, 2);
            uint64_t fix_bytes;
            if (!u64_mul_ok((uint64_t)nfix, 8ULL, &fix_bytes) || !u64_add_ok(24ULL, fix_bytes, &osz) || osz > rem) {
                fprintf(stderr, "[FATAL] bad closure in %s at off=%" PRIu64 " nfix=%u rem=%" PRIu64 "\n",
                    ctx_name, off, nfix, rem);
                exit(3);
            }
            for (unsigned i = 0; i < nfix; i++) {
                uint64_t p;
                memcpy(&p, buf + off + 24 + (size_t)i * 8, 8);
                uint64_t np = relocate_ptr(p, self, self_new_base, &hint, allow_zero_excluded,
                                           tag, cs_sz, (uint8_t)(nfix > 255 ? 255 : nfix), i, ctx_name);
                if (np != p) memcpy(buf + off + 24 + (size_t)i * 8, &np, 8);
            }
        } else if (tag == 246) { /* LeanArray */
            if (rem < 24ULL) {
                fprintf(stderr, "[FATAL] truncated array in %s at off=%" PRIu64 "\n", ctx_name, off);
                exit(3);
            }
            uint64_t msz, mcap, data_bytes;
            memcpy(&msz, buf + off + 8, 8);
            memcpy(&mcap, buf + off + 16, 8);
            if (msz > mcap || !u64_mul_ok(mcap, 8ULL, &data_bytes) || !u64_add_ok(24ULL, data_bytes, &osz) || osz > rem) {
                fprintf(stderr, "[FATAL] bad array in %s at off=%" PRIu64 " msz=%" PRIu64 " mcap=%" PRIu64 " rem=%" PRIu64 "\n",
                    ctx_name, off, msz, mcap, rem);
                exit(3);
            }
            for (uint64_t i = 0; i < msz; i++) {
                uint64_t p;
                memcpy(&p, buf + off + 24 + i * 8, 8);
                uint64_t np = relocate_ptr(p, self, self_new_base, &hint, allow_zero_excluded,
                                           tag, cs_sz, 0, i, ctx_name);
                if (np != p) memcpy(buf + off + 24 + i * 8, &np, 8);
            }
        } else if (tag == 248) { /* LeanScalarArray */
            if (rem < 24ULL) {
                fprintf(stderr, "[FATAL] truncated sarray in %s at off=%" PRIu64 "\n", ctx_name, off);
                exit(3);
            }
            uint64_t msz, mcap, elem_sz, data_bytes;
            memcpy(&msz, buf + off + 8, 8);
            memcpy(&mcap, buf + off + 16, 8);
            elem_sz = (uint64_t)(other & 0x7fu);
            if (msz > mcap || !u64_mul_ok(mcap, elem_sz, &data_bytes) || !u64_add_ok(24ULL, data_bytes, &osz) || osz > rem) {
                fprintf(stderr, "[FATAL] bad sarray in %s at off=%" PRIu64 " msz=%" PRIu64 " mcap=%" PRIu64 " elem=%" PRIu64 " rem=%" PRIu64 "\n",
                    ctx_name, off, msz, mcap, elem_sz, rem);
                exit(3);
            }
        } else if (tag == 249) { /* LeanString */
            if (rem < 32ULL) {
                fprintf(stderr, "[FATAL] truncated string in %s at off=%" PRIu64 "\n", ctx_name, off);
                exit(3);
            }
            uint64_t msz, mcap;
            memcpy(&msz, buf + off + 8, 8);
            memcpy(&mcap, buf + off + 16, 8);
            if (msz > mcap || !u64_add_ok(32ULL, mcap, &osz) || osz > rem) {
                fprintf(stderr, "[FATAL] bad string in %s at off=%" PRIu64 " msz=%" PRIu64 " mcap=%" PRIu64 " rem=%" PRIu64 "\n",
                    ctx_name, off, msz, mcap, rem);
                exit(3);
            }
        } else if (tag == 250) { /* LeanMPZ */
            if (rem < 24ULL) {
                fprintf(stderr, "[FATAL] truncated mpz in %s at off=%" PRIu64 "\n", ctx_name, off);
                exit(3);
            }
            int32_t mpz_size;
            memcpy(&mpz_size, buf + off + 12, 4);
            if (mpz_size == INT32_MIN) {
                fprintf(stderr, "[FATAL] invalid INT32_MIN mpz size in %s at off=%" PRIu64 "\n", ctx_name, off);
                exit(3);
            }
            uint64_t abs_sz = (mpz_size < 0) ? (uint64_t)(-(int64_t)mpz_size) : (uint64_t)mpz_size;
            uint64_t limb_bytes, min_mpz_sz;
            if (!u64_mul_ok(abs_sz, 8ULL, &limb_bytes) || !u64_add_ok(24ULL, limb_bytes, &min_mpz_sz)) {
                fprintf(stderr, "[FATAL] mpz size overflow in %s at off=%" PRIu64 "\n", ctx_name, off);
                exit(3);
            }
            if (cs_sz != 0) {
                osz = cs_sz;
            } else {
                osz = min_mpz_sz;
            }
            if (osz < min_mpz_sz || osz > rem) {
                fprintf(stderr, "[FATAL] bad mpz size in %s at off=%" PRIu64 " osz=%" PRIu64 " rem=%" PRIu64 "\n",
                    ctx_name, off, osz, rem);
                exit(3);
            }
            uint64_t p;
            memcpy(&p, buf + off + 16, 8);
            uint64_t np = relocate_ptr(p, self, self_new_base, &hint, allow_zero_excluded,
                                       tag, cs_sz, 0, 0, ctx_name);
            if (np != p) memcpy(buf + off + 16, &np, 8);
        } else if (tag == 251) { /* LeanThunk */
            osz = 24ULL;
            if (osz > rem) {
                fprintf(stderr, "[FATAL] truncated thunk in %s at off=%" PRIu64 "\n", ctx_name, off);
                exit(3);
            }
            for (int i = 0; i < 2; i++) {
                uint64_t p;
                memcpy(&p, buf + off + 8 + (size_t)i * 8, 8);
                uint64_t np = relocate_ptr(p, self, self_new_base, &hint, allow_zero_excluded,
                                           tag, cs_sz, 2, (uint64_t)i, ctx_name);
                if (np != p) memcpy(buf + off + 8 + (size_t)i * 8, &np, 8);
            }
        } else if (tag == 252) { /* LeanTask */
            osz = 24ULL;
            if (osz > rem) {
                fprintf(stderr, "[FATAL] truncated task in %s at off=%" PRIu64 "\n", ctx_name, off);
                exit(3);
            }
            uint64_t p;
            memcpy(&p, buf + off + 8, 8);
            uint64_t np = relocate_ptr(p, self, self_new_base, &hint, allow_zero_excluded,
                                       tag, cs_sz, 1, 0, ctx_name);
            if (np != p) memcpy(buf + off + 8, &np, 8);
        } else if (tag == 253) { /* LeanRef */
            osz = 16ULL;
            if (osz > rem) {
                fprintf(stderr, "[FATAL] truncated ref in %s at off=%" PRIu64 "\n", ctx_name, off);
                exit(3);
            }
            uint64_t p;
            memcpy(&p, buf + off + 8, 8);
            uint64_t np = relocate_ptr(p, self, self_new_base, &hint, allow_zero_excluded,
                                       tag, cs_sz, 1, 0, ctx_name);
            if (np != p) memcpy(buf + off + 8, &np, 8);
        } else {
            fprintf(stderr, "[FATAL] unsupported/unknown object tag=%u in %s at off=%" PRIu64 "\n",
                tag, ctx_name, off);
            exit(3);
        }

        uint64_t step = align_up(osz, 8ULL);
        if (step > rem) {
            fprintf(stderr, "[FATAL] aligned object overruns region in %s at off=%" PRIu64 " step=%" PRIu64 " rem=%" PRIu64 "\n",
                ctx_name, off, step, rem);
            exit(3);
        }
#ifdef COMPACT_LAYOUT
        layout_object(buf + off, self->orig_base + off, step);
#endif
        off += step;
    }

    if (off != end) {
        fprintf(stderr, "[FATAL] alignment mismatch in %s: off=%" PRIu64 " end=%" PRIu64 "\n",
            ctx_name, off, end);
        exit(3);
    }
}

static void parse_region_header(const uint8_t *hdr, uint64_t file_size, const char *path, RegionRec *r) {
    if (file_size < 96ULL || memcmp(hdr, "olean", 5) != 0) {
        fprintf(stderr, "[FATAL] invalid olean magic or truncated file: %s\n", path);
        exit(2);
    }
    r->ver = hdr[5];
    r->file_size = file_size;
    memcpy(&r->orig_base, hdr + 80, 8);
    if (r->orig_base == 0) {
        fprintf(stderr, "[FATAL] zero base_addr in %s\n", path);
        exit(2);
    }
    if (r->ver == 2) {
        r->hdr_sz = 96;
        memcpy(&r->orig_root, hdr + 88, 8);
        r->data_end = file_size;
    } else if (r->ver == 3) {
        if (file_size < 104ULL) {
            fprintf(stderr, "[FATAL] truncated v3 header in %s\n", path);
            exit(2);
        }
        r->hdr_sz = 104;
        uint64_t dsz;
        memcpy(&dsz, hdr + 88, 8);
        memcpy(&r->orig_root, hdr + 96, 8);
        if (!u64_add_ok(96ULL, dsz, &r->data_end) || r->data_end < 104ULL || r->data_end > file_size) {
            fprintf(stderr, "[FATAL] invalid v3 data_size=%" PRIu64 " file_size=%" PRIu64 " in %s\n",
                dsz, file_size, path);
            exit(2);
        }
    } else {
        fprintf(stderr, "[FATAL] unsupported olean version=%u in %s\n", r->ver, path);
        exit(2);
    }
    if (!u64_add_ok(r->orig_base, r->data_end, &r->orig_end)) {
        fprintf(stderr, "[FATAL] orig_base + data_end overflow in %s\n", path);
        exit(2);
    }
}

static void add_reg(const char *kind, const char *path, int include_priv_srv) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) {
        fprintf(stderr, "[FATAL] cannot open %s: %s\n", path, strerror(errno));
        exit(2);
    }
    struct stat st;
    if (fstat(fd, &st) < 0 || !S_ISREG(st.st_mode) || st.st_size < 96) {
        fprintf(stderr, "[FATAL] invalid regular file: %s\n", path);
        close(fd);
        exit(2);
    }
    uint8_t hdr[104];
    memset(hdr, 0, sizeof(hdr));
    size_t got = 0;
    while (got < sizeof(hdr)) {
        ssize_t nr = read(fd, hdr + got, sizeof(hdr) - got);
        if (nr < 0 && errno == EINTR) continue;
        if (nr <= 0) break;
        got += (size_t)nr;
    }
    close(fd);
    if (got < 96) {
        fprintf(stderr, "[FATAL] short header read in %s\n", path);
        exit(2);
    }
    if (g_b.nregs == g_b.capregs) {
        size_t next = g_b.capregs ? g_b.capregs * 2 : 65536;
        RegionRec *tmp = realloc(g_b.regs, next * sizeof(RegionRec));
        if (!tmp) {
            fprintf(stderr, "[FATAL] out of memory growing region table\n");
            exit(2);
        }
        g_b.regs = tmp;
        g_b.capregs = next;
    }
    RegionRec *r = &g_b.regs[g_b.nregs++];
    memset(r, 0, sizeof(*r));
    parse_region_header(hdr, (uint64_t)st.st_size, path, r);
    int kn = snprintf(r->kind, sizeof(r->kind), "%s", kind);
    if (kn < 0 || (size_t)kn >= sizeof(r->kind)) {
        fprintf(stderr, "[FATAL] region kind too long: %s\n", kind);
        exit(2);
    }
    r->path = strdup(path);
    if (!r->path) {
        fprintf(stderr, "[FATAL] strdup failed\n");
        exit(2);
    }
    if (include_priv_srv) {
        r->included = 1;
    } else {
        r->included = (strcmp(kind, "oleanPrivate") != 0 && strcmp(kind, "oleanServer") != 0);
    }
}

static void write_all(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    while (len > 0) {
        ssize_t nw = write(fd, p, len);
        if (nw < 0) {
            if (errno == EINTR) continue;
            fprintf(stderr, "[FATAL] write failed: %s\n", strerror(errno));
            exit(4);
        }
        p += (size_t)nw;
        len -= (size_t)nw;
    }
}

static void usage(const char *prog) {
    fprintf(stderr,
        "usage: %s [options] <manifest.tsv> <in_incr> <out_bundle> <out_incr> <out_meta> <exp|priv>\n"
        "options:\n"
        "  --bundle-base 0x...   Fixed VA base for bundle.bin (default 0x%llx)\n"
        "  --incr-base 0x...     Fixed VA base for bundled_incr (default 0x%llx)\n"
        "  --page-align N        Trailing alignment for bundle.bin (default %llu)\n"
        "  --strict-excluded     Fail if excluded root appears outside CompactedRegion.root\n",
        prog,
        (unsigned long long)DEFAULT_BUNDLE_BASE,
        (unsigned long long)DEFAULT_INCR_BASE,
        (unsigned long long)DEFAULT_PAGE_ALIGN);
}

int main(int argc, char **argv) {
    memset(&g_b, 0, sizeof(g_b));
    g_b.bundle_base = DEFAULT_BUNDLE_BASE;
    g_b.incr_base = DEFAULT_INCR_BASE;
    g_b.page_align = DEFAULT_PAGE_ALIGN;

    int pos = 1;
    while (pos < argc && strncmp(argv[pos], "--", 2) == 0) {
        if (strcmp(argv[pos], "--bundle-base") == 0 && pos + 1 < argc) {
            if (!parse_u64_arg(argv[pos + 1], &g_b.bundle_base)) { usage(argv[0]); return 2; }
            pos += 2;
        } else if (strcmp(argv[pos], "--incr-base") == 0 && pos + 1 < argc) {
            if (!parse_u64_arg(argv[pos + 1], &g_b.incr_base)) { usage(argv[0]); return 2; }
            pos += 2;
        } else if (strcmp(argv[pos], "--page-align") == 0 && pos + 1 < argc) {
            if (!parse_u64_arg(argv[pos + 1], &g_b.page_align)
                || g_b.page_align == 0
                || (g_b.page_align & (g_b.page_align - 1)) != 0) {
                usage(argv[0]);
                return 2;
            }
            pos += 2;
        } else if (strcmp(argv[pos], "--strict-excluded") == 0) {
            g_b.strict_exc_site = 1;
            pos += 1;
        } else {
            usage(argv[0]);
            return 2;
        }
    }
    if (argc - pos != 6) {
        usage(argv[0]);
        return 2;
    }

    const char *manifest_path   = argv[pos + 0];
    const char *in_incr_path    = argv[pos + 1];
    const char *out_bundle_path = argv[pos + 2];
    const char *out_incr_path   = argv[pos + 3];
    const char *out_meta_path   = argv[pos + 4];
    const char *mode_str        = argv[pos + 5];
    int include_priv_srv = 0;
    if (strcmp(mode_str, "priv") == 0) {
        include_priv_srv = 1;
    } else if (strcmp(mode_str, "exp") != 0) {
        fprintf(stderr, "[FATAL] mode must be 'exp' or 'priv', got '%s'\n", mode_str);
        return 2;
    }
    if (g_b.bundle_base == 0 || g_b.incr_base == 0 ||
        (g_b.bundle_base % g_b.page_align) != 0 || (g_b.incr_base % g_b.page_align) != 0) {
        fprintf(stderr, "[FATAL] bases must be non-zero and page-aligned\n");
        return 2;
    }

    uint64_t t0 = now_ns();
    FILE *mf = fopen(manifest_path, "r");
    if (!mf) { perror("fopen manifest"); return 2; }
    char line[4096];
    while (fgets(line, sizeof(line), mf)) {
        size_t len = strlen(line);
        if (len == sizeof(line) - 1 && line[len - 1] != '\n') {
            fprintf(stderr, "[FATAL] manifest line too long\n");
            fclose(mf);
            return 2;
        }
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) line[--len] = '\0';
        if (!len) continue;
        char *tab = strchr(line, '\t');
        if (!tab || tab == line || tab[1] == '\0') {
            fprintf(stderr, "[FATAL] malformed manifest line: %s\n", line);
            fclose(mf);
            return 2;
        }
        *tab = '\0';
        add_reg(line, tab + 1, include_priv_srv);
    }
    fclose(mf);

    if (g_b.nregs == 0) {
        fprintf(stderr, "[FATAL] empty manifest\n");
        return 2;
    }

    /* Assign tightly 64-byte aligned offsets inside bundle_base */
    uint64_t cur_off = 0;
    size_t n_inc = 0, n_exc = 0;
    for (size_t i = 0; i < g_b.nregs; i++) {
        if (g_b.regs[i].included) {
            cur_off = align_up(cur_off, CHUNK_ALIGN);
            g_b.regs[i].bundle_off = cur_off;
            if (!u64_add_ok(g_b.bundle_base, cur_off, &g_b.regs[i].new_base)) {
                fprintf(stderr, "[FATAL] bundle address overflow\n");
                return 2;
            }
            if (!u64_add_ok(cur_off, g_b.regs[i].file_size, &cur_off)) {
                fprintf(stderr, "[FATAL] bundle offset overflow\n");
                return 2;
            }
            n_inc++;
        } else {
            g_b.regs[i].new_base = 0;
            n_exc++;
        }
    }
    uint64_t total_bundle_bytes = align_up(cur_off, g_b.page_align);
    uint64_t bundle_end;
    if (!u64_add_ok(g_b.bundle_base, total_bundle_bytes, &bundle_end)) {
        fprintf(stderr, "[FATAL] bundle end address overflow\n");
        return 2;
    }

    /* Verify [bundle_base, bundle_end) does not overlap [incr_base, incr_base + incr_sz) */
    struct stat ist;
    int ifd = open(in_incr_path, O_RDONLY);
    if (ifd < 0) { perror("open in_incr"); return 2; }
    if (fstat(ifd, &ist) < 0 || !S_ISREG(ist.st_mode) || ist.st_size < 104) {
        fprintf(stderr, "[FATAL] invalid .incr file: %s\n", in_incr_path);
        close(ifd);
        return 2;
    }
    uint64_t incr_sz = (uint64_t)ist.st_size;
    uint64_t incr_end;
    if (!u64_add_ok(g_b.incr_base, incr_sz, &incr_end)) {
        fprintf(stderr, "[FATAL] incr address overflow\n");
        close(ifd);
        return 2;
    }
    if (!(bundle_end <= g_b.incr_base || incr_end <= g_b.bundle_base)) {
        fprintf(stderr, "[FATAL] bundle VA range overlaps incr VA range\n");
        close(ifd);
        return 2;
    }

    /* Parse .incr header up front so orig_base disjointness is verified before writing out_bundle. */
    uint8_t ihdr[104];
    memset(ihdr, 0, sizeof(ihdr));
    size_t igot = 0;
    while (igot < sizeof(ihdr)) {
        ssize_t nr = read(ifd, ihdr + igot, sizeof(ihdr) - igot);
        if (nr < 0 && errno == EINTR) continue;
        if (nr <= 0) break;
        igot += (size_t)nr;
    }
    if (igot < 104 || lseek(ifd, 0, SEEK_SET) != 0) {
        fprintf(stderr, "[FATAL] short .incr header read: %s\n", in_incr_path);
        close(ifd);
        return 2;
    }
    RegionRec irec;
    memset(&irec, 0, sizeof(irec));
    parse_region_header(ihdr, incr_sz, in_incr_path, &irec);
    if (irec.ver != 3) {
        fprintf(stderr, "[FATAL] expected v3 .incr snapshot, got v%u\n", irec.ver);
        close(ifd);
        return 2;
    }
    irec.included = 1;
    irec.new_base = g_b.incr_base;

    /* Sort all regions by orig_base and assert strictly disjoint ranges (including .incr) */
    g_b.sorted_idx = malloc(g_b.nregs * sizeof(uint32_t));
    if (!g_b.sorted_idx) { fprintf(stderr, "[FATAL] OOM sorted_idx\n"); close(ifd); return 2; }
    for (size_t i = 0; i < g_b.nregs; i++) g_b.sorted_idx[i] = (uint32_t)i;
    qsort(g_b.sorted_idx, g_b.nregs, sizeof(uint32_t), cmp_reg_base);
    for (size_t i = 0; i < g_b.nregs; i++) {
        const RegionRec *cur = &g_b.regs[g_b.sorted_idx[i]];
        if (i > 0) {
            const RegionRec *a = &g_b.regs[g_b.sorted_idx[i - 1]];
            if (cur->orig_base < a->orig_end) {
                fprintf(stderr, "[FATAL] overlapping base_addr ranges: %s vs %s\n", a->path, cur->path);
                close(ifd);
                return 2;
            }
        }
        if (!(irec.orig_end <= cur->orig_base || cur->orig_end <= irec.orig_base)) {
            fprintf(stderr, "[FATAL] .incr orig_base overlaps dependency region: %s\n", cur->path);
            close(ifd);
            return 2;
        }
    }

    char tmp_bundle[4096];
    int tbn = snprintf(tmp_bundle, sizeof(tmp_bundle), "%s.part", out_bundle_path);
    if (tbn <= 0 || (size_t)tbn >= sizeof(tmp_bundle)) {
        fprintf(stderr, "[FATAL] out_bundle path too long\n");
        close(ifd);
        return 2;
    }

    fprintf(stderr, "[BUNDLER] mode=%s regions=%zu (included=%zu excluded=%zu) bundle=%.2f MiB\n",
        mode_str, g_b.nregs, n_inc, n_exc, total_bundle_bytes / (1024.0 * 1024.0));

    int out_fd = open(tmp_bundle, O_CREAT | O_TRUNC | O_WRONLY | O_NOFOLLOW, 0644);
    if (out_fd < 0) { perror("open out_bundle"); close(ifd); return 2; }

    uint8_t *buf = NULL;
    size_t buf_cap = 0;
    uint8_t pad[CHUNK_ALIGN];
    memset(pad, 0, sizeof(pad));
    uint64_t written = 0;

    for (size_t i = 0; i < g_b.nregs; i++) {
        RegionRec *r = &g_b.regs[i];
        if (!r->included) continue;
        if (r->file_size > buf_cap) {
            size_t next_cap = (size_t)r->file_size;
            if (next_cap < r->file_size) { fprintf(stderr, "[FATAL] region too large\n"); close(out_fd); unlink(tmp_bundle); close(ifd); return 2; }
            uint8_t *tmp = realloc(buf, next_cap);
            if (!tmp) { fprintf(stderr, "[FATAL] OOM chunk buffer\n"); close(out_fd); unlink(tmp_bundle); close(ifd); return 2; }
            buf = tmp;
            buf_cap = next_cap;
        }
        int fd = open(r->path, O_RDONLY);
        if (fd < 0) { perror("open chunk"); close(out_fd); unlink(tmp_bundle); close(ifd); return 2; }
        size_t got = 0;
        while (got < r->file_size) {
            ssize_t nr = read(fd, buf + got, (size_t)(r->file_size - got));
            if (nr < 0 && errno == EINTR) continue;
            if (nr <= 0) {
                fprintf(stderr, "[FATAL] short read in %s\n", r->path);
                close(fd);
                close(out_fd);
                unlink(tmp_bundle);
                close(ifd);
                return 2;
            }
            got += (size_t)nr;
        }
        close(fd);

        relocate_buffer(buf, r, r->new_base, 0, r->path);

        /* Relocate header base_addr & root_ptr across all regions (handles empty cross-part roots). */
        const RegionRec *rhint = NULL;
        uint64_t new_root = relocate_ptr(r->orig_root, r, r->new_base, &rhint, 0, 255, 0, 0, 0, r->path);
        memcpy(buf + 80, &r->new_base, 8);
        if (r->ver == 2) memcpy(buf + 88, &new_root, 8);
        else memcpy(buf + 96, &new_root, 8);

        if (r->bundle_off > written) {
            write_all(out_fd, pad, (size_t)(r->bundle_off - written));
            written = r->bundle_off;
        }
        write_all(out_fd, buf, (size_t)r->file_size);
        written += r->file_size;
    }

    if (total_bundle_bytes > written) {
        uint64_t rem = total_bundle_bytes - written;
        uint8_t *z = calloc(1, rem > 65536 ? 65536 : (size_t)rem);
        if (!z) { fprintf(stderr, "[FATAL] OOM trailing pad\n"); close(out_fd); unlink(tmp_bundle); close(ifd); return 2; }
        while (rem > 0) {
            size_t step = rem > 65536 ? 65536 : (size_t)rem;
            write_all(out_fd, z, step);
            rem -= step;
        }
        free(z);
    }
    if (fsync(out_fd) < 0) { perror("fsync out_bundle"); close(out_fd); unlink(tmp_bundle); close(ifd); return 4; }
    if (close(out_fd) < 0) { perror("close out_bundle"); unlink(tmp_bundle); close(ifd); return 4; }

    if (g_b.excluded_nonroots > 0 || g_b.unmatched > 0) {
        fprintf(stderr, "[FATAL] bundle errors: excluded_nonroots=%" PRIu64 " unmatched=%" PRIu64 "\n",
            g_b.excluded_nonroots, g_b.unmatched);
        unlink(tmp_bundle);
        close(ifd);
        return 5;
    }

    /* Relocate .incr snapshot */
    if (incr_sz > buf_cap) {
        uint8_t *tmp = realloc(buf, (size_t)incr_sz);
        if (!tmp) { fprintf(stderr, "[FATAL] OOM incr buffer\n"); unlink(tmp_bundle); close(ifd); return 2; }
        buf = tmp;
        buf_cap = (size_t)incr_sz;
    }
    size_t got = 0;
    while (got < incr_sz) {
        ssize_t nr = read(ifd, buf + got, (size_t)(incr_sz - got));
        if (nr < 0 && errno == EINTR) continue;
        if (nr <= 0) {
            fprintf(stderr, "[FATAL] short read in %s\n", in_incr_path);
            unlink(tmp_bundle);
            close(ifd);
            return 2;
        }
        got += (size_t)nr;
    }
    close(ifd);

    relocate_buffer(buf, &irec, g_b.incr_base, 1, in_incr_path);
    const RegionRec *ihint = NULL;
    uint64_t new_iroot = relocate_ptr(irec.orig_root, &irec, g_b.incr_base, &ihint, 0, 255, 0, 0, 0, in_incr_path);
    memcpy(buf + 80, &irec.new_base, 8);
    memcpy(buf + 96, &new_iroot, 8);

    if (g_b.excluded_nonroots > 0 || g_b.unmatched > 0) {
        fprintf(stderr, "[FATAL] incr errors: excluded_nonroots=%" PRIu64 " unmatched=%" PRIu64 "\n",
            g_b.excluded_nonroots, g_b.unmatched);
        unlink(tmp_bundle);
        return 5;
    }
    if (g_b.strict_exc_site && g_b.exc_root_other_site > 0) {
        fprintf(stderr, "[FATAL] excluded root hit outside CompactedRegion.root: count=%" PRIu64
                " first=(tag=%" PRIu64 " cs_sz=%" PRIu64 " nobj=%" PRIu64 " field=%" PRIu64 ")\n",
                g_b.exc_root_other_site, g_b.first_other_tag, g_b.first_other_cs_sz,
                g_b.first_other_nobj, g_b.first_other_field);
        unlink(tmp_bundle);
        return 6;
    }
    char tmp_incr[4096];
    int tin = snprintf(tmp_incr, sizeof(tmp_incr), "%s.part", out_incr_path);
    if (tin <= 0 || (size_t)tin >= sizeof(tmp_incr)) {
        fprintf(stderr, "[FATAL] out_incr path too long\n");
        unlink(tmp_bundle);
        return 2;
    }
    int oifd = open(tmp_incr, O_CREAT | O_TRUNC | O_WRONLY | O_NOFOLLOW, 0644);
    if (oifd < 0) { perror("open out_incr"); unlink(tmp_bundle); return 2; }
    write_all(oifd, buf, (size_t)incr_sz);
    if (fsync(oifd) < 0) { perror("fsync out_incr"); close(oifd); unlink(tmp_incr); unlink(tmp_bundle); return 4; }
    if (close(oifd) < 0) { perror("close out_incr"); unlink(tmp_incr); unlink(tmp_bundle); return 4; }

    char tmp_meta[4096];
    int tmn = snprintf(tmp_meta, sizeof(tmp_meta), "%s.part", out_meta_path);
    if (tmn <= 0 || (size_t)tmn >= sizeof(tmp_meta)) {
        fprintf(stderr, "[FATAL] out_meta path too long\n");
        unlink(tmp_incr);
        unlink(tmp_bundle);
        return 2;
    }
    int mfd = open(tmp_meta, O_CREAT | O_TRUNC | O_WRONLY | O_NOFOLLOW, 0644);
    if (mfd < 0) { perror("open out_meta"); unlink(tmp_incr); unlink(tmp_bundle); return 2; }
    FILE *meta = fdopen(mfd, "w");
    if (!meta) { perror("fdopen out_meta"); close(mfd); unlink(tmp_meta); unlink(tmp_incr); unlink(tmp_bundle); return 2; }
    fprintf(meta,
        "{\n"
        "  \"format\": \"compact-lean4-bundle/1\",\n"
        "  \"mode\": \"%s\",\n"
        "  \"bundle_base\": \"0x%" PRIx64 "\",\n"
        "  \"bundle_size\": %" PRIu64 ",\n"
        "  \"incr_base\": \"0x%" PRIx64 "\",\n"
        "  \"incr_size\": %" PRIu64 ",\n"
        "  \"incr_root\": \"0x%" PRIx64 "\",\n"
        "  \"included_regions\": %zu,\n"
        "  \"excluded_regions\": %zu,\n"
        "  \"excluded_roots_zeroed\": %" PRIu64 ",\n"
        "  \"excluded_roots_in_region_desc\": %" PRIu64 ",\n"
        "  \"excluded_roots_other_site\": %" PRIu64 ",\n"
        "  \"unmatched_ptrs\": %" PRIu64 "\n"
        "}\n",
        mode_str,
        g_b.bundle_base, total_bundle_bytes,
        g_b.incr_base, incr_sz, new_iroot,
        n_inc, n_exc,
        g_b.excluded_roots_zeroed,
        g_b.exc_root_tag0_f1,
        g_b.exc_root_other_site,
        g_b.unmatched);
    if (fflush(meta) != 0 || fsync(fileno(meta)) != 0 || fclose(meta) != 0) {
        perror("close out_meta");
        unlink(tmp_meta);
        unlink(tmp_incr);
        unlink(tmp_bundle);
        return 4;
    }

    if (rename(tmp_bundle, out_bundle_path) != 0) {
        perror("rename out_bundle");
        unlink(tmp_meta);
        unlink(tmp_incr);
        unlink(tmp_bundle);
        return 4;
    }
    if (rename(tmp_incr, out_incr_path) != 0) {
        perror("rename out_incr");
        unlink(tmp_meta);
        unlink(tmp_incr);
        unlink(out_bundle_path);
        return 4;
    }
    if (rename(tmp_meta, out_meta_path) != 0) {
        perror("rename out_meta");
        unlink(tmp_meta);
        unlink(out_incr_path);
        unlink(out_bundle_path);
        return 4;
    }

    uint64_t t1 = now_ns();
    fprintf(stderr,
        "[BUNDLER] DONE mode=%s in %.2f s | self=%" PRIu64 " cache=%" PRIu64 " bsearch=%" PRIu64
        " exc_roots=%" PRIu64 " (region_desc=%" PRIu64 " other=%" PRIu64 ") unmatched=%" PRIu64 "\n",
        mode_str, (t1 - t0) / 1e9,
        g_b.hits_self, g_b.hits_cache, g_b.hits_bsearch,
        g_b.excluded_roots_zeroed, g_b.exc_root_tag0_f1, g_b.exc_root_other_site,
        g_b.unmatched);
    if (g_b.saw_other_site) {
        fprintf(stderr,
            "[BUNDLER] note: first non-region-desc excluded root hit: tag=%" PRIu64 " cs_sz=%" PRIu64 " nobj=%" PRIu64 " field=%" PRIu64 "\n",
            g_b.first_other_tag, g_b.first_other_cs_sz, g_b.first_other_nobj, g_b.first_other_field);
    }

    free(buf);
    free(g_b.sorted_idx);
    for (size_t i = 0; i < g_b.nregs; i++) free(g_b.regs[i].path);
    free(g_b.regs);
    return 0;
}
