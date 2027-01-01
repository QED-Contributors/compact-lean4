/*
 * CBMC bounded model checking harnesses for the production C bundler
 * (src/bundler.c), included verbatim with zero duplicate logic.
 *
 * Verifies memory safety, pointer/bounds safety, arithmetic overflow freedom,
 * and fail-closed relocation/parsing postconditions across symbolic inputs:
 *   1. harness_arith_and_align        (u64_add_ok, u64_mul_ok, align_up)
 *   2. harness_parse_region_header    (symbolic 104B header + symbolic file_size)
 *   3. harness_relocate_ptr           (symbolic disjoint regions + symbolic 64-bit ptr)
 *   4. harness_relocate_buffer        (symbolic 128B region with arbitrary Lean object tags)
 */

#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#else
#define _POSIX_C_SOURCE 200809L
#endif

#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

/* Model fail-closed fatal exits cleanly: any path calling exit() halts with zero UB. */
static void cbmc_fatal_exit(int code) {
    (void)code;
    __CPROVER_assume(0);
}
#define exit(c) cbmc_fatal_exit(c)
#define fprintf(...) ((void)0)
#define main bundler_production_main

#include "../src/bundler.c"

#undef main
#undef fprintf
#undef exit

uint8_t nondet_u8(void);
uint16_t nondet_u16(void);
uint32_t nondet_u32(void);
uint64_t nondet_u64(void);
int nondet_int(void);

/* 1. Exact overflow-checked arithmetic & alignment */
void harness_arith_and_align(void) {
    uint64_t a = nondet_u64();
    uint64_t b = nondet_u64();
    uint64_t out = 0;

    int add_ok = u64_add_ok(a, b, &out);
    if (add_ok) {
        assert(a <= UINT64_MAX - b);
        assert(out == a + b);
        assert(out >= a && out >= b);
    } else {
        assert(a > UINT64_MAX - b);
    }

    /* Check u64_mul_ok across all element widths used in bundler.c (0, 1, 2, 4, 8, 16, 127)
     * and arbitrary full 64-bit counts `cnt` using exact 128-bit specification. */
    uint64_t cnt = nondet_u64();
    uint8_t sel = nondet_u8();
    uint64_t elem = (sel == 0) ? 0ULL :
                    (sel == 1) ? 1ULL :
                    (sel == 2) ? 2ULL :
                    (sel == 3) ? 4ULL :
                    (sel == 4) ? 8ULL :
                    (sel == 5) ? 16ULL : 127ULL;
    __uint128_t exact = (__uint128_t)cnt * (__uint128_t)elem;
    int mul_ok = u64_mul_ok(cnt, elem, &out);
    if (mul_ok) {
        assert(exact <= (__uint128_t)UINT64_MAX);
        assert((__uint128_t)out == exact);
    } else {
        assert(exact > (__uint128_t)UINT64_MAX);
    }

    uint64_t x = nondet_u64();
    uint8_t align_choice = nondet_u8();
    uint64_t align = (align_choice == 0) ? 8ULL :
                     (align_choice == 1) ? 64ULL :
                     (align_choice == 2) ? 4096ULL : 16384ULL;
    uint64_t aligned = align_up(x, align);
    assert(aligned >= x);
    assert((aligned % align) == 0);
    assert(aligned - x < align);
}

/* 2. Exhaustive symbolic verification of parse_region_header */
void harness_parse_region_header(void) {
    uint8_t hdr[104];
    for (size_t i = 0; i < sizeof(hdr); i++) {
        hdr[i] = nondet_u8();
    }
    uint64_t file_size = nondet_u64();
    RegionRec r;
    memset(&r, 0, sizeof(r));

    parse_region_header(hdr, file_size, "sym.olean", &r);

    /* Postconditions guaranteed on every non-exiting parse */
    assert(r.ver == 2 || r.ver == 3);
    assert(r.hdr_sz == (r.ver == 2 ? 96U : 104U));
    assert(r.orig_base != 0);
    assert(r.hdr_sz <= r.data_end);
    assert(r.data_end <= r.file_size);
    assert(r.file_size == file_size);
    assert(r.orig_end == r.orig_base + r.data_end);
    assert(r.orig_end > r.orig_base);
}

