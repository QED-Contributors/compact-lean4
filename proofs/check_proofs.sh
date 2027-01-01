#!/bin/bash
# Verify BundleModel.lean (zero Mathlib required) with Lean's kernel,
# strict axiom check, and external checkers (leanchecker, lean4lean) when present.
set -eu
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

L="${LEAN_ROOT:-$HOME/.elan/toolchains/leanprover--lean4---v4.36.0}"
if [ ! -x "$L/bin/lean" ]; then
  if command -v lean >/dev/null 2>&1; then
    L="$(lean --print-prefix)"
  else
    echo "compact-lean4: missing Lean binary at $L/bin/lean" >&2
    exit 1
  fi
fi

cd "$SCRIPT_DIR"
OUT="$ROOT/.build/proofs"
mkdir -p "$OUT"
export LEAN_SYSROOT="$L"
export LEAN_PATH="$OUT${LEAN_PATH:+:$LEAN_PATH}"

THMS=(
  CompactLean4.Proofs.alignUp_ge
  CompactLean4.Proofs.alignUp_mod_eq_zero
  CompactLean4.Proofs.packFrom_pairwise_disjoint
  CompactLean4.Proofs.packFrom_all_aligned
  CompactLean4.Proofs.relocateIn_range
  CompactLean4.Proofs.relocateIn_even_preserved
  CompactLean4.Proofs.relocatePtr_tagged_passthrough
  CompactLean4.Proofs.relocatePtr_find_sound
  CompactLean4.Proofs.relocatePtr_injective
  CompactLean4.Proofs.validateStream_bounds
  CompactLean4.Proofs.lookupOverlay_eq_merge
  CompactLean4.Proofs.lookupOverlay_mem_iff
  CompactLean4.Proofs.lookupOverlay_empty_local
  CompactLean4.Proofs.findOverlay_eq_merge
  CompactLean4.Proofs.sibling_isolation
)

"$L/bin/lean" -DwarningAsError=true -o "$OUT/BundleModel.olean" BundleModel.lean

# Always verify every theorem's axioms directly via Lean (zero sorryAx / custom axioms).
{
  echo "import BundleModel"
  for t in "${THMS[@]}"; do
    echo "#print axioms $t"
  done
} > "$OUT/CheckAxioms.lean"
"$L/bin/lean" "$OUT/CheckAxioms.lean" > "$OUT/axioms.txt"
python3 - "$OUT/axioms.txt" "${#THMS[@]}" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
expected = int(sys.argv[2])
allowed = {"propext", "Classical.choice", "Quot.sound"}
lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
seen = 0
for ln in lines:
    if "does not depend on any axioms" in ln:
        seen += 1
        continue
    m = re.search(r"depends on axioms:\s*\[([^\]]*)\]", ln)
    if m:
        seen += 1
        ax = {x.strip() for x in m.group(1).split(",") if x.strip()}
        bad = ax - allowed
        if bad:
            raise SystemExit(f"forbidden axioms {bad} in: {ln}")
if seen != expected:
    raise SystemExit(f"expected {expected} axiom reports, got {seen}:\n{text}")
PY

if [ -x "$L/bin/leanexport" ]; then
  "$L/bin/leanexport" BundleModel -- "${THMS[@]}" > "$OUT/bundle_model.ndjson"
  if grep -q '"sorryAx"' "$OUT/bundle_model.ndjson"; then
    echo "ERROR: sorryAx detected in bundle_model.ndjson" >&2
    exit 1
  fi
  if [ -x "$L/bin/leanchecker" ]; then
    "$L/bin/leanchecker" --from-export "$OUT/bundle_model.ndjson"
  fi
  if [ -x "$L/bin/lean4lean" ]; then
    "$L/bin/lean4lean" --import "$OUT/bundle_model.ndjson"
  fi
elif [ -x "$L/bin/leanchecker" ]; then
  "$L/bin/leanchecker" BundleModel
fi

echo "All 15 BundleModel formal theorems verified (zero sorry, standard axioms only)."
