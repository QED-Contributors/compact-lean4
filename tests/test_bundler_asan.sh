#!/bin/bash
# ASan + UBSan fuzz & malformed-input suite for src/bundler.c.
set -eu
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/compact-lean4-asan-XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

CC="${CC:-cc}"
SAN_FLAGS="-fsanitize=undefined"
if "$CC" -std=c11 -O1 -fsanitize=address -x c - -o "$TMP/asan-probe" <<< 'int main(void){return 0;}' >/dev/null 2>&1; then
  if python3 -c "import subprocess, sys; sys.exit(0 if subprocess.run([sys.argv[1]], timeout=3).returncode == 0 else 1)" "$TMP/asan-probe" >/dev/null 2>&1; then
    SAN_FLAGS="-fsanitize=address,undefined"
  else
    echo "note: ASan runtime unavailable/hung on this host; running UBSan only (full ASan+UBSan runs when supported)" >&2
  fi
fi
"$CC" -std=c11 -O1 -g -Wall -Wextra -Werror \
  $SAN_FLAGS -fno-omit-frame-pointer \
  "$ROOT/src/bundler.c" -o "$TMP/bundler-asan"

python3 -u - "$TMP" <<'PY'
import os, struct, subprocess, sys
from pathlib import Path

tmp = Path(sys.argv[1])
bin_path = tmp / "bundler-asan"

def write_v3(path: Path, base: int, body: bytes, root: int | None = None, data_size: int | None = None):
    hdr = bytearray(104)
    hdr[0:5] = b"olean"
    hdr[5] = 3
    dsz = (8 + len(body)) if data_size is None else data_size
    rt = (base + 104) if root is None else root
    struct.pack_into("<Q", hdr, 80, base)
    struct.pack_into("<Q", hdr, 88, dsz)
    struct.pack_into("<Q", hdr, 96, rt)
    path.write_bytes(bytes(hdr) + body)

def mk_ctor0_obj(field0: int, field1: int) -> bytes:
    # m_rc(4)=0, m_cs_sz(2)=24, m_other(1)=2, m_tag(1)=0, two ptr fields
    return struct.pack("<IHBBQQ", 0, 24, 2, 0, field0, field1)

def run_case(name: str, manifest_lines: list[str], incr_path: Path, mode: str, expect_ok: bool, extra_args: list[str] = ()):
    mf = tmp / f"{name}.tsv"
    mf.write_text("\n".join(manifest_lines) + "\n")
    ob = tmp / f"{name}.bundle"
    oi = tmp / f"{name}.incr"
    om = tmp / f"{name}.json"
    cmd = [str(bin_path), *extra_args, str(mf), str(incr_path), str(ob), str(oi), str(om), mode]
    env = os.environ.copy()
    env["ASAN_OPTIONS"] = "detect_leaks=0:abort_on_error=1"
    env["UBSAN_OPTIONS"] = "print_stacktrace=1:halt_on_error=1"
    p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=5)
    assert "AddressSanitizer" not in p.stderr and "runtime error:" not in p.stderr, (name, p.stderr)
    if expect_ok:
        assert p.returncode == 0, (name, p.returncode, p.stderr)
    else:
        assert p.returncode != 0, (name, "expected non-zero exit", p.stderr)
    print(f"  [PASS] {name} (rc={p.returncode})")

# 1. Valid minimal bundle + incr (self ptr + cross-region ptr + tagged scalar)
c1 = tmp / "c1.olean"
c2 = tmp / "c2.olean"
inc = tmp / "ok.incr"
b1, b2, bi = 0x5000000000, 0x6000000000, 0x7000000000
write_v3(c1, b1, mk_ctor0_obj(b1 + 104, 1))
write_v3(c2, b2, mk_ctor0_obj(b1 + 104, 3))
write_v3(inc, bi, mk_ctor0_obj(b2 + 104, 5))
run_case("valid_priv", [f"olean\t{c1}", f"olean\t{c2}"], inc, "priv", True)

# 2. Malformed magic
bad_magic = tmp / "bad_magic.olean"
bad_magic.write_bytes(b"NOPE!" + b"\x00" * 120)
run_case("bad_magic", [f"olean\t{bad_magic}"], inc, "priv", False)

