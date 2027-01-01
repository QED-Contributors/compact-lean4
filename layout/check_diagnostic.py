"""Recheck the unexpected FinCoercions diagnostic against the actual pinned CLI."""
from pathlib import Path
import subprocess
import tempfile

from lab import BASE, LAB, probe_env, save


def project_option():
    info = probe_env()
    root = info["mathlib_root"]
    if "⟨`pp.mvars.anonymous, false⟩" not in (root/"lakefile.lean").read_text():
        raise ValueError("review MathlibTest pretty-printing defaults")
    source = (root/"MathlibTest/FinCoercions.lean").read_text()
    with tempfile.TemporaryDirectory(dir=LAB) as tmp:
        path = Path(tmp)/"FinCoercions.lean"
        body = source.split("import Mathlib\n",1)[1]
        path.write_text("import Mathlib\nset_option pp.mvars.anonymous false\n" + body)
        result = {}
        for name, bundle in [("L0", BASE), ("L3r",LAB/"bundle-L3r"), ("D3",LAB/"bundle-D3")]:
            proc = subprocess.run([".build/compact-lean-bin","--bundle-dir",bundle,path],
                                  env=info["env"],capture_output=True,check=True)
            result[name] = proc.returncode
        save(LAB/"project-option.json",result)
        print(result)


def check():
    info = probe_env()
    src = info["mathlib_root"]/"MathlibTest/FinCoercions.lean"
    source = src.read_text()
    with tempfile.TemporaryDirectory(dir=LAB) as tmp:
        path = Path(tmp)/src.name
        path.write_text(source[source.index("import Mathlib\n"):])
        result = {}
        for name, cmd in [("stock", [info["lean_root"]/"bin/lean"]),
                          ("D3", [".build/compact-lean-bin", "--bundle-dir", LAB/"bundle-D3"])]:
            proc = subprocess.run([*cmd, path], capture_output=True, env=info["env"], timeout=360)
            if proc.returncode not in (0,1):
                raise ValueError(proc.stderr[-500:])
            result[name] = dict(rc=proc.returncode,
                                stdout=proc.stdout.decode().replace(str(path),src.name),
                                stderr=proc.stderr.decode().replace(str(path),src.name))
        result["matches_stock"] = result["stock"] == result["D3"]
        save(LAB/"diagnostic.json", result)
        print(result, flush=True)


if __name__ == "__main__":
    check()
    project_option()
