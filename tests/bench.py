#!/usr/bin/env python3
"""Benchmark stock Lean 4.36.0 vs compact-lean4 (priv, exp, and experimental fork)."""
from __future__ import annotations

import concurrent.futures
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import time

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


def run_timed(cmd: list[str], env: dict[str, str], timeout: int = 120) -> dict:
    t0 = time.perf_counter()
    if sys.platform == "darwin":
        p = subprocess.run(["/usr/bin/time", "-l", *cmd], env=env, capture_output=True, text=True, timeout=timeout, cwd=ROOT)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        def grab(pat: str) -> float:
            m = re.search(pat, p.stderr)
            return float(m.group(1).replace(",", ".")) if m else 0.0
        tm = re.search(r"\[COMPACT-TIMING\].*", p.stderr)
        return {
            "rc": p.returncode,
            "real_ms": grab(r"(\d+[.,]\d+)\s+real") * 1000.0 or wall_ms,
            "user_ms": grab(r"(\d+[.,]\d+)\s+user") * 1000.0,
            "sys_ms": grab(r"(\d+[.,]\d+)\s+sys") * 1000.0,
            "max_rss_mib": grab(r"(\d+)\s+maximum resident set size") / 1048576.0,
            "footprint_mib": grab(r"(\d+)\s+peak memory footprint") / 1048576.0,
            "timing_line": tm.group(0) if tm else None,
        }
    else:
        p = subprocess.run(["/usr/bin/time", "-v", *cmd], env=env, capture_output=True, text=True, timeout=timeout, cwd=ROOT)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        def grab(pat: str) -> float:
            m = re.search(pat, p.stderr)
            return float(m.group(1)) if m else 0.0
        m_mem = re.search(r"\[COMPACT-MEM\] final=(\{.*\})", p.stderr)
        fp_mib = 0.0
        if m_mem:
            try:
                mem_doc = json.loads(m_mem.group(1))
                fp_mib = float(mem_doc.get("pss_mib", 0.0))
            except (ValueError, TypeError):
                fp_mib = 0.0
        tm = re.search(r"\[COMPACT-TIMING\].*", p.stderr)
        return {
            "rc": p.returncode,
            "real_ms": wall_ms,
            "user_ms": grab(r"User time \(seconds\):\s*([\d.]+)") * 1000.0,
            "sys_ms": grab(r"System time \(seconds\):\s*([\d.]+)") * 1000.0,
            "max_rss_mib": grab(r"Maximum resident set size \(kbytes\):\s*(\d+)") / 1024.0,
            "footprint_mib": fp_mib,
            "timing_line": tm.group(0) if tm else None,
        }


def bench_series(label: str, cmd: list[str], env: dict[str, str], runs: int = 3) -> dict:
    # Warm-up + measured runs
    out = [run_timed(cmd, env) for _ in range(runs + 1)]
    warm = out[1:]
    med = {
        "label": label,
        "rc": [r["rc"] for r in warm],
        "real_ms": round(statistics.median(r["real_ms"] for r in warm), 1),
        "user_ms": round(statistics.median(r["user_ms"] for r in warm), 1),
        "sys_ms": round(statistics.median(r["sys_ms"] for r in warm), 1),
        "max_rss_mib": round(statistics.median(r["max_rss_mib"] for r in warm), 1),
        "footprint_mib": round(statistics.median(r["footprint_mib"] for r in warm), 1),
        "sample_timing": warm[-1]["timing_line"],
    }
    print(f"  [{label:22s}] real={med['real_ms']:6.1f}ms (u={med['user_ms']:5.1f} s={med['sys_ms']:5.1f}) rss={med['max_rss_mib']:6.1f}MiB fp={med['footprint_mib']:5.1f}MiB")
    return med


def bench_parallel8(label: str, cmds: list[list[str]], env: dict[str, str]) -> dict:
    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(cmds)) as ex:
        res = list(ex.map(lambda c: run_timed(c, env), cmds))
    wall_ms = (time.perf_counter() - t0) * 1000.0
    out = {
        "label": label,
        "wall_ms": round(wall_ms, 1),
        "rcs": [r["rc"] for r in res],
        "median_rss_mib": round(statistics.median(r["max_rss_mib"] for r in res), 1),
        "median_fp_mib": round(statistics.median(r["footprint_mib"] for r in res), 1),
    }
    print(f"  [{label:22s}] 8-way wall={out['wall_ms']:6.1f}ms rcs={out['rcs']} med_rss={out['median_rss_mib']:5.1f}MiB med_fp={out['median_fp_mib']:5.1f}MiB")
    return out


