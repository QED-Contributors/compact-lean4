#!/usr/bin/env python3
"""End-to-end equivalence & security suite for compact-lean4 vs stock Lean v4.36.0."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
CORPUS = ROOT / "tests" / "corpus"
BUILD = ROOT / ".build"
RESULTS = ROOT / "results"
RESULTS.mkdir(exist_ok=True)


def get_env() -> dict[str, str]:
    lean_root = Path(os.environ.get("LEAN_ROOT") or Path.home() / ".elan/toolchains/leanprover--lean4---v4.36.0")
    mathlib_root = Path(os.environ.get("MATHLIB_ROOT") or Path.home() / "mathlib4")
    pkgs = sorted(str(p) for p in (mathlib_root / ".lake/packages").glob("*/.lake/build/lib/lean") if p.is_dir())
    env = os.environ.copy()
    env["LEAN_SYSROOT"] = str(lean_root)
    env["LEAN_PATH"] = ":".join([*pkgs, str(mathlib_root / ".lake/build/lib/lean")])
    env["PATH"] = f"{lean_root / 'bin'}:{env.get('PATH', '')}"
    return env


def norm_output(s: str) -> str:
    lines = []
    for ln in s.splitlines():
        if ln.startswith("[COMPACT-"):
            continue
        lines.append(ln.rstrip())
    return "\n".join(lines).strip()


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def run_cli(cmd: list[str], env: dict[str, str], timeout: int = 120) -> tuple[int, str, str]:
    p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout, cwd=ROOT)
    return p.returncode, norm_output(p.stdout), norm_output(p.stderr)


def check_corpus(env: dict[str, str]) -> dict:
    # Run compact-lean-bin directly so differential tests never silently fall back to stock lean.
    files = sorted(
        [p for p in CORPUS.glob("*.lean") if p.name not in ("Corpus.lean", "Overlay.lean", "Isolation.lean")]
    )
    runner = str(BUILD / "compact-lean-bin")
    bpriv = BUILD / "bundle-priv"
    bexp = BUILD / "bundle-exp"
    assert bpriv.is_dir() and bexp.is_dir(), "missing .build/bundle-priv or .build/bundle-exp"
    stock_bin = str(Path(env["LEAN_SYSROOT"]) / "bin" / "lean")
    report = {"total": len(files), "verdict_match": 0, "exact_msg_match": 0, "mismatches": []}
    for f in files:
        head = f.read_text(encoding="utf-8", errors="replace").lstrip()
        bdir = str(bexp if head.startswith("module") else bpriv)
        rc_c, out_c, err_c = run_cli([runner, "--bundle-dir", bdir, str(f)], env, timeout=60)
        rc_s, out_s, err_s = run_cli([stock_bin, str(f)], env, timeout=120)
        # Compare combined stdout+stderr diagnostics (stock Lean prints to stdout, Language.Lean.process matches).
        msg_c = "\n".join(x for x in (out_c, err_c) if x).strip()
        msg_s = "\n".join(x for x in (out_s, err_s) if x).strip()
        vm = (rc_c == rc_s)
        mm = (msg_c == msg_s)
        if vm:
            report["verdict_match"] += 1
        if mm:
            report["exact_msg_match"] += 1
        if not vm or not mm:
            report["mismatches"].append({"file": f.name, "rc_compact": rc_c, "rc_stock": rc_s, "compact": msg_c[:300], "stock": msg_s[:300]})
            print(f"  [DIFF] {f.name}: rc {rc_c} vs {rc_s} msg_eq={mm}")
        else:
            print(f"  [OK]   {f.name:32s} rc={rc_c}")
    return report


def check_olean_and_export(env: dict[str, str]) -> dict:
    runner = str(BUILD / "compact-lean-bin")
    bpriv = str(BUILD / "bundle-priv")
    stock_bin = str(Path(env["LEAN_SYSROOT"]) / "bin" / "lean")
    out_dir = BUILD / "verify_olean"
    out_dir.mkdir(parents=True, exist_ok=True)
    res = {}
    for name in ("Corpus.lean", "Overlay.lean"):
        src = CORPUS / name
        sc = out_dir / f"compact_{src.stem}.olean"
        ss = out_dir / f"stock_{src.stem}.olean"
        rc_c, _, err_c = run_cli([runner, "--bundle-dir", bpriv, "-o", str(sc), str(src)], env, timeout=120)
        rc_s, _, err_s = run_cli([stock_bin, "-o", str(ss), str(src)], env, timeout=120)
        assert rc_c == 0 and rc_s == 0, (name, rc_c, err_c, rc_s, err_s)
        hc, hs = sha256_file(sc), sha256_file(ss)
        assert hc == hs, f".olean SHA-256 mismatch for {name}: {hc} != {hs}"
        res[name] = {"sha256": hc, "bytes": sc.stat().st_size, "identical": True}
        print(f"  [OLEAN OK] {name}: {hc} ({sc.stat().st_size} B)")

    # External kernel verification of Corpus.olean via leanexport + leanchecker + lean4lean
    exp_env = env.copy()
    exp_env["LEAN_PATH"] = f"{out_dir}:{env['LEAN_PATH']}"
    ndjson = out_dir / "compact_Corpus.ndjson"
    mod_name = "compact_Corpus"
    # Copy to canonical module name Corpus.olean inside isolated dir for leanexport
    iso = out_dir / "iso_exp"
    iso.mkdir(exist_ok=True)
    (iso / "Corpus.olean").write_bytes((out_dir / "compact_Corpus.olean").read_bytes())
    exp_env["LEAN_PATH"] = f"{iso}:{env['LEAN_PATH']}"
    corpus_text = (CORPUS / "Corpus.lean").read_text()
    ns_m = re.search(r"^namespace\s+([A-Za-z0-9_.']+)", corpus_text, re.M)
    prefix = f"{ns_m.group(1)}." if ns_m else ""
    names = [f"{prefix}{n}" for n in re.findall(r"^theorem\s+([A-Za-z0-9_.']+)", corpus_text, re.M)]
    assert len(names) == 30, f"expected 30 theorems in Corpus.lean, got {len(names)}"
    print(f"  [EXPORT] checking {len(names)} Corpus theorems with leanexport + leanchecker + lean4lean...")
    with ndjson.open("wb") as fh:
        ep = subprocess.run([str(Path(env["LEAN_SYSROOT"]) / "bin/leanexport"), "Corpus", "--", *names],
                            env=exp_env, stdout=fh, stderr=subprocess.PIPE, check=True, timeout=180)
    assert b"PANIC" not in ep.stderr, f"leanexport panic: {ep.stderr[:400]!r}"
    assert ndjson.stat().st_size > 1_000_000, f"unexpectedly tiny export: {ndjson.stat().st_size} B"
    lc = subprocess.run([str(Path(env["LEAN_SYSROOT"]) / "bin/leanchecker"), "--from-export", str(ndjson)],
                        env=exp_env, capture_output=True, text=True, check=True, timeout=180)
    assert "accepts the solution" in lc.stdout, lc.stdout
    l4 = subprocess.run([str(Path(env["LEAN_SYSROOT"]) / "bin/lean4lean"), "--import", str(ndjson)],
                        env=exp_env, capture_output=True, text=True, check=True, timeout=180)
    m_decl = re.search(r"checked\s+(\d+)\s+declarations", l4.stdout)
    decl_count = int(m_decl.group(1)) if m_decl else 0
    assert decl_count >= 10000, f"unexpected lean4lean decl count: {l4.stdout!r}"
    res["kernel_replay"] = {"theorems": len(names), "ndjson_bytes": ndjson.stat().st_size, "declarations_checked": decl_count, "leanchecker": "ok", "lean4lean": "ok"}
    print(f"  [KERNEL OK] leanchecker & lean4lean accepted {len(names)} theorems / {decl_count} declarations ({ndjson.stat().st_size} B)")
    return res


def check_wrapper_fallback(env: dict[str, str]) -> dict:
    # A file with a non-Mathlib header must transparently fall back to stock Lean and succeed.
    probe = BUILD / "fallback_probe.lean"
    probe.write_text("theorem plain_no_mathlib : 2 + 2 = 4 := rfl\n")
    rc, out, err = run_cli([str(ROOT / "compact-lean"), str(probe)], env, timeout=60)
    assert rc == 0 and out == "", (rc, out, err)
    probe.unlink(missing_ok=True)
    print("  [FALLBACK OK] non-Mathlib header seamlessly fell back to stock lean")
    return {"non_mathlib_fallback": "ok"}


def check_fork_isolation(env: dict[str, str]) -> dict:
    fenv = env.copy()
    fenv["COMPACT_EXPERIMENTAL_FORK"] = "1"
    fenv["COMPACT_STAT_DIR"] = str(BUILD)
    bundle_dir = BUILD / "bundle-priv"
    if not bundle_dir.is_dir():
        raise AssertionError(f"missing {bundle_dir}; fork isolation test cannot be skipped")
    proc = subprocess.Popen(
        [str(BUILD / "compact-lean-bin"), "--bundle-dir", str(bundle_dir), "fork"],
        env=fenv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT
    )
    try:
        ready = proc.stdout.readline().strip()
        assert ready == "READY", f"fork server did not emit READY: {ready!r}"
        batch = "\t".join([
            str(CORPUS / "Overlay.lean") + f"|{BUILD / 'fork_Overlay.olean'}",
            str(CORPUS / "Isolation.lean"),
            str(CORPUS / "Profile.lean"),
            str(CORPUS / "Simple.lean"),
            str(CORPUS / "Invalid.lean"),
        ]) + "\n"
        proc.stdin.write(batch)
        proc.stdin.flush()
        rows = [proc.stdout.readline().strip().split() for _ in range(5)]
        codes = [int(r[0]) for r in rows]
        assert codes == [0, 1, 0, 0, 1], f"unexpected fork codes: {codes}"
        iso_log = (BUILD / "job1.log").read_text()
        assert "Unknown identifier `CompactOverlay.result`" in iso_log, iso_log
        ov_sha = sha256_file(BUILD / "fork_Overlay.olean")
        st_sha = sha256_file(BUILD / "verify_olean/stock_Overlay.olean")
        assert ov_sha == st_sha, (ov_sha, st_sha)
        print(f"  [FORK OK] batch codes={codes}, sibling isolation verified, Overlay.olean exact match")
        return {"codes": codes, "overlay_sha256": ov_sha, "isolation": "ok"}
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)


def main() -> int:
    env = get_env()
    print("=== 1. Corpus Equivalence (30 files vs stock lean 4.36.0) ===")
    corp = check_corpus(env)
    print(f"Corpus: verdict_match={corp['verdict_match']}/{corp['total']} exact_msg_match={corp['exact_msg_match']}/{corp['total']}")
    print("=== 2. Bit-Identical .olean & Kernel Replay ===")
    ol = check_olean_and_export(env)
    print("=== 3. Wrapper Fallback ===")
    fb = check_wrapper_fallback(env)
    print("=== 4. Experimental Fork Isolation ===")
    fk = check_fork_isolation(env)

    summary = {"corpus": corp, "olean_and_export": ol, "fallback": fb, "fork": fk}
    (RESULTS / "verify.json").write_text(json.dumps(summary, indent=2) + "\n")
    if corp["verdict_match"] != corp["total"] or corp["exact_msg_match"] != corp["total"]:
        return 1
    print("\nALL EQUIVALENCE CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