# 3. Truncated v3 data_size exceeding file size
bad_dsz = tmp / "bad_dsz.olean"
write_v3(bad_dsz, b1, mk_ctor0_obj(1, 1), data_size=99999)
run_case("overflow_data_size", [f"olean\t{bad_dsz}"], inc, "priv", False)

# 4. Overlapping orig_base ranges
ov1, ov2 = tmp / "ov1.olean", tmp / "ov2.olean"
write_v3(ov1, b1, mk_ctor0_obj(1, 1))
write_v3(ov2, b1 + 16, mk_ctor0_obj(1, 1))
run_case("overlap_ranges", [f"olean\t{ov1}", f"olean\t{ov2}"], inc, "priv", False)

# 5. Array msz > mcap overflow
bad_arr = tmp / "bad_arr.olean"
bad_arr.write_bytes(b"")
arr_obj = struct.pack("<IHBBQQ", 0, 0, 0, 246, 5, 2)
write_v3(bad_arr, b1, arr_obj)
run_case("bad_array_msz_gt_mcap", [f"olean\t{bad_arr}"], inc, "priv", False)

# 6. MPZ INT32_MIN negation UB guard
bad_mpz = tmp / "bad_mpz.olean"
mpz_obj = struct.pack("<IHBBiiQ", 0, 0, 0, 250, 0, -2147483648, 0)
write_v3(bad_mpz, b1, mpz_obj)
run_case("bad_mpz_int32_min", [f"olean\t{bad_mpz}"], inc, "priv", False)

# 7. Unmatched dangling pointer
bad_ptr = tmp / "bad_ptr.olean"
write_v3(bad_ptr, b1, mk_ctor0_obj(0xDEADBEEF00, 1))
run_case("unmatched_ptr", [f"olean\t{bad_ptr}"], inc, "priv", False)

# 8. Non-root ref into excluded oleanPrivate region
priv_reg = tmp / "priv.olean.private"
write_v3(priv_reg, 0x8000000000, mk_ctor0_obj(1, 1) + mk_ctor0_obj(1, 1))
bad_exc = tmp / "bad_exc.incr"
write_v3(bad_exc, bi, mk_ctor0_obj(0x8000000000 + 104 + 24, 1))
run_case("excluded_nonroot_ref", [f"olean\t{c1}", f"oleanPrivate\t{priv_reg}"], bad_exc, "exp", False)

# 9. Excluded root in CompactedRegion.root (allowed with --strict-excluded) vs other site (rejected)
ok_exc = tmp / "ok_exc.incr"
# CompactedRegion layout: tag=0, nobj=2, cs_sz=56, field1=root
cr_obj = struct.pack("<IHBBQQ", 0, 56, 2, 0, 1, 0x8000000000 + 104) + (b"\x00" * 32)
write_v3(ok_exc, bi, cr_obj)
run_case("excluded_root_in_cr_ok", [f"olean\t{c1}", f"oleanPrivate\t{priv_reg}"], ok_exc, "exp", True, ["--strict-excluded"])
bad_site = tmp / "bad_site.incr"
write_v3(bad_site, bi, mk_ctor0_obj(0x8000000000 + 104, 1))
run_case("excluded_root_other_site_rejected", [f"olean\t{c1}", f"oleanPrivate\t{priv_reg}"], bad_site, "exp", False, ["--strict-excluded"])

# 10. Unsupported LeanExternal tag 254
bad_tag = tmp / "bad_tag.olean"
write_v3(bad_tag, b1, struct.pack("<IHBBQQ", 0, 24, 0, 254, 0, 0))
run_case("unsupported_tag_254", [f"olean\t{bad_tag}"], inc, "priv", False)

# 11. Overlapping --bundle-base and --incr-base
run_case("overlapping_cli_bases", [f"olean\t{c1}"], inc, "priv", False,
         ["--bundle-base", "0x200000000000", "--incr-base", "0x200000000000"])

print("ASan/UBSan bundler suite: 12/12 passed.")
PY
