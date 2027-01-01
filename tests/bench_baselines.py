#!/usr/bin/env python3
"""Benchmark compact-lean4 against stock Lean 4.36 baselines:
  1. Stock `lean` CLI
  2. Stock `lean --incr-load=<header.incr>` (Lean's built-in incremental snapshot)
  3. Warmed persistent `lean --server` (LSP worker keeping Mathlib resident)
  4. `compact-lean` (`priv` 2-mmap bundle)
  5. `compact-lean` experimental `fork` server (2-mmap pre-initialized parent)
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
CORPUS = ROOT / "tests" / "corpus"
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
    env.setdefault("LEAN_NUM_THREADS", "1")
    return env


def run_timed(cmd: list[str], env: dict[str, str], timeout: int = 120) -> dict:
    t0 = time.perf_counter()
    if sys.platform == "darwin":
        p = subprocess.run(["/usr/bin/time", "-l", *cmd], env=env, capture_output=True, text=True, timeout=timeout, cwd=ROOT)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        def grab(pat: str) -> float:
            m = re.search(pat, p.stderr)
            return float(m.group(1).replace(",", ".")) if m else 0.0
        return {
            "rc": p.returncode,
            "real_ms": grab(r"(\d+[.,]\d+)\s+real") * 1000.0 or wall_ms,
            "user_ms": grab(r"(\d+[.,]\d+)\s+user") * 1000.0,
            "sys_ms": grab(r"(\d+[.,]\d+)\s+sys") * 1000.0,
            "max_rss_mib": grab(r"(\d+)\s+maximum resident set size") / 1048576.0,
            "footprint_mib": grab(r"(\d+)\s+peak memory footprint") / 1048576.0,
        }
    else:
        p = subprocess.run(["/usr/bin/time", "-v", *cmd], env=env, capture_output=True, text=True, timeout=timeout, cwd=ROOT)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        def grab(pat: str) -> float:
            m = re.search(pat, p.stderr)
            return float(m.group(1)) if m else 0.0
        return {
            "rc": p.returncode,
            "real_ms": wall_ms,
            "user_ms": grab(r"User time \(seconds\):\s*([\d.]+)") * 1000.0,
            "sys_ms": grab(r"System time \(seconds\):\s*([\d.]+)") * 1000.0,
            "max_rss_mib": grab(r"Maximum resident set size \(kbytes\):\s*(\d+)") / 1024.0,
            "footprint_mib": 0.0,
        }


def bench_series(label: str, cmd: list[str], env: dict[str, str], runs: int = 3) -> dict:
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
    }
    print(f"  [{label:26s}] real={med['real_ms']:6.1f}ms (u={med['user_ms']:5.1f} s={med['sys_ms']:5.1f}) rss={med['max_rss_mib']:6.1f}MiB fp={med['footprint_mib']:5.1f}MiB rc={med['rc']}", flush=True)
    return med


def _lsp_send(proc: subprocess.Popen, msg: dict) -> None:
    body = json.dumps(msg).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    proc.stdin.write(header + body)
    proc.stdin.flush()


def _lsp_recv(proc: subprocess.Popen) -> dict:
    headers = {}
    while True:
        line = proc.stdout.readline()
        if not line:
            raise EOFError("LSP server closed stdout")
        if line in (b"\r\n", b"\n"):
            break
        k, _, v = line.decode("ascii", errors="replace").partition(":")
        headers[k.strip().lower()] = v.strip()
    length = int(headers["content-length"])
    payload = proc.stdout.read(length)
    return json.loads(payload.decode("utf-8"))


def _darwin_proc_rusage(pid: int) -> tuple[float, float]:
    """Return (resident_mib, phys_footprint_mib) via libproc proc_pid_rusage on macOS."""
    if sys.platform != "darwin":
        return 0.0, 0.0
    import ctypes
    libproc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    # RUSAGE_INFO_V4 = 4, struct rusage_info_v4 size = 296 bytes (phys_footprint at offset 72, resident_size at offset 64)
    buf = (ctypes.c_uint64 * 40)()
    rc = libproc.proc_pid_rusage(ctypes.c_int(pid), ctypes.c_int(4), ctypes.byref(buf))
    if rc != 0:
        return 0.0, 0.0
    # struct rusage_info_v0..v4 layout:
    # uint8_t ri_uuid[16] (0..1), uint64_t ri_user_time(2), ri_system_time(3),
    # ri_pkg_idle_wkups(4), ri_interrupt_wkups(5), ri_pageins(6),
    # ri_wired_size(7), ri_resident_size(8), ri_phys_footprint(9)
    rss_mib = buf[8] / 1048576.0
    fp_mib = buf[9] / 1048576.0
    return rss_mib, fp_mib


def _child_pids_darwin(parent_pid: int) -> list[int]:
    if sys.platform != "darwin":
        return []
    import ctypes
    libproc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    arr = (ctypes.c_int * 64)()
    nbytes = libproc.proc_listchildpids(ctypes.c_int(parent_pid), ctypes.byref(arr), ctypes.sizeof(arr))
    if nbytes <= 0:
        return []
    return [arr[i] for i in range(nbytes // 4) if arr[i] > 0]


def bench_persistent_lsp(lean_bin: str, env: dict[str, str], files: dict[str, Path], repeats: int = 3) -> dict:
    """Measure a warmed persistent `lean --server` (watchdog + file worker) under `/usr/bin/time`."""
    if sys.platform == "darwin":
        cmd = ["/usr/bin/time", "-l", lean_bin, "--server"]
    else:
        cmd = ["/usr/bin/time", "-v", lean_bin, "--server"]
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=ROOT,
    )
    try:
        _lsp_send(proc, {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"processId": os.getpid(), "rootUri": ROOT.as_uri(), "capabilities": {}},
        })
        while True:
            msg = _lsp_recv(proc)
            if msg.get("id") == 1:
                break
        _lsp_send(proc, {"jsonrpc": "2.0", "method": "initialized", "params": {}})

        uri = (CORPUS / "Simple.lean").as_uri()
        simple_text = files["Simple"].read_text(encoding="utf-8")

        def wait_version_done(target_version: int) -> list[dict]:
            diags: list[dict] = []
            while True:
                msg = _lsp_recv(proc)
                method = msg.get("method")
                params = msg.get("params") or {}
                if method == "textDocument/publishDiagnostics":
                    if params.get("version") in (None, target_version):
                        diags = params.get("diagnostics", [])
                elif method == "$/lean/fileProgress":
                    td_ver = (params.get("textDocument") or {}).get("version")
                    if td_ver == target_version and params.get("processing") == []:
                        return diags

        # Cold open (imports Mathlib into worker memory once)
        t0 = time.perf_counter()
        _lsp_send(proc, {
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "lean4", "version": 1, "text": simple_text}},
        })
        cold_diags = wait_version_done(1)
        cold_ms = (time.perf_counter() - t0) * 1000.0
        cold_errors = [d for d in cold_diags if d.get("severity") == 1]

        version = 1
        results = {}
        for name, fpath in files.items():
            text = fpath.read_text(encoding="utf-8")
            times = []
            errors = 0
            # Keep exact `import Mathlib` header warm in worker memory,
            # but vary a unique namespace around the body so Lean genuinely re-elaborates
            # every theorem and tactic from scratch on each run.
            lines = text.splitlines(keepends=True)
            header = lines[0]
            body = "".join(lines[1:])
            for k in range(repeats + 1):
                version += 1
                body_text = f"{header}\nnamespace BenchRun{version}\n{body}\nend BenchRun{version}\n"
                t1 = time.perf_counter()
                _lsp_send(proc, {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": uri, "version": version},
                        "contentChanges": [{"text": body_text}],
                    },
                })
                diags = wait_version_done(version)
                dt = (time.perf_counter() - t1) * 1000.0
                if k > 0:
                    times.append(dt)
                    if any(d.get("severity") == 1 for d in diags):
                        errors += 1
            results[name] = {
                "warm_median_ms": round(statistics.median(times), 1),
                "runs_ms": [round(x, 1) for x in times],
                "error_runs": errors,
            }

        _lsp_send(proc, {"jsonrpc": "2.0", "id": 99, "method": "shutdown", "params": None})
        _lsp_send(proc, {"jsonrpc": "2.0", "method": "exit", "params": None})
        proc.stdin.close()
        stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
        proc.wait(timeout=15)

        if sys.platform == "darwin":
            def grab(pat: str) -> float:
                m = re.search(pat, stderr_text)
                return float(m.group(1).replace(",", ".")) if m else 0.0
            worker_rss = grab(r"(\d+)\s+maximum resident set size") / 1048576.0
            worker_fp = grab(r"(\d+)\s+peak memory footprint") / 1048576.0
        else:
            def grab(pat: str) -> float:
                m = re.search(pat, stderr_text)
                return float(m.group(1)) if m else 0.0
            worker_rss = grab(r"Maximum resident set size \(kbytes\):\s*(\d+)") / 1024.0
            worker_fp = 0.0

        out = {
            "cold_import_ms": round(cold_ms, 1),
            "cold_errors": len(cold_errors),
            "worker_rss_mib": round(worker_rss, 1),
            "worker_fp_mib": round(worker_fp, 1),
            "files": results,
        }
        print(
            f"  [persistent lean --worker ] cold={out['cold_import_ms']}ms "
            f"Simple={results['Simple']['warm_median_ms']}ms Profile={results['Profile']['warm_median_ms']}ms "
            f"max_rss={out['worker_rss_mib']}MiB fp={out['worker_fp_mib']}MiB",
            flush=True,
        )
        return out
    finally:
        if proc.poll() is None:
            proc.kill()


def main() -> int:
    env = get_env()
    lean_bin = str(Path(env["LEAN_SYSROOT"]) / "bin/lean")
    bundle_priv = Path(os.environ.get("COMPACT_BUNDLE_PRIV") or (ROOT / ".build/bundle-priv"))
    runner = Path(os.environ.get("COMPACT_RUNNER_BIN") or (ROOT / ".build/compact-lean-bin"))

    simple = CORPUS / "Simple.lean"
    profile = CORPUS / "Profile.lean"

    report: dict = {"platform": sys.platform}
    with tempfile.TemporaryDirectory(prefix="compact-lean-incr-bench-") as tmp:
        tmp_dir = Path(tmp)
        probe = tmp_dir / "Header.lean"
        probe.write_text("import Mathlib\n", encoding="utf-8")
        incr = tmp_dir / "header.incr"

        print("=== Building stock --incr-header-save snapshot ===")
        t0 = time.perf_counter()
        subprocess.run([lean_bin, f"--incr-header-save={incr}", str(probe)], env=env, check=True)
        report["incr_save_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        report["incr_size_mib"] = round(incr.stat().st_size / 1048576.0, 1)
        print(f"  saved {incr.name} ({report['incr_size_mib']} MiB) in {report['incr_save_ms']} ms", flush=True)

        print("=== Stock lean vs stock --incr-load vs compact-lean ===")
        report["cli"] = [
            bench_series("stock lean Simple", [lean_bin, str(simple)], env, runs=3),
            bench_series("stock lean Profile", [lean_bin, str(profile)], env, runs=3),
            bench_series("stock --incr-load Simple", [lean_bin, f"--incr-load={incr}", str(simple)], env, runs=3),
            bench_series("stock --incr-load Profile", [lean_bin, f"--incr-load={incr}", str(profile)], env, runs=3),
        ]
        if runner.is_file() and bundle_priv.is_dir():
            report["cli"].extend([
                bench_series("compact-priv Simple", [str(runner), "--bundle-dir", str(bundle_priv), str(simple)], env, runs=3),
                bench_series("compact-priv Profile", [str(runner), "--bundle-dir", str(bundle_priv), str(profile)], env, runs=3),
            ])

    print("=== Warmed persistent lean --server (LSP worker) ===")
    report["persistent_lsp"] = bench_persistent_lsp(lean_bin, env, {"Simple": simple, "Profile": profile}, repeats=3)

    out_path = RESULTS / "baselines.json"
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Saved {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
