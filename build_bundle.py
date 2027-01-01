#!/usr/bin/env python3
"""Build, verify, or garbage-collect compact-lean4 contiguous bundles (priv or exp mode).

Records compact loader metadata in `bundle.json` (<2 KiB), directory/root
fingerprints in `deps_meta.json`, and every transitive `.olean*`/`.ir*` input
file in `deps.tsv` (all hash-anchored in `bundle.json` for fail-closed checks).

Publishes generations atomically via symlink `rename(2)` and defers deletion
of retired generations behind both a retirement grace window and per-generation
`flock` reader locks so concurrent invocations never race with cleanup.
"""
from __future__ import annotations

import argparse
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / ".build"
TESTED_LEAN_HASH = "611c117bfaf7b7ae1cfcf246ce6fba31e8f509e9"
TESTED_MATHLIB_REV = "fc4f59e577feb1a4956671bc04ac18aaaf8cd842"
DEFAULT_GC_GRACE_SECONDS = 60.0
# Backwards-compatible aliases
EXPECTED_LEAN_HASH = TESTED_LEAN_HASH
EXPECTED_MATHLIB_REV = TESTED_MATHLIB_REV


def file_sha256(path: Path) -> str:
    h = sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(8 * 1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def probe_env(*, deadline: float | None = None, allow_untested_toolchain: bool = False) -> dict:
    def probe(cmd):
        timeout = None if deadline is None else deadline - time.monotonic()
        if timeout is not None and timeout <= 0:
            raise TimeoutError("toolchain probe deadline expired")
        return subprocess.check_output(cmd, text=True, timeout=timeout, stdin=subprocess.DEVNULL).strip()

    allow_env = os.environ.get("COMPACT_ALLOW_UNTESTED_TOOLCHAIN") == "1"
    allow_untested = allow_untested_toolchain or allow_env

    lean_root = Path(os.environ.get("LEAN_ROOT") or Path.home() / ".elan/toolchains/leanprover--lean4---v4.36.0")
    mathlib_root = Path(os.environ.get("MATHLIB_ROOT") or Path.home() / "mathlib4")
    lean_bin = lean_root / "bin/lean"
    if not lean_bin.is_file():
        raise FileNotFoundError(f"missing Lean binary: {lean_bin}")
    lean_hash = probe([str(lean_bin), "--githash"])
    if lean_hash != TESTED_LEAN_HASH:
        if allow_untested:
            print(f"[warn] untested Lean githash {lean_hash} (tested baseline: {TESTED_LEAN_HASH})", file=sys.stderr)
        else:
            raise RuntimeError(
                f"Lean githash mismatch: {lean_hash} != {TESTED_LEAN_HASH} "
                f"(pass --allow-untested-toolchain to try another Lean 4 build)"
            )
    if (mathlib_root / ".git").exists():
        mrev = probe(["git", "-C", str(mathlib_root), "rev-parse", "HEAD"])
    else:
        mrev = "unknown"
    pkgs = sorted(str(p) for p in (mathlib_root / ".lake/packages").glob("*/.lake/build/lib/lean") if p.is_dir())
    lean_path = ":".join([*pkgs, str(mathlib_root / ".lake/build/lib/lean")])
    manifest_path = mathlib_root / "lake-manifest.json"
    lake_manifest_sha256 = file_sha256(manifest_path) if manifest_path.is_file() else None
    env = os.environ.copy()
    env["LEAN_SYSROOT"] = str(lean_root)
    env["LEAN_PATH"] = lean_path
    if allow_untested:
        env["COMPACT_ALLOW_UNTESTED_TOOLCHAIN"] = "1"
    lean_st = lean_bin.stat()
    return {
        "env": env,
        "lean_root": lean_root,
        "lean_bin": lean_bin,
        "lean_bin_size": lean_st.st_size,
        "lean_bin_mtime_ns": lean_st.st_mtime_ns,
        "mathlib_root": mathlib_root,
        "lean_hash": lean_hash,
        "mathlib_rev": mrev,
        "lean_path": lean_path,
        "lean_path_sha256": sha256(lean_path.encode("utf-8")).hexdigest(),
        "lake_manifest_path": str(manifest_path) if manifest_path.is_file() else None,
        "lake_manifest_sha256": lake_manifest_sha256,
    }


def write_manifest(deps_json: Path, manifest_tsv: Path) -> tuple[int, list[str]]:
    deps = json.loads(deps_json.read_text(encoding="utf-8"))
    paths: list[str] = []
    with manifest_tsv.open("w", encoding="utf-8") as out:
        for entry in deps:
            for key in ("olean", "oleanServer", "oleanPrivate", "irSig", "ir"):
                val = entry.get(key)
                if val:
                    out.write(f"{key}\t{val}\n")
                    paths.append(val)
    return len(paths), paths


def snapshot_transitive_deps(
    dep_paths: list[str],
    lean_path: str,
    deps_tsv_out: Path,
    deps_meta_out: Path,
    *,
    hash_contents: bool = True,
) -> dict:
    """Write per-file `deps.tsv` and directory/root index `deps_meta.json`.

    Each line in `deps.tsv` is `path\\tsize\\tmtime_ns\\tsha256` (with `-` in
    column 4 only when `hash_contents=False`). Returns ONLY compact summary
    fields + SHA-256 anchors so `bundle.json` stays tiny (<2 KiB).
    """
    unique_files = sorted(set(dep_paths))
    unique_dirs: set[str] = set()
    root_oleans: list[list] = []
    stat_hasher = sha256()
    content_hasher = sha256()
    max_mtime_ns = 0

    with deps_tsv_out.open("w", encoding="utf-8") as out:
        for p in unique_files:
            st = os.stat(p)
            if st.st_mtime_ns > max_mtime_ns:
                max_mtime_ns = st.st_mtime_ns
            digest = file_sha256(Path(p)) if hash_contents else "-"
            line = f"{p}\t{st.st_size}\t{st.st_mtime_ns}\t{digest}\n"
            out.write(line)
            stat_hasher.update(f"{p}\t{st.st_size}\t{st.st_mtime_ns}\n".encode("utf-8"))
            if hash_contents:
                content_hasher.update(f"{p}\t{digest}\n".encode("utf-8"))
            unique_dirs.add(os.path.dirname(p))

    dir_mtimes: list[list] = []
    for d in sorted(unique_dirs):
        st = os.stat(d)
        dir_mtimes.append([d, st.st_mtime_ns])

    for lp_dir in [d for d in lean_path.split(":") if d]:
        pdir = Path(lp_dir)
        if not pdir.is_dir():
            continue
        for olean in sorted(pdir.glob("*.olean")):
            st = olean.stat()
            root_oleans.append([str(olean), st.st_size, st.st_mtime_ns])

    deps_meta = {
        "dir_mtimes": dir_mtimes,
        "root_oleans": root_oleans,
    }
    deps_meta_out.write_text(json.dumps(deps_meta, separators=(",", ":")) + "\n", encoding="utf-8")

    return {
        "deps_file_count": len(unique_files),
        "deps_dir_count": len(dir_mtimes),
        "deps_max_mtime_ns": max_mtime_ns,
        "deps_stat_sha256": stat_hasher.hexdigest(),
        "deps_content_sha256": content_hasher.hexdigest() if hash_contents else None,
        "deps_tsv_sha256": file_sha256(deps_tsv_out),
        "deps_meta_sha256": file_sha256(deps_meta_out),
    }


def check_caller_env(meta: dict, *, caller_lean_path: str, caller_lean_sysroot: str, caller_lean_hash: str) -> list[str]:
    """Ensure the caller's active Lean environment does not conflict with the bundle."""
    errors: list[str] = []
    if caller_lean_hash and meta.get("lean_githash") and caller_lean_hash != meta["lean_githash"]:
        errors.append(f"caller lean githash mismatch: {caller_lean_hash} != {meta['lean_githash']}")
    if caller_lean_sysroot and meta.get("lean_root"):
        try:
            if Path(caller_lean_sysroot).resolve() != Path(meta["lean_root"]).resolve():
                errors.append("caller LEAN_SYSROOT differs from bundle")
        except OSError:
            errors.append("caller LEAN_SYSROOT differs from bundle")
    if caller_lean_path and meta.get("lean_path_sha256"):
        if sha256(caller_lean_path.encode("utf-8")).hexdigest() != meta["lean_path_sha256"]:
            errors.append("caller LEAN_PATH differs from bundle")
    return errors


def check_transitive_deps_fast(
    bundle_dir: Path,
    meta: dict,
    *,
    lean_path: str,
    mathlib_root: Path,
    lean_bin: Path,
    lean_hash: str,
) -> list[str]:
    """Fail-closed fast (~8 ms) transitive staleness check used by the CLI wrapper.

    Detects changes to the Lean binary, LEAN_PATH, lake-manifest.json, root
    package .oleans, and atomic rebuilds across all unique transitive module
    directories recorded in `deps_meta.json`. For in-place overwrites that
    preserve directory mtimes, use `check_transitive_deps_strict` (`COMPACT_STRICT_DEPS=1`).
    """
    errors: list[str] = []
    if meta.get("lean_githash") != lean_hash:
        errors.append(f"lean_githash mismatch: {meta.get('lean_githash')} != {lean_hash}")
    if meta.get("lean_bin_size") is not None:
        st = lean_bin.stat()
        if st.st_size != int(meta["lean_bin_size"]) or st.st_mtime_ns != int(meta["lean_bin_mtime_ns"]):
            errors.append("lean binary size/mtime changed")
    if meta.get("lean_path_sha256"):
        actual_lp = sha256(lean_path.encode("utf-8")).hexdigest()
        if actual_lp != meta["lean_path_sha256"]:
            errors.append("LEAN_PATH changed")
    manifest_p = mathlib_root / "lake-manifest.json"
    if meta.get("lake_manifest_sha256"):
        if not manifest_p.is_file() or file_sha256(manifest_p) != meta["lake_manifest_sha256"]:
            errors.append("lake-manifest.json changed")

    expected_meta_sha = meta.get("deps_meta_sha256")
    deps_meta_path = bundle_dir / "deps_meta.json"
    if not expected_meta_sha:
        errors.append("bundle.json missing deps_meta_sha256 (fail-closed)")
        return errors
    if not deps_meta_path.is_file():
        errors.append("missing deps_meta.json (fail-closed)")
        return errors
    if file_sha256(deps_meta_path) != expected_meta_sha:
        errors.append("deps_meta.json SHA-256 mismatch (fail-closed)")
        return errors
    try:
        deps_meta = json.loads(deps_meta_path.read_text(encoding="utf-8"))
    except Exception as exc:
        errors.append(f"invalid deps_meta.json: {exc}")
        return errors

    for entry in deps_meta.get("root_oleans", []):
        p, sz, mtime_ns = entry[0], int(entry[1]), int(entry[2])
        try:
            st = os.stat(p)
            if st.st_size != sz or st.st_mtime_ns != mtime_ns:
                errors.append(f"root olean changed: {p}")
                break
        except OSError:
            errors.append(f"root olean missing: {p}")
            break
    for entry in deps_meta.get("dir_mtimes", []):
        d, mtime_ns = entry[0], int(entry[1])
        try:
            if os.stat(d).st_mtime_ns != mtime_ns:
                errors.append(f"transitive dependency directory modified: {d}")
                break
        except OSError:
            errors.append(f"transitive dependency directory missing: {d}")
            break
    return errors


def check_transitive_deps_strict(bundle_dir: Path, meta: dict, *, verify_content: bool = False) -> list[str]:
    """Fail-closed exhaustive check of every single transitive input file in `deps.tsv`.

    When `verify_content=True`, recomputes the SHA-256 digest of every transitive
    input file (catching even same-size, same-mtime byte mutations) and fails
    closed if the bundle was built without per-file content hashes.
    """
    deps_tsv = bundle_dir / "deps.tsv"
    expected_tsv_sha = meta.get("deps_tsv_sha256")
    if not expected_tsv_sha:
        return ["bundle.json missing deps_tsv_sha256 (fail-closed)"]
    if not deps_tsv.is_file():
        return ["missing deps.tsv (fail-closed)"]
    if file_sha256(deps_tsv) != expected_tsv_sha:
        return ["deps.tsv SHA-256 mismatch (fail-closed)"]
    if verify_content and not meta.get("deps_content_sha256"):
        return ["bundle built without per-file content hashes (fail-closed)"]

    errors: list[str] = []
    h_stat = sha256()
    h_content = sha256()
    count = 0
    with deps_tsv.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) not in (3, 4):
                errors.append("malformed deps.tsv line")
                break
            p, sz_s, mtime_s = parts[0], parts[1], parts[2]
            expected_digest = parts[3] if len(parts) == 4 else "-"
            count += 1
            try:
                st = os.stat(p)
            except OSError:
                errors.append(f"transitive dep missing: {p}")
                break
            if st.st_size != int(sz_s):
                errors.append(f"transitive dep size modified: {p}")
                break
            if not verify_content and st.st_mtime_ns != int(mtime_s):
                errors.append(f"transitive dep modified: {p}")
                break
            h_stat.update(f"{p}\t{st.st_size}\t{st.st_mtime_ns}\n".encode("utf-8"))
            if verify_content:
                if len(expected_digest) != 64:
                    errors.append(f"missing content SHA-256 in deps.tsv for {p} (fail-closed)")
                    break
                actual_digest = file_sha256(Path(p))
                if actual_digest != expected_digest:
                    errors.append(f"transitive dep content SHA-256 mismatch: {p}")
                    break
                h_content.update(f"{p}\t{actual_digest}\n".encode("utf-8"))
    if not errors:
        if meta.get("deps_file_count") is None or count != int(meta["deps_file_count"]):
            errors.append(f"deps.tsv count mismatch: {count} != {meta.get('deps_file_count')}")
        if not verify_content:
            if not meta.get("deps_stat_sha256") or h_stat.hexdigest() != meta["deps_stat_sha256"]:
                errors.append("deps_stat_sha256 mismatch")
        else:
            if h_content.hexdigest() != meta["deps_content_sha256"]:
                errors.append("deps_content_sha256 mismatch")
    return errors


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def gc_old_generations(out_dir: Path, *, grace_seconds: float = DEFAULT_GC_GRACE_SECONDS) -> dict:
    """Safely reclaim retired generations older than `grace_seconds` with zero active readers.

    A generation directory is eligible for removal ONLY if:
      1. It is NOT the active symlink target of `out_dir`,
      2. It has a `.retired` marker older than `grace_seconds`, AND
      3. A non-blocking exclusive `flock(LOCK_EX | LOCK_NB)` on its `.lock` file succeeds
         (proving no concurrent `compact-lean-bin` process holds `LOCK_SH`).
    """
    parent = out_dir.parent
    if not parent.is_dir():
        return {"removed": [], "skipped_active": [], "skipped_grace": [], "skipped_locked": []}

    active_real: Path | None = None
    if out_dir.is_symlink():
        try:
            active_real = (parent / os.readlink(out_dir)).resolve()
        except OSError:
            active_real = None
    elif out_dir.exists():
        active_real = out_dir.resolve()

    now = time.time()
    prefixes = (f".{out_dir.name}.gen-", f".{out_dir.name}.legacy-")
    report: dict[str, list[str]] = {
        "removed": [],
        "skipped_active": [],
        "skipped_grace": [],
        "skipped_locked": [],
    }
    for cand in sorted(parent.iterdir()):
        if not cand.is_dir() or not cand.name.startswith(prefixes):
            continue
        if active_real is not None and cand.resolve() == active_real:
            report["skipped_active"].append(cand.name)
            continue
        retired_marker = cand / ".retired"
        if not retired_marker.exists():
            # Stamp retirement timestamp now so it waits out the full grace period.
            try:
                retired_marker.write_text(f"{now:.6f}\n", encoding="utf-8")
            except OSError:
                pass
            if grace_seconds > 0:
                report["skipped_grace"].append(cand.name)
                continue
        else:
            age = now - retired_marker.stat().st_mtime
            if age < grace_seconds:
                report["skipped_grace"].append(cand.name)
                continue

        lock_file = cand / ".lock"
        if lock_file.is_file():
            fd = os.open(str(lock_file), os.O_RDONLY)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    report["skipped_locked"].append(cand.name)
                    continue
                shutil.rmtree(cand, ignore_errors=True)
                report["removed"].append(cand.name)
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(fd)
        else:
            shutil.rmtree(cand, ignore_errors=True)
            report["removed"].append(cand.name)
    return report


