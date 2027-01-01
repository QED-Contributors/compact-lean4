// Diagnostic runner only. Include the same mapper/telemetry as the unmodified binary.
#define compact_mem_json runner_mem_json
#include "../src/runner_helper.c"
#undef compact_mem_json
#include <signal.h>
#include <stdatomic.h>

// Restrict the handler to the read-only bundle. Never grant write or exec.
// mprotect from a signal handler is OS specific. Not for general purpose use.
static uintptr_t lo, len, ps;
static uint64_t *events;
static _Atomic size_t used;
static size_t cap, window;
static uintptr_t *fifo;
static atomic_flag busy=ATOMIC_FLAG_INIT;
static unsigned phase;
static const char *path;

static void fault(int sig, siginfo_t *si, void *u) {
    (void)u;
    uintptr_t addr=(uintptr_t)si->si_addr;
    if(addr-lo>=len || !phase) _exit(128+sig);
#if defined(__APPLE__) && defined(__aarch64__)
    if(((ucontext_t *)u)->uc_mcontext->__es.__esr & (1u<<6)) _exit(128+sig);
#endif
    uintptr_t page=addr & ~(ps-1);
    while(atomic_flag_test_and_set_explicit(&busy,memory_order_acquire)) {}
    size_t i=atomic_fetch_add_explicit(&used,1,memory_order_relaxed);
    if(i>=cap) _exit(120);
    events[i]=((uint64_t)phase<<56)|(addr-lo);
    if(window) {
        size_t k=i%window;
        if(fifo[k] && mprotect((void*)fifo[k],ps,PROT_NONE)) _exit(121);
        fifo[k]=page;
    }
    if(mprotect((void*)page,ps,PROT_READ)) _exit(122);
    atomic_flag_clear_explicit(&busy,memory_order_release);
}
static void checkpoint(void) {
    if(!phase) {
        path=getenv("LAYOUT_TRACE");
        if(!path) return;
        lo=g_pm.bundle_base; len=g_pm.bundle_size; ps=(uintptr_t)sysconf(_SC_PAGESIZE);
        if(!lo || lo%ps || !len || len%ps || g_pm.is_fork) _exit(123);
        const char *w=getenv("LAYOUT_WINDOW");
        window=w?strtoull(w,NULL,10):0;
        if(window>65536) _exit(124);
        cap=window?8000000:4*(len/ps);
        events=calloc(cap,sizeof *events);
        fifo=calloc(window+1,sizeof *fifo);
        if(!events || !fifo) _exit(124);
        struct sigaction action={0};
        sigemptyset(&action.sa_mask);
        action.sa_sigaction=fault;
        action.sa_flags=SA_SIGINFO;
        if(sigaction(SIGBUS,&action,NULL)||sigaction(SIGSEGV,&action,NULL)) _exit(124);
    }
    if(phase==3) {
        if(mprotect((void*)lo,len,PROT_READ)) _exit(124);
        FILE *f=fopen(path,"wb");
        if(!f || fwrite(events,sizeof *events,used,f)!=used || fclose(f)) _exit(124);
        return;
    }
    phase++;
    memset(fifo,0,window*sizeof *fifo);
    if(mprotect((void*)lo,len,PROT_NONE)) _exit(124);
}
LEAN_EXPORT lean_obj_res compact_mem_json(void) {
    lean_obj_res r=runner_mem_json();
    checkpoint();
    return r;
}
