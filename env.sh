# Source from compact-lean4 directory (or set COMPACT_LEAN_HOME).
ROOT="${COMPACT_LEAN_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
M="${MATHLIB_ROOT:-$HOME/mathlib4}"
L="${LEAN_ROOT:-$HOME/.elan/toolchains/leanprover--lean4---v4.36.0}"

export COMPACT_LEAN_HOME="$ROOT"
export L M
export LEAN_SYSROOT="$L"
export PATH="$L/bin:$PATH"

TESTED_LEAN_HASH="611c117bfaf7b7ae1cfcf246ce6fba31e8f509e9"

if [ ! -x "$L/bin/lean" ]; then
    echo "compact-lean4: missing Lean binary at $L/bin/lean" >&2
    return 1 2>/dev/null || exit 1
fi
ACTUAL_LEAN_HASH="$(lean --githash 2>/dev/null || true)"
if [ "$ACTUAL_LEAN_HASH" != "$TESTED_LEAN_HASH" ]; then
    if [ "${COMPACT_ALLOW_UNTESTED_TOOLCHAIN:-0}" = "1" ]; then
        echo "compact-lean4: warning: using untested Lean githash $ACTUAL_LEAN_HASH (tested: $TESTED_LEAN_HASH)" >&2
    else
        echo "compact-lean4: Lean githash mismatch ($ACTUAL_LEAN_HASH != $TESTED_LEAN_HASH); set COMPACT_ALLOW_UNTESTED_TOOLCHAIN=1 to override" >&2
        return 1 2>/dev/null || exit 1
    fi
fi
if [ ! -f "$M/.lake/build/lib/lean/Mathlib.olean" ]; then
    echo "compact-lean4: missing Mathlib.olean at $M/.lake/build/lib/lean/Mathlib.olean" >&2
    return 1 2>/dev/null || exit 1
fi

LEAN_PATH_BUILT=""
for pkg_dir in "$M"/.lake/packages/*/.lake/build/lib/lean; do
    if [ -d "$pkg_dir" ]; then
        LEAN_PATH_BUILT="${LEAN_PATH_BUILT}${pkg_dir}:"
    fi
done
export LEAN_PATH="${LEAN_PATH_BUILT}${M}/.lake/build/lib/lean"