def publish_generation_atomically(
    stage_dir: Path,
    out_dir: Path,
    *,
    gc_grace_seconds: float = DEFAULT_GC_GRACE_SECONDS,
) -> Path:
    """Publish a staged bundle generation directory via a single atomic symlink rename(2).

    Retired generations are NOT deleted synchronously during swap: the previous
    target is stamped with `.retired` so any concurrent reader that resolved
    `pwd -P` right before the swap retains a full `gc_grace_seconds` window to
    acquire `.lock` (`LOCK_SH`) and open the bundle safely. Older retired
    generations past the grace window and with no active readers are reclaimed.
    """
    parent = out_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    lock_file = stage_dir / ".lock"
    if not lock_file.exists():
        lock_file.write_bytes(b"")
    for child in stage_dir.iterdir():
        if child.is_file():
            with child.open("rb") as fh:
                os.fsync(fh.fileno())
    _fsync_dir(stage_dir)

    old_target: Path | None = None
    if out_dir.is_symlink():
        try:
            old_target = (parent / os.readlink(out_dir)).resolve()
        except OSError:
            old_target = None
    elif out_dir.exists():
        legacy_backup = parent / f".{out_dir.name}.legacy-{os.getpid()}-{time.time_ns()}"
        out_dir.replace(legacy_backup)
        old_target = legacy_backup

    tmp_link = parent / f".{out_dir.name}.link-{os.getpid()}-{time.time_ns()}"
    os.symlink(stage_dir.name, tmp_link)
    os.replace(tmp_link, out_dir)
    _fsync_dir(parent)

    if old_target is not None and old_target != stage_dir.resolve() and old_target.is_dir():
        try:
            (old_target / ".retired").write_text(f"{time.time():.6f}\n", encoding="utf-8")
        except OSError:
            pass

    gc_old_generations(out_dir, grace_seconds=gc_grace_seconds)
    return stage_dir


