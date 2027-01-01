"""Profile the priv runner, replay sampled offsets, and test a physical layout."""
import argparse
import array
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from build_bundle import probe_env, file_sha256, write_manifest, verify_bundle

BASE = Path(".build/bundle-priv")
LAB = Path(".build/layout")
CORPUS = Path("tests/corpus")
CASES = sorted(p for p in CORPUS.glob("*.lean") if not p.name.startswith("21_"))
TRAIN = [p for p in CASES if p.name[:2] in "01 02 04 06 07 09 10 11 14 16 19".split()]
TEST = [p for p in CASES if p not in TRAIN and p not in
        [CORPUS / "Invalid.lean", CORPUS / "Isolation.lean"] and not p.name.startswith("neg_")]
MASK = (1 << 56) - 1
PAGE = os.sysconf("SC_PAGE_SIZE")


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def trace(env, bundle, directory, cases, window):
    directory.mkdir(exist_ok=True, parents=True)
    meta = json.loads((bundle / "bundle.json").read_text())
    key = dict(bundle=meta["bundle_sha256"], incr=meta["incr_sha256"], window=window, page=PAGE)
    config = directory / "config.json"
    if config.exists() and json.loads(config.read_text()) != key:
        raise ValueError(f"stale traces in {directory}")
    save(config, key)
    for case in cases:
        out = directory / (case.stem + ".raw")
        out.unlink(missing_ok=True)
        start = time.monotonic()
        r = subprocess.run([".build/trace-bin", "--bundle-dir", bundle, "--verbose", case],
                           env=dict(env, LAYOUT_TRACE=str(out), LAYOUT_WINDOW=str(window)),
                           capture_output=True)
        if r.returncode or not out.exists() or not out.stat().st_size:
            raise RuntimeError((case, r.returncode, r.stdout[-600:], r.stderr[-600:]))
        print(case.stem, out.stat().st_size // 8, round(time.monotonic()-start, 3), flush=True)


def events(directory, case):
    a = array.array("Q")
    a.frombytes((directory / (case.stem + ".raw")).read_bytes())
    return a


def regions(manifest):
    meta = json.loads((BASE / "bundle.json").read_text())
    sizes, off = [], 0
    for line in manifest.read_text().splitlines():
        _, path = line.split("\t")
        size = os.stat(path).st_size
        sizes.append(size)
        off = (off + size + 63) & -64
    if len(sizes) != meta["included_regions"] or ((off + 16383) & -16384) != meta["bundle_size"]:
        raise ValueError("manifest mismatch")
    (LAB / "sizes").write_text("".join(f"{size}\n" for size in sizes))


def plans(block, refine=False):
    # Once per file per block. A busy tactic can't dominate via repeated faults.
    seen, signatures = {}, {}
    end = json.loads((BASE / "bundle.json").read_text())["bundle_size"]
    for i, case in enumerate(TRAIN):
        points = set(events(LAB / "L0", case))
        if refine:
            # L3 leaves all cold addresses untouched. Ignore its new hot arena.
            points.update(x for x in events(LAB / "refine", case) if (x & MASK) < end)
        for x in points:
            b = (x & MASK) // block
            seen[b] = seen.get(b, 0) | 1 << i
            signatures[b] = signatures.get(b, 0) | 1 << (i + len(TRAIN)*((x >> 56)-1))
    frequency = {k: -bin(v).count("1") for k, v in seen.items()}
    return {"L2": sorted(seen, key=lambda b: (frequency[b], b)),
            "L3": sorted(seen, key=lambda b: (frequency[b], signatures[b], b))}


def static_plan(block):
    # L1 proxy. ModuleData and its arrays, Name and ConstantInfo shells.
    import mmap
    import struct
    selected = set()
    off = 0
    base = int(json.loads((BASE / "bundle.json").read_text())["bundle_base"], 0)
    with (BASE / "bundle.bin").open("rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as data:
        for size in map(int, (LAB / "sizes").read_text().splitlines()):
            addr, root = struct.unpack_from("<QQ", data, off+80)
            root -= base
            if addr != base + off or not 0 <= root < len(data) or data[root+6] != 5:
                raise ValueError(f"unexpected ModuleData at {off}")
            selected.add(root // block)
            for i, ptr in enumerate(struct.unpack_from("<5Q", data, root+8)):
                a = ptr - base
                if not 0 <= a < len(data) or data[a+7] != 246:
                    raise ValueError(f"unexpected array at {a}")
                n, = struct.unpack_from("<Q", data, a+8)
                selected.update(range(a//block, (a+23+8*n)//block+1))
                if i in (1, 2):
                    selected.update((v-base)//block for v in struct.unpack_from(f"<{n}Q", data, a+24)
                                    if base <= v < base+len(data))
            off = (off + size + 63) & -64
    return sorted(selected)


def replay(block):
    layout = plans(block)
    for name, order in layout.items():
        (LAB / (name+".plan")).write_text(f"{block}\n" + "".join(f"{b}\n" for b in order))
    traces = {p.stem: {(x & MASK)//block for x in events(LAB/"L0", p)} for p in TEST}
    counts = {}
    for name, order in [("L0", []), *layout.items(), ("L1", static_plan(block))]:
        # Append selected blocks in rank order. Unselected blocks stay in place.
        rank = {b: i for i, b in enumerate(order)}
        rows = {}
        for case, bins in traces.items():
            dest = [rank.get(b, -b-1) for b in bins]
            rows[case] = [len({i*block//ps for i in dest}) for ps in (4096, 16384)]
        counts[name] = dict(blocks=len(order), median=list(map(statistics.median, zip(*rows.values()))), pages=rows)
        print(name, len(order), counts[name]["median"], flush=True)
    save(LAB / "replay.json", dict(block=block, counts=counts))


def finish(name, stage, elapsed):
    start = time.monotonic()
    meta = json.loads((BASE / "bundle.json").read_text())
    meta["layout"] = name
    meta["source_bundle_sha256"] = meta["bundle_sha256"]
    plan = "L3r" if name in ("D1", "D2") else name
    meta["plan_sha256"] = file_sha256(LAB / (plan+".plan"))
    if name == "D2":
        meta["ir_ids_sha256"] = file_sha256(LAB/"ir.ids")
    meta["bundle_size"] = (stage/"bundle.bin").stat().st_size
    meta["bundle_sha256"] = file_sha256(stage/"bundle.bin")
    meta["incr_sha256"] = file_sha256(stage/"bundled_incr")
    meta["layout_seconds"] = round(time.monotonic()-start+elapsed, 3)
    save(stage/"bundle.json", meta)
    stage.rename(LAB / ("bundle-"+name))


def residual_plan(order):
    """Keep L3r intact. Add only 256-byte neighborhoods still touched outside its hot pool."""
    info = json.loads((LAB/"bundle-L3r/bundle.json").read_text())
    traced = json.loads((LAB/"train-L3r/config.json").read_text())
    base = json.loads((BASE/"bundle.json").read_text())
    if (info["source_bundle_sha256"] != base["bundle_sha256"]
            or info["plan_sha256"] != file_sha256(LAB/"L3r.plan")
            or traced != dict(bundle=info["bundle_sha256"], incr=info["incr_sha256"],
                              window=128, page=PAGE)):
        raise ValueError("residual traces do not match L3r")
    original = [4*b+i for b in order for i in range(4)]
    existing = set(original)
    hits = {}
    for i, case in enumerate(TRAIN):
        for x in set(events(LAB/"train-L3r", case)):
            pos = x & MASK
            if pos < base["bundle_size"] and pos//256 not in existing:
                k = pos//256
                hits[k] = hits.get(k, 0) | 1 << (i + len(TRAIN)*((x >> 56)-1))
    added = sorted(hits, key=lambda b: (-hits[b].bit_count(), hits[b], b))
    print("extra 256-byte blocks", len(added))
    return original+added


def materialize(name):
    if (LAB / ("bundle-"+name)).exists():
        raise FileExistsError(name)
    verify_bundle(BASE)
    config = json.loads((LAB/"L0/config.json").read_text())
    meta = json.loads((BASE/"bundle.json").read_text())
    if (meta["mode"] != "priv" or meta["bundle_sha256"] != config["bundle"]
            or meta["incr_sha256"] != config["incr"]):
        raise ValueError("traces do not match base")
    # Plans and region sizes must describe this exact source image.
    plan = "L3r" if name in ("D1", "D2") else name
    refined = plan in ("L3r","D3")
    if refined:
        validate_refinement()
    block = json.loads((LAB/"replay.json").read_text())["block"]
    expected = plans(block, refine=refined)["L3" if refined else plan]
    if name == "D3":
        parent = list(map(int,(LAB/"L3r.plan").read_text().split()))
        if parent != [block,*expected]:
            raise ValueError("D3 requires the original L3r training plan")
        if block != 1024:
            raise ValueError("D3 needs an L3r plan with 1 KiB blocks")
        block, expected = 256, residual_plan(expected)
        (LAB/"D3.plan").write_text("256\n"+"".join(f"{b}\n" for b in expected))
    if list(map(int, (LAB/(plan+".plan")).read_text().split())) != [block, *expected]:
        raise ValueError(f"{name} plan mismatch")
    flags = ["--strings"] if name in ("D1", "D2", "D3") else []
    if name == "D2":
        from ir_plan import generate
        generate()
        flags.append(LAB/"ir.ids")
    with tempfile.TemporaryDirectory(dir=LAB) as tmp:
        stage = Path(tmp)
        start = time.monotonic()
        subprocess.run([".build/repack", BASE/"bundle.bin", BASE/"bundled_incr",
                        LAB/"sizes", LAB/(plan+".plan"), stage/"bundle.bin", stage/"bundled_incr", *flags],
                       check=True)
        finish(name, stage, time.monotonic()-start)


def pages(directory):
    result = {}
    for case in TEST:
        a = events(directory, case)
        groups = [{(x & MASK)//PAGE for x in a if x >> 56 == p} for p in (1, 2, 3)]
        union = set.union(*groups)
        result[case.stem] = dict(zip(("read", "init", "elab"), map(len, groups)),
                                 union=len(union), runs=sum(p-1 not in union for p in union))
    return result


def compare(env, name):
    candidate = LAB / ("bundle-"+name)
    rows = {}
    historical = json.loads(Path("results/verify.json").read_text())["olean_and_export"]
    with tempfile.TemporaryDirectory(dir=LAB) as tmp:
        for case in CASES:
            out = Path(tmp) / (case.stem + ".olean")
            args = ["-o", out] if case.name in historical else []
            def run(bundle):
                out.unlink(missing_ok=True)
                r = subprocess.run([".build/compact-lean-bin", "--bundle-dir", bundle, *args, case],
                                   capture_output=True, env=env)
                negative = case not in TRAIN+TEST
                if r.returncode != int(negative):
                    raise RuntimeError((bundle, case, r.returncode, r.stdout[-300:], r.stderr[-300:]))
                return r.returncode, r.stdout, r.stderr, file_sha256(out) if args else None
            before, after = run(BASE), run(candidate)
            if before != after:
                raise RuntimeError((case, before, after))
            rows[case.name] = {"rc": before[0]}
            if args:
                rows[case.name].update(sha256=before[3], previous=before[3]==historical[case.name]["sha256"])
    print(name, "matched", len(rows), flush=True)
    save(LAB / (name+"-verify.json"), rows)


def benchmark(env, names, repeats):
    bundles = {"L0": BASE, **{n: LAB/("bundle-"+n) for n in names}}
    cases = [p for p in TEST if p.stem in ("Simple", "Profile", "13_commring", "18_category_theory")]
    raw = {p.stem: {n: [] for n in bundles} for p in cases}
    for case in cases:
        for i in range(-1, repeats):
            order = list(bundles)
            k = i % len(order)
            order = order[k:] + order[:k]
            if (i // len(order)) % 2:
                order.reverse()
            for n in order:
                with tempfile.TemporaryFile() as log:
                    t0 = time.perf_counter_ns()
                    with subprocess.Popen([".build/compact-lean-bin", "--bundle-dir", bundles[n], case],
                                          env=env, stdout=log, stderr=log) as p:
                        _, status, usage = os.wait4(p.pid, 0)
                        elapsed = (time.perf_counter_ns()-t0)/1e6
                        p.returncode = os.waitstatus_to_exitcode(status)
                        if p.returncode:
                            log.seek(0)
                            raise RuntimeError((case, n, p.returncode, log.read()[-500:]))
                if i >= 0:
                    raw[case.stem][n].append(dict(ms=round(elapsed, 2),
                        rss_mib=round(usage.ru_maxrss/(1048576 if sys.platform=="darwin" else 1024), 2),
                        minor=usage.ru_minflt, major=usage.ru_majflt))
        print(case.stem, {n: {k: statistics.median(v[k] for v in rows) for k in rows[0]}
                          for n, rows in raw[case.stem].items()}, flush=True)
    save(LAB / ("bench-"+"-".join(names)+".json"), raw)


def validate_refinement():
    meta_path = LAB/"bundle-L3/bundle.json"
    if not meta_path.exists():
        meta_path = LAB/"L3-meta.json"
    meta = json.loads(meta_path.read_text())
    traced = json.loads((LAB/"refine/config.json").read_text())
    if (meta["bundle_sha256"] != traced["bundle"] or meta["incr_sha256"] != traced["incr"]
        or meta["plan_sha256"] != file_sha256(LAB/"L3.plan")
        or meta["source_bundle_sha256"] != json.loads((BASE/"bundle.json").read_text())["bundle_sha256"]):
        raise ValueError("refinement does not match the first pass")


def refine():
    validate_refinement()
    block = json.loads((LAB/"replay.json").read_text())["block"]
    order = plans(block, refine=True)["L3"]
    (LAB/"L3r.plan").write_text(f"{block}\n" + "".join(f"{b}\n" for b in order))
    print("refined", len(order), flush=True)


def kernel(env, name):
    import re
    case = CORPUS / "Corpus.lean"
    names = ["CompactTest."+s for s in re.findall(r"^theorem\s+(\w+)", case.read_text(), re.M)]
    if len(names) != 30:
        raise ValueError("unexpected Corpus")
    tools = Path(env["LEAN_SYSROOT"])/"bin"
    with tempfile.TemporaryDirectory(dir=LAB) as tmp:
        tmp = Path(tmp).resolve()
        target = tmp/"Corpus.olean"
        dump = tmp/"export.ndjson"
        subprocess.run([".build/compact-lean-bin", "--bundle-dir", LAB/("bundle-"+name),
                        "-o", target, case], check=True, env=env)
        exp = dict(env, LEAN_PATH=str(tmp)+":"+env["LEAN_PATH"])
        with dump.open("wb") as out:
            result = subprocess.run([tools/"leanexport", "Corpus", "--", *names], env=exp,
                                    check=True, stdout=out, stderr=subprocess.PIPE)
        if b"PANIC" in result.stderr or dump.stat().st_size < 1000000:
            raise ValueError(result.stderr[:500])
        lc = subprocess.check_output([tools/"leanchecker", "--from-export", dump], env=exp, text=True)
        l4 = subprocess.check_output([tools/"lean4lean", "--import", dump], env=exp, text=True)
        count = re.search(r"checked\s+(\d+)\s+declarations", l4)
        if "accepts the solution" not in lc or not count or int(count[1]) < 10000:
            raise ValueError((lc[-500:], l4[-500:]))
        result = dict(olean_sha256=file_sha256(target), theorems=len(names), bytes=dump.stat().st_size,
                      leanchecker=True, lean4lean_checked=int(count[1]))
        print(result)
        save(LAB/(name+"-kernel.json"), result)


def base(info):
    from build_bundle import build_bundle
    if (BASE / "bundle.json").exists():
        raise FileExistsError("base already exists, use --deps to recover sizes from its matching header")
    with tempfile.TemporaryDirectory(dir=LAB) as tmp:
        probe = Path(tmp).resolve()/"Header.lean"
        probe.write_text("import Mathlib\n")
        header = probe.with_suffix(".incr")
        subprocess.run([info["lean_root"]/"bin/lean", f"--incr-header-save={header}", probe],
                       env=info["env"], check=True)
        build_bundle("priv", BASE, existing_incr=header, strict_excluded=True, skip_sha256=False)
        write_manifest(Path(str(header)+".deps"), Path(tmp)/"manifest")
        regions(Path(tmp)/"manifest")


def report(names):
    result = dict(page_bytes=PAGE, train=[p.name for p in TRAIN], test=[p.name for p in TEST],
                  replay=json.loads((LAB/"replay.json").read_text()), runs={})
    for n in ["L0", *names]:
        directory = LAB/("first" if n=="L0" else n)
        bundle = BASE if n=="L0" else LAB/("bundle-"+n)
        meta = bundle/"bundle.json"
        if not meta.exists():
            meta = LAB/(n+"-meta.json")
        info = json.loads(meta.read_text())
        config = json.loads((directory/"config.json").read_text())
        if config != dict(bundle=info["bundle_sha256"], incr=info["incr_sha256"], window=0, page=PAGE):
            raise ValueError(f"{n}: trace provenance mismatch")
        rows = pages(directory)
        med = {k: statistics.median(v[k] for v in rows.values()) for k in next(iter(rows.values()))}
        print(n, med)
        entry = dict(metadata=info, median=med, per_file=rows)
        for tag in ("verify", "kernel"):
            path = LAB/(n+"-"+tag+".json")
            if path.exists():
                entry[tag] = json.loads(path.read_text())
        result["runs"][n] = entry
    save(LAB / "report.json", result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["base", "profile", "replay", "build", "check", "refine", "residual",
                                           "bench", "kernel", "report"])
    parser.add_argument("names", nargs="*", help="one or more of L2 L3 L3r D1 D2 D3")
    parser.add_argument("--deps", type=Path)
    parser.add_argument("--repeats", type=int, default=6)
    args = parser.parse_args()
    action, names = args.action, args.names
    if any(n not in ("L2", "L3", "L3r", "D1", "D2", "D3") for n in names) or len(set(names)) != len(names):
        parser.error("invalid or duplicate layout")
    if (action in ("build","check","bench","kernel","report")) != bool(names):
        parser.error("supply layout names only for build, check, bench, kernel and report")
    if args.repeats <= 0 or (args.deps and action != "base"):
        parser.error("invalid arguments")
    LAB.mkdir(exist_ok=True, parents=True)
    info = probe_env()
    env = info["env"]
    if action == "base":
        if args.deps:
            with tempfile.TemporaryDirectory(dir=LAB) as tmp:
                write_manifest(args.deps, Path(tmp)/"manifest")
                regions(Path(tmp)/"manifest")
        else:
            base(info)
    elif action == "profile":
        verify_bundle(BASE)
        trace(env, BASE, LAB/"L0", TRAIN+TEST, 128)
        trace(env, BASE, LAB/"first", TEST, 0)
    elif action == "replay":
        replay(1024)
    elif action == "residual":
        trace(env, LAB/"bundle-L3r", LAB/"train-L3r", TRAIN, 128)
    elif action == "refine":
        trace(env, LAB/"bundle-L3", LAB/"refine", TRAIN, 128)
        refine()
    elif action == "bench":
        benchmark(env, names, args.repeats)
    elif action == "report":
        report(names)
    else:
        for name in names:
            if action == "build":
                materialize(name)
            elif action == "check":
                trace(env, LAB/("bundle-"+name), LAB/name, TEST, 0)
                compare(env, name)
            elif action == "kernel":
                kernel(env, name)


if __name__ == "__main__":
    os.chdir(ROOT)
    main()
