/*
 * Optional experimental fork batch server on top of the premapped 2-mmap bundle.
 *
 * WARNING: Forking a process after Lean/libuv/system initializers have run is
 * safe only for trusted local batch benchmarks. On macOS arm64, two threads
 * may remain after lean_finalize_task_manager(); explicit opt-in via
 * COMPACT_EXPERIMENTAL_FORK=1 is required in that case.
 *
 * Licensed under the Apache License, Version 2.0.
 */

#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#include <mach/mach.h>
#else
#define _DEFAULT_SOURCE
#include <dirent.h>
#endif

#include <errno.h>
#include <fcntl.h>
#include <lean/lean.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

extern lean_obj_res compact_job(lean_obj_arg, lean_obj_arg, lean_obj_arg);
extern void compact_sample_mem(uint64_t *rss, uint64_t *rss_max, uint64_t *footprint,
                               uint64_t *peak_footprint, uint64_t *dirty, uint64_t *shared);

static int count_threads(void) {
#if defined(__APPLE__)
    thread_act_array_t list;
    mach_msg_type_number_t n;
    if (task_threads(mach_task_self(), &list, &n) != KERN_SUCCESS) return -1;
    for (unsigned i = 0; i < n; i++) mach_port_deallocate(mach_task_self(), list[i]);
    vm_deallocate(mach_task_self(), (vm_address_t)list, n * sizeof(*list));
    return (int)n;
#else
    DIR *d = opendir("/proc/self/task");
    if (!d) return -1;
    struct dirent *e;
    int n = 0;
    while ((e = readdir(d))) if (e->d_name[0] != '.') n++;
    closedir(d);
    return n;
#endif
}

static uint64_t mono_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000ULL + (uint64_t)t.tv_nsec;
}

static void run_child(lean_object *snap, char *spec, int idx, uint64_t t0, const char *stat_dir) {
    char path[1024];
    int pn = snprintf(path, sizeof(path), "%s/job%d.log", stat_dir, idx);
    if (pn < 0 || (size_t)pn >= sizeof(path)) _exit(126);
    int lfd = open(path, O_CREAT | O_TRUNC | O_WRONLY | O_NOFOLLOW, 0600);
    if (lfd < 0 || dup2(lfd, STDOUT_FILENO) < 0 || dup2(lfd, STDERR_FILENO) < 0) _exit(126);
    if (lfd != STDOUT_FILENO && lfd != STDERR_FILENO) close(lfd);
    if (!freopen("/dev/null", "r", stdin)) _exit(126);
    char *out = strrchr(spec, '|');
    if (out) *out++ = '\0';

    lean_init_task_manager_using(1);
    lean_inc(snap);
    lean_object *r = compact_job(snap, lean_mk_string(spec), lean_mk_string(out ? out : ""));
    int code = 126;
    if (lean_io_result_is_ok(r)) code = lean_unbox_uint32(lean_io_result_get_value(r));
    else lean_io_result_show_error(r);
    fflush(NULL);

    uint64_t elapsed = mono_ns() - t0;
    uint64_t rss, rss_max, fp, peak_fp, dirty, shared;
    compact_sample_mem(&rss, &rss_max, &fp, &peak_fp, &dirty, &shared);
    int sn = snprintf(path, sizeof(path), "%s/job%d.stat", stat_dir, idx);
    if (sn < 0 || (size_t)sn >= sizeof(path)) _exit(126);
    int sfd = open(path, O_CREAT | O_TRUNC | O_WRONLY | O_NOFOLLOW, 0600);
    if (sfd < 0) _exit(126);
    FILE *f = fdopen(sfd, "w");
    if (!f) { close(sfd); _exit(126); }
    fprintf(f, "%llu %llu %llu %llu %llu\n",
        (unsigned long long)elapsed,
        (unsigned long long)rss,
        (unsigned long long)fp,
        (unsigned long long)dirty,
        (unsigned long long)shared);
    fclose(f);
    _exit(code);
}

LEAN_EXPORT lean_obj_res compact_serve_fork(b_lean_obj_arg snap) {
    const char *stat_dir = getenv("COMPACT_STAT_DIR");
    if (!stat_dir || !*stat_dir) stat_dir = ".build";

    lean_finalize_task_manager();
    int n = count_threads();
    for (int j = 0; j < 20 && n != 1; j++) {
        usleep(10000);
        n = count_threads();
    }
    fprintf(stderr, "threads before fork: %d\n", n);
    const char *exp_fork = getenv("COMPACT_EXPERIMENTAL_FORK");
    if (n != 1 && !(n == 2 && exp_fork && strcmp(exp_fork, "1") == 0)) {
        fprintf(stderr, "refusing fork with %d threads (set COMPACT_EXPERIMENTAL_FORK=1 to opt in)\n", n);
        exit(126);
    }

    uint64_t prss, prss_max, pfp, ppeak_fp, pdirty, pshared;
    compact_sample_mem(&prss, &prss_max, &pfp, &ppeak_fp, &pdirty, &pshared);
    fprintf(stderr, "parent ready: rss=%.1f MiB footprint=%.1f MiB\n",
        prss / 1048576.0, pfp / 1048576.0);

    char *line = NULL;
    size_t len = 0;
    puts("READY");
    fflush(stdout);

    while (getline(&line, &len, stdin) > 0) {
        char *save = NULL;
        char *specs[8];
        int count = 0;
        int total_tokens = 0;
        for (char *s = strtok_r(line, "\t\r\n", &save); s; s = strtok_r(NULL, "\t\r\n", &save)) {
            if (total_tokens < 8) specs[total_tokens] = s;
            total_tokens++;
        }
        if (total_tokens == 0) {
            continue;
        }
        if (total_tokens > 8) {
            fprintf(stderr, "fork batch exceeds maximum of 8 jobs (got %d)\n", total_tokens);
            for (int i = 0; i < total_tokens; i++) puts("126 0");
            fflush(stdout);
            continue;
        }
        pid_t pids[8];
        fflush(NULL);
        uint64_t t0 = mono_ns();
        for (int i = 0; i < total_tokens; i++) {
            pid_t pid = fork();
            if (pid < 0) {
                perror("fork");
                for (int j = 0; j < count; j++) {
                    int wst = 0;
                    while (waitpid(pids[j], &wst, 0) < 0 && errno == EINTR) {}
                }
                exit(126);
            }
            if (pid == 0) run_child(snap, specs[i], i, t0, stat_dir);
            pids[count++] = pid;
        }
        for (int i = 0; i < count; i++) {
            struct rusage ru;
            int st = 0;
            while (wait4(pids[i], &st, 0, &ru) < 0) {
                if (errno != EINTR) exit(126);
            }
            long long peak_bytes = (long long)ru.ru_maxrss
#if !defined(__APPLE__)
                * 1024LL
#endif
                ;
            printf("%d %lld\n", WIFEXITED(st) ? WEXITSTATUS(st) : 128 + WTERMSIG(st), peak_bytes);
        }
        fflush(stdout);
    }
    free(line);
    lean_init_task_manager_using(1);
    return lean_io_result_mk_ok(lean_box(0));
}