def run_abi_smoke_test(mode: str, bundle_dir: Path, env: dict[str, str]) -> None:
    """Verify binary compatibility on a minimal positive and negative test file."""
    runner = BUILD / "compact-lean-bin"
    if not runner.is_file():
        print("[warn] compact-lean-bin not built yet; skipping ABI smoke test", file=sys.stderr)
        return
    pos_file = ROOT / "tests/corpus" / ("21_module_public_import.lean" if mode == "exp" else "Simple.lean")
    neg_file = ROOT / "tests/corpus/Invalid.lean"
    r_pos = subprocess.run(
        [str(runner), "--bundle-dir", str(bundle_dir), str(pos_file)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    if r_pos.returncode != 0:
        raise RuntimeError(f"ABI smoke test failed on {pos_file.name} (rc={r_pos.returncode}): {r_pos.stderr.strip()}")
    if mode == "priv" and neg_file.is_file():
        r_neg = subprocess.run(
            [str(runner), "--bundle-dir", str(bundle_dir), str(neg_file)],
            env=env, capture_output=True, text=True, timeout=60,
        )
        if r_neg.returncode == 0 or r_neg.returncode in (74, 75, 125):
            raise RuntimeError(f"ABI smoke test unexpected rc={r_neg.returncode} on {neg_file.name}")
    print(f"[{mode}] ABI smoke test passed ({pos_file.name})")


def build_bundle(
    mode: str,
    out_dir: Path,
    *,
    existing_incr: Path | None,
    strict_excluded: bool,
    skip_sha256: bool,
    allow_untested_toolchain: bool,
    gc_grace_seconds: float = DEFAULT_GC_GRACE_SECONDS,
) -> None:
    if mode not in ("priv", "exp"):
        raise ValueError(f"mode must be 'priv' or 'exp', got {mode!r}")
    bundler = BUILD / "compact-bundler"
    if not bundler.is_file():
        raise FileNotFoundError(f"missing {bundler}; run `make` first")
    info = probe_env(allow_untested_toolchain=allow_untested_toolchain)
    out_dir = out_dir.resolve() if not out_dir.is_symlink() else out_dir.parent.resolve() / out_dir.name
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    gen_dir = out_dir.parent / f".{out_dir.name}.gen-{time.time_ns()}-{os.getpid()}"
    gen_dir.mkdir(parents=True, exist_ok=False)

    t0 = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix=f"compact-lean4-{mode}-") as tmp:
            tmp_dir = Path(tmp)
            if existing_incr is not None:
                incr_path = existing_incr.resolve()
                deps_path = Path(str(incr_path) + ".deps")
                if not incr_path.is_file() or not deps_path.is_file():
                    raise FileNotFoundError(f"missing existing snapshot or .deps: {incr_path}")
            else:
                probe = tmp_dir / "ProbeHeader.lean"
                probe.write_text("module\npublic import Mathlib\n" if mode == "exp" else "import Mathlib\n", encoding="utf-8")
                incr_path = tmp_dir / "header.incr"
                deps_path = tmp_dir / "header.incr.deps"
                subprocess.run(
                    [str(info["lean_root"] / "bin/lean"), f"--incr-header-save={incr_path}", str(probe)],
                    env=info["env"],
                    check=True,
                )

            manifest = tmp_dir / "manifest.tsv"
            n_regs, dep_paths = write_manifest(deps_path, manifest)
            print(f"[{mode}] manifest: {n_regs} regions")

            stage_bundle = gen_dir / "bundle.bin"
            stage_incr = gen_dir / "bundled_incr"
            stage_meta = gen_dir / "bundle.json"
            stage_deps = gen_dir / "deps.tsv"
            stage_deps_meta = gen_dir / "deps_meta.json"
            cmd = [str(bundler)]
            if strict_excluded:
                cmd.append("--strict-excluded")
            cmd.extend([str(manifest), str(incr_path), str(stage_bundle), str(stage_incr), str(stage_meta), mode])
            subprocess.run(cmd, check=True)

            meta = json.loads(stage_meta.read_text(encoding="utf-8"))
            meta["lean_root"] = str(info["lean_root"].resolve())
            meta["lean_githash"] = info["lean_hash"]
            meta["lean_bin_size"] = info["lean_bin_size"]
            meta["lean_bin_mtime_ns"] = info["lean_bin_mtime_ns"]
            meta["mathlib_rev"] = info["mathlib_rev"]
            meta["lean_path_sha256"] = info["lean_path_sha256"]
            meta["lake_manifest_sha256"] = info["lake_manifest_sha256"]
            meta["untested_toolchain"] = info["lean_hash"] != TESTED_LEAN_HASH
            meta["build_seconds"] = round(time.monotonic() - t0, 2)

            dep_snap = snapshot_transitive_deps(
                dep_paths, info["lean_path"], stage_deps, stage_deps_meta,
                hash_contents=(not skip_sha256),
            )
            meta.update(dep_snap)

            if not skip_sha256:
                print(f"[{mode}] hashing bundle.bin and bundled_incr...")
                meta["bundle_sha256"] = file_sha256(stage_bundle)
                meta["incr_sha256"] = file_sha256(stage_incr)
            stage_meta.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

        if allow_untested_toolchain or info["lean_hash"] != TESTED_LEAN_HASH:
            run_abi_smoke_test(mode, gen_dir, info["env"])

        publish_generation_atomically(gen_dir, out_dir, gc_grace_seconds=gc_grace_seconds)
        print(
            f"[{mode}] atomically published {out_dir} -> {gen_dir.name} "
            f"({meta['bundle_size'] / 1048576:.1f} MiB bundle, "
            f"{meta['incr_size'] / 1048576:.1f} MiB incr, {meta['deps_file_count']} transitive deps "
            f"across {meta['deps_dir_count']} dirs, bundle.json={stage_meta.stat().st_size} B)"
        )
    except Exception:
        shutil.rmtree(gen_dir, ignore_errors=True)
        raise


def verify_bundle(
    bundle_dir: Path,
    *,
    allow_untested_toolchain: bool = False,
    skip_deps: bool = False,
    verify_content_hashes: bool = False,
) -> None:
    bundle_dir = bundle_dir.resolve()
    meta_path = bundle_dir / "bundle.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    info = probe_env(allow_untested_toolchain=allow_untested_toolchain)
    if meta.get("lean_githash") != info["lean_hash"]:
        raise RuntimeError(f"Lean githash mismatch: {meta.get('lean_githash')} != {info['lean_hash']}")
    if meta.get("mathlib_rev") != info["mathlib_rev"]:
        raise RuntimeError(f"Mathlib rev mismatch: {meta.get('mathlib_rev')} != {info['mathlib_rev']}")
    for fname, skey, hkey in (
        ("bundle.bin", "bundle_size", "bundle_sha256"),
        ("bundled_incr", "incr_size", "incr_sha256"),
    ):
        p = bundle_dir / fname
        if p.stat().st_size != int(meta[skey]):
            raise RuntimeError(f"size mismatch for {p}: {p.stat().st_size} != {meta[skey]}")
        expected = meta.get(hkey)
        if expected:
            actual = file_sha256(p)
            if actual != expected:
                raise RuntimeError(f"SHA-256 mismatch for {p}: {actual} != {expected}")
    if not skip_deps:
        fast_errs = check_transitive_deps_fast(
            bundle_dir,
            meta,
            lean_path=info["lean_path"],
            mathlib_root=info["mathlib_root"],
            lean_bin=info["lean_bin"],
            lean_hash=info["lean_hash"],
        )
        if fast_errs:
            raise RuntimeError(f"transitive dependency check failed: {'; '.join(fast_errs)}")
        strict_errs = check_transitive_deps_strict(bundle_dir, meta, verify_content=verify_content_hashes)
        if strict_errs:
            raise RuntimeError(f"strict transitive dependency check failed: {'; '.join(strict_errs)}")
    mode_tag = "sha256" if verify_content_hashes else "stat"
    print(
        f"OK: {bundle_dir} verified ({meta['mode']}, {meta['included_regions']} regions, "
        f"deps={meta.get('deps_file_count', 'missing')} [{mode_tag}], unmatched={meta['unmatched_ptrs']})"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pb = sub.add_parser("build")
    pb.add_argument("mode", choices=("priv", "exp"))
    pb.add_argument("--out", type=Path, required=True)
    pb.add_argument("--from-incr", type=Path, default=None, help="reuse an existing lean --incr-header-save snapshot")
    pb.add_argument("--strict-excluded", action="store_true")
    pb.add_argument("--skip-sha256", action="store_true")
    pb.add_argument("--allow-untested-toolchain", action="store_true",
                    help="allow building with a Lean githash other than the tested baseline (runs ABI smoke test)")
    pb.add_argument("--gc-grace-seconds", type=float, default=DEFAULT_GC_GRACE_SECONDS,
                    help="grace window before reclaiming retired bundle generations (default 60s)")

    pv = sub.add_parser("verify")
    pv.add_argument("bundle_dir", type=Path)
    pv.add_argument("--allow-untested-toolchain", action="store_true")
    pv.add_argument("--skip-deps", action="store_true", help="skip checking transitive input files on disk")
    pv.add_argument("--verify-content-hashes", action="store_true",
                    help="recompute SHA-256 of every transitive input file in deps.tsv")

    pg = sub.add_parser("gc")
    pg.add_argument("bundle_dir", type=Path)
    pg.add_argument("--grace-seconds", type=float, default=DEFAULT_GC_GRACE_SECONDS)

    args = ap.parse_args()
    if args.cmd == "build":
        build_bundle(
            args.mode,
            args.out,
            existing_incr=args.from_incr,
            strict_excluded=args.strict_excluded,
            skip_sha256=args.skip_sha256,
            allow_untested_toolchain=args.allow_untested_toolchain,
            gc_grace_seconds=args.gc_grace_seconds,
        )
    elif args.cmd == "verify":
        verify_bundle(
            args.bundle_dir,
            allow_untested_toolchain=args.allow_untested_toolchain,
            skip_deps=args.skip_deps,
            verify_content_hashes=args.verify_content_hashes,
        )
    else:
        out_p = args.bundle_dir.parent.resolve() / args.bundle_dir.name
        rep = gc_old_generations(out_p, grace_seconds=args.grace_seconds)
        print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