def bench_fork8(label: str, bundle_dir: Path, files: list[Path], env: dict[str, str]) -> dict:
    fenv = env.copy()
    fenv["COMPACT_EXPERIMENTAL_FORK"] = "1"
    fenv["COMPACT_STAT_DIR"] = str(BUILD)
    if sys.platform.startswith("linux"):
        fenv.setdefault("UV_USE_IO_URING", "0")
    t_start = time.perf_counter()
    proc = subprocess.Popen(
        [str(BUILD / "compact-lean-bin"), "--bundle-dir", str(bundle_dir), "fork"],
        env=fenv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT
    )
    try:
        ready = proc.stdout.readline().strip()
        assert ready == "READY", f"expected READY, got {ready!r}"
        ready_ms = (time.perf_counter() - t_start) * 1000.0
        # 1 warmup + 3 measured batches
        batches = []
        for _ in range(4):
            t0 = time.perf_counter()
            proc.stdin.write("\t".join(str(f) for f in files) + "\n")
            proc.stdin.flush()
            rows = [proc.stdout.readline().strip().split() for _ in files]
            dt = (time.perf_counter() - t0) * 1000.0
            stats = []
            for i in range(len(files)):
                parts = (BUILD / f"job{i}.stat").read_text().split()
                stats.append({
                    "rc": int(rows[i][0]),
                    "peak_rss_mib": int(rows[i][1]) / 1048576.0,
                    "footprint_mib": int(parts[2]) / 1048576.0,
                })
            batches.append({"wall_ms": dt, "stats": stats})
        warm = batches[1:]
        proc.stdin.close()
        stderr = proc.stderr.read()
        proc.wait(timeout=10)
        parent_line = next((ln for ln in stderr.splitlines() if ln.startswith("parent ready:")), "")
        ok_stats = [s for b in warm for s in b["stats"] if s["rc"] == 0]
        if not ok_stats:
            raise RuntimeError(f"fork benchmark {label} had zero successful runs")
        out = {
            "label": label,
            "ready_ms": round(ready_ms, 1),
            "parent": parent_line,
            "wall_ms": round(statistics.median(b["wall_ms"] for b in warm), 1),
            "median_child_rss_mib": round(statistics.median(s["peak_rss_mib"] for s in ok_stats), 1),
            "median_child_fp_mib": round(statistics.median(s["footprint_mib"] for s in ok_stats), 1),
            "nonzero_rcs": sum(1 for b in warm for s in b["stats"] if s["rc"] != 0),
        }
        print(f"  [{label:22s}] ready={out['ready_ms']:5.1f}ms 8-way wall={out['wall_ms']:5.1f}ms med_rss={out['median_child_rss_mib']:5.1f}MiB med_fp={out['median_child_fp_mib']:4.1f}MiB | {parent_line}")
        return out
    finally:
        if proc.poll() is None:
            proc.kill()


def main() -> int:
    env = get_env()
    stock = str(Path(env["LEAN_SYSROOT"]) / "bin/lean")
    runner = str(BUILD / "compact-lean-bin")
    bpriv = BUILD / "bundle-priv"
    bexp = BUILD / "bundle-exp"
    prof = CORPUS / "Profile.lean"
    simp = CORPUS / "Simple.lean"
    modf = CORPUS / "21_module_public_import.lean"
    distinct8 = [CORPUS / n for n in (
        "01_nat_modeq.lean", "02_simp_lists.lean", "04_ring_poly.lean", "06_omega_arith.lean",
        "07_linarith_real.lean", "10_norm_num.lean", "11_aesop_logic.lean", "18_category_theory.lean",
    )]

    report = {"single": [], "parallel8": [], "fork8": []}
    print("=== Single-Process Warm Medians ===")
    report["single"].append(bench_series("stock Profile", [stock, str(prof)], env, runs=2))
    report["single"].append(bench_series("stock Simple", [stock, str(simp)], env, runs=2))
    report["single"].append(bench_series("compact-priv Profile", [runner, "--bundle-dir", str(bpriv), "--verbose", str(prof)], env))
    report["single"].append(bench_series("compact-priv Simple", [runner, "--bundle-dir", str(bpriv), "--verbose", str(simp)], env))
    report["single"].append(bench_series("compact-exp module", [runner, "--bundle-dir", str(bexp), "--verbose", str(modf)], env))

    print("=== 8-Way Parallel CLI ===")
    report["parallel8"].append(bench_parallel8("priv 8x Profile", [[runner, "--bundle-dir", str(bpriv), str(prof)]] * 8, env))
    report["parallel8"].append(bench_parallel8("priv 8x distinct", [[runner, "--bundle-dir", str(bpriv), str(f)] for f in distinct8], env))
    report["parallel8"].append(bench_parallel8("exp 8x module", [[runner, "--bundle-dir", str(bexp), str(modf)]] * 8, env))

    print("=== 8-Way Experimental Fork on 2-mmap Bundle ===")
    report["fork8"].append(bench_fork8("fork-priv 8x Profile", bpriv, [prof] * 8, env))
    report["fork8"].append(bench_fork8("fork-priv 8x distinct", bpriv, distinct8, env))
    report["fork8"].append(bench_fork8("fork-exp 8x module", bexp, [modf] * 8, env))

    (RESULTS / "bench.json").write_text(json.dumps(report, indent=2) + "\n")
    print(f"\nSaved {RESULTS / 'bench.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
