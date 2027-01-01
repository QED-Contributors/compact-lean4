"""Warm batches of eight independent CLI processes. Run from repository root."""
import os
import statistics
import subprocess
import sys
import time
from lab import BASE, LAB, CORPUS, probe_env, save


def batch(directory, env, case):
    start = time.perf_counter_ns()
    children = [subprocess.Popen([".build/compact-lean-bin", "--bundle-dir", directory, case],
                                 env=env, stdout=subprocess.DEVNULL) for _ in range(8)]
    rss, errors = [], []
    for child in children:
        _, status, usage = os.wait4(child.pid, 0)
        child.returncode = os.waitstatus_to_exitcode(status)
        if child.returncode:
            errors.append(child.returncode)
        rss.append(round(usage.ru_maxrss/(1048576 if sys.platform=="darwin" else 1024), 2))
    if errors:
        raise RuntimeError(errors)
    return dict(batch_ms=round((time.perf_counter_ns()-start)/1e6, 2), rss_mib=rss)


if __name__ == "__main__":
    env = probe_env()["env"]
    variants = {"L0": BASE, "L3r": LAB/"bundle-L3r"}
    if sys.argv[1:] == ["D3"]:
        variants = {"L3r": LAB/"bundle-L3r", "D3": LAB/"bundle-D3"}
    elif sys.argv[1:]:
        raise SystemExit("usage: python3 layout/batch.py [D3]")
    results = {}
    for case in ["Simple", "Profile"]:
        results[case] = {n: [] for n in variants}
        for i in range(-1, 4):
            for name in list(variants)[::(-1 if i%2 else 1)]:
                row = batch(variants[name], env, CORPUS/(case+".lean"))
                if i >= 0:
                    results[case][name].append(row)
        for name, rows in results[case].items():
            print(case, name, statistics.median(r["batch_ms"] for r in rows),
                  statistics.median(x for r in rows for x in r["rss_mib"]), flush=True)
    save(LAB / ("batch-D3.json" if "D3" in variants else "batch.json"), results)
