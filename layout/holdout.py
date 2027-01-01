"""Fresh workloads from pinned MathlibTest, adapted to the priv header in a temporary directory."""
import re
import statistics
import subprocess
import tempfile
from pathlib import Path

from lab import BASE, LAB, MASK, PAGE, events, file_sha256, probe_env, save, trace

SOURCES = [
    "Algebra/Module/LocalizedModule",
    "CategoryTheory/ConcreteCategory/Alg",
    "CategoryTheory/ConcreteCategory/ProfiniteGrp",
    "Deriv", "FinCoercions", "Instances/CommRingIntegralClosure",
    "Instances/ComputableShortcuts", "Instances/DecidableEqProp",
    "Instances/LawfulOfScientific", "Instances/RingFiniteness",
]


def run():
    info = probe_env()
    env = info["env"]
    variants = {"L3r": LAB/"bundle-L3r", "D3": LAB/"bundle-D3"}
    cases, results = [], {}
    with tempfile.TemporaryDirectory(dir=LAB) as tmp:
        for relative in SOURCES:
            path = info["mathlib_root"]/"MathlibTest"/(relative+".lean")
            source, changed = re.subn(r"^module(?:[ \t]+--[^\n]*)?\n", "",
                                      path.read_text(), count=1, flags=re.MULTILINE)
            # The runner compares header positions. Place the import at byte zero.
            start = source.index("import Mathlib\n")
            case = Path(tmp)/path.name
            case.write_text(source[start:])
            results[case.stem] = dict(origin=relative, sha256=file_sha256(path), removed_module=bool(changed),
                                      skipped_prefix_chars=start)
            cases.append(case)
        for case in cases:
            reference = None
            for name, bundle in {"L0": BASE, **variants}.items():
                r = subprocess.run([".build/compact-lean-bin","--bundle-dir",bundle,case],
                                   capture_output=True,env=env,timeout=120)
                actual = (r.returncode, r.stdout, r.stderr)
                if reference is None:
                    reference = actual
                if reference != actual or r.returncode not in (0,1):
                    raise RuntimeError((name,case,actual))
            results[case.stem].update(match=True, rc=reference[0])
            if reference[0]:
                msg = (reference[1]+reference[2]).decode().replace(str(case),case.name)
                results[case.stem]["diagnostic"] = msg
                print(case.stem, "same error on all three runners", flush=True)
        cases = [p for p in cases if results[p.stem]["rc"] == 0]
        for name, bundle in variants.items():
            dest = LAB/("holdout-"+name)
            trace(env,bundle,dest,cases,0)
            for case in cases:
                touched = {(v & MASK)//PAGE for v in events(dest,case)}
                results[case.stem][name] = len(touched)
            print(name, statistics.median(v[name] for v in results.values() if name in v), flush=True)
    save(LAB/"holdout.json", dict(page_bytes=PAGE,files=results))


if __name__ == "__main__":
    run()
