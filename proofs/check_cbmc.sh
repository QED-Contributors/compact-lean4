#!/bin/bash
# Bounded model checking (CBMC) of production src/bundler.c memory safety,
# integer overflow freedom, pointer relocation soundness, and stream parser bounds.
set -eu
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v cbmc >/dev/null 2>&1; then
    echo "compact-lean4: cbmc not found in PATH" >&2
    exit 1
fi

COMMON_FLAGS=(
    --object-bits 12
    --bounds-check
    --pointer-check
    --signed-overflow-check
    --unsigned-overflow-check
    --div-by-zero-check
    --unwinding-assertions
)

echo "[CBMC 1/4] harness_arith_and_align..."
cbmc "$SCRIPT_DIR/cbmc_bundler.c" --function harness_arith_and_align "${COMMON_FLAGS[@]}"

echo "[CBMC 2/4] harness_parse_region_header..."
cbmc "$SCRIPT_DIR/cbmc_bundler.c" --function harness_parse_region_header "${COMMON_FLAGS[@]}" --unwind 106

echo "[CBMC 3/4] harness_relocate_ptr..."
cbmc "$SCRIPT_DIR/cbmc_bundler.c" --function harness_relocate_ptr "${COMMON_FLAGS[@]}" --unwind 8

echo "[CBMC 4/4] harness_relocate_buffer..."
cbmc "$SCRIPT_DIR/cbmc_bundler.c" --function harness_relocate_buffer "${COMMON_FLAGS[@]}" --unwind 6

echo "All 4 CBMC harnesses for src/bundler.c verified (0 memory/bounds/overflow violations)."