/* 3. Symbolic verification of relocate_ptr binary search, MRU cache, & fail-closed rules */
void harness_relocate_ptr(void) {
    memset(&g_b, 0, sizeof(g_b));
    RegionRec regs[4];
    uint32_t idx[4] = {0, 1, 2, 3};
    memset(regs, 0, sizeof(regs));

    uint64_t cursor = 0x10000ULL;
    uint64_t new_cursor = 0x200000000000ULL;
    for (size_t i = 0; i < 4; i++) {
        uint64_t gap = (uint64_t)nondet_u16() * 64ULL;
        uint64_t sz = 128ULL + (uint64_t)nondet_u16() * 8ULL;
        cursor += gap;
        regs[i].orig_base = cursor;
        regs[i].data_end = sz;
        regs[i].orig_end = cursor + sz;
        regs[i].orig_root = cursor + 96ULL;
        regs[i].included = (nondet_u8() & 1U);
        if (regs[i].included) {
            regs[i].new_base = new_cursor;
            new_cursor += sz + 64ULL;
        } else {
            regs[i].new_base = 0;
        }
        regs[i].path = "r.olean";
        cursor = regs[i].orig_end + 64ULL;
    }

    g_b.regs = regs;
    g_b.nregs = 4;
    g_b.sorted_idx = idx;

    const RegionRec *hint = NULL;
    uint8_t hint_sel = nondet_u8();
    if (hint_sel < 4) hint = &regs[hint_sel];

    int allow_zero_excluded = nondet_u8() & 1U;
    uint8_t obj_tag = nondet_u8();
    uint16_t cs_sz = nondet_u16();
    uint8_t nobj = nondet_u8();
    uint64_t field_idx = nondet_u8();
    uint64_t p = nondet_u64();

    uint64_t out = relocate_ptr(
        p, &regs[0], regs[0].new_base, &hint,
        allow_zero_excluded, obj_tag, cs_sz, nobj, field_idx, "ctx"
    );

    if (p == 0 || (p & 1ULL)) {
        assert(out == p);
        assert(g_b.unmatched == 0 && g_b.excluded_nonroots == 0);
    } else if (p >= regs[0].orig_base && p < regs[0].orig_end) {
        assert(out == regs[0].new_base + (p - regs[0].orig_base));
        assert(g_b.unmatched == 0 && g_b.excluded_nonroots == 0);
    } else {
        int found = -1;
        for (int i = 1; i < 4; i++) {
            if (p >= regs[i].orig_base && p < regs[i].orig_end) {
                found = i;
                break;
            }
        }
        if (found < 0) {
            assert(g_b.unmatched == 1);
            assert(out == p);
        } else if (regs[found].included) {
            assert(out == regs[found].new_base + (p - regs[found].orig_base));
            assert(g_b.unmatched == 0 && g_b.excluded_nonroots == 0);
        } else if (allow_zero_excluded && p == regs[found].orig_root) {
            assert(out == 1ULL);
            assert(g_b.excluded_roots_zeroed == 1);
            if (obj_tag == 0 && nobj == 2 && cs_sz == 56 && field_idx == 1) {
                assert(g_b.exc_root_tag0_f1 == 1 && g_b.exc_root_other_site == 0);
            } else {
                assert(g_b.exc_root_tag0_f1 == 0 && g_b.exc_root_other_site == 1);
            }
        } else {
            assert(g_b.excluded_nonroots == 1);
            assert(out == p);
        }
    }
}

/* 4. Symbolic memory-safety & bounds verification of relocate_buffer object scanner */
void harness_relocate_buffer(void) {
    memset(&g_b, 0, sizeof(g_b));
    uint8_t buf[128];
    /* First 96 bytes: header; remaining 32 bytes: completely symbolic Lean objects */
    memset(buf, 0, 96);
    uint64_t w0 = nondet_u64(), w1 = nondet_u64(), w2 = nondet_u64(), w3 = nondet_u64();
    memcpy(buf + 96,  &w0, 8);
    memcpy(buf + 104, &w1, 8);
    memcpy(buf + 112, &w2, 8);
    memcpy(buf + 120, &w3, 8);

    RegionRec self;
    memset(&self, 0, sizeof(self));
    self.hdr_sz = 96;
    self.file_size = 128;
    self.data_end = 96 + (uint64_t)(nondet_u8() % 33U); /* 96..128 */
    self.orig_base = 0x100000ULL;
    self.orig_end = self.orig_base + self.data_end;
    self.new_base = 0x200000000000ULL;
    self.orig_root = self.orig_base + 96ULL;
    self.included = 1;
    self.path = "sym.olean";

    uint32_t idx[1] = {0};
    g_b.regs = &self;
    g_b.nregs = 1;
    g_b.sorted_idx = idx;

    relocate_buffer(buf, &self, self.new_base, 0, "sym");
}
