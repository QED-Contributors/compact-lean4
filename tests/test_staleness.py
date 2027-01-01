#!/usr/bin/env python3
"""Unit tests for transitive dependency staleness, fail-closed checks,
caller-environment isolation, large-metadata handling, and flock-safe atomic GC.
"""
from __future__ import annotations

import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import build_bundle as bb


class TransitiveStalenessTests(unittest.TestCase):
    def _make_tree(self, td: Path, *, extra_dirs: int = 0):
        mathlib = td / "mathlib4"
        pkg_a = mathlib / ".lake/packages/batteries/.lake/build/lib/lean"
        pkg_a_sub = pkg_a / "Batteries/Data"
        pkg_m = mathlib / ".lake/build/lib/lean"
        pkg_m_sub = pkg_m / "Mathlib/Algebra"
        pkg_a_sub.mkdir(parents=True)
        pkg_m_sub.mkdir(parents=True)

        manifest = mathlib / "lake-manifest.json"
        manifest.write_text('{"version": 1, "packages": []}\n', encoding="utf-8")

        lean_bin = td / "lean"
        lean_bin.write_bytes(b"fake-lean-binary")

        f_root_a = pkg_a / "Batteries.olean"
        f_leaf_a = pkg_a_sub / "List.olean"
        f_root_m = pkg_m / "Mathlib.olean"
        f_leaf_m = pkg_m_sub / "Ring.olean"
        dep_files = [f_root_a, f_leaf_a, f_root_m, f_leaf_m]
        for f in dep_files:
            f.write_bytes(b"olean-content-" + f.name.encode())

        for i in range(extra_dirs):
            sub = pkg_m / f"Mathlib/Mod{i:04d}"
            sub.mkdir(parents=True, exist_ok=True)
            ef = sub / "Item.olean"
            ef.write_bytes(b"x")
            dep_files.append(ef)

        lean_path = f"{pkg_a}:{pkg_m}"
        bundle_dir = td / "bundle"
        bundle_dir.mkdir()
        deps_tsv = bundle_dir / "deps.tsv"
        deps_meta = bundle_dir / "deps_meta.json"
        snap = bb.snapshot_transitive_deps(
            [str(f) for f in dep_files],
            lean_path,
            deps_tsv,
            deps_meta,
        )
        st_lean = lean_bin.stat()
        meta = {
            "bundle_base": 0x200000000000,
            "bundle_size": 1024,
            "incr_base": 0x210000000000,
            "incr_size": 1024,
            "lean_githash": "abc123",
            "lean_bin_size": st_lean.st_size,
            "lean_bin_mtime_ns": st_lean.st_mtime_ns,
            "lean_path_sha256": sha256(lean_path.encode()).hexdigest(),
            "lake_manifest_sha256": bb.file_sha256(manifest),
            **snap,
        }
        (bundle_dir / "bundle.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return {
            "mathlib": mathlib,
            "manifest": manifest,
            "lean_bin": lean_bin,
            "lean_path": lean_path,
            "bundle_dir": bundle_dir,
            "meta": meta,
            "f_leaf_a": f_leaf_a,
            "pkg_a_sub": pkg_a_sub,
        }

    def test_bundle_json_stays_tiny_with_1500_transitive_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._make_tree(Path(tmp), extra_dirs=1500)
            bjson_size = (env["bundle_dir"] / "bundle.json").stat().st_size
            dmeta_size = (env["bundle_dir"] / "deps_meta.json").stat().st_size
            self.assertLess(bjson_size, 2048, f"bundle.json unexpectedly large: {bjson_size} B")
            self.assertGreater(dmeta_size, 50_000, f"expected large deps_meta.json, got {dmeta_size} B")
            self.assertEqual(
                bb.check_transitive_deps_fast(
                    env["bundle_dir"],
                    env["meta"],
                    lean_path=env["lean_path"],
                    mathlib_root=env["mathlib"],
                    lean_bin=env["lean_bin"],
                    lean_hash="abc123",
                ),
                [],
            )

    def test_clean_tree_passes_fast_and_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._make_tree(Path(tmp))
            self.assertEqual(
                bb.check_transitive_deps_fast(
                    env["bundle_dir"],
                    env["meta"],
                    lean_path=env["lean_path"],
                    mathlib_root=env["mathlib"],
                    lean_bin=env["lean_bin"],
                    lean_hash="abc123",
                ),
                [],
            )
            self.assertEqual(bb.check_transitive_deps_strict(env["bundle_dir"], env["meta"]), [])

    def test_missing_deps_files_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._make_tree(Path(tmp))
            (env["bundle_dir"] / "deps.tsv").unlink()
            strict_errs = bb.check_transitive_deps_strict(env["bundle_dir"], env["meta"])
            self.assertTrue(any("missing deps.tsv" in e for e in strict_errs), strict_errs)

            (env["bundle_dir"] / "deps_meta.json").unlink()
            fast_errs = bb.check_transitive_deps_fast(
                env["bundle_dir"],
                env["meta"],
                lean_path=env["lean_path"],
                mathlib_root=env["mathlib"],
                lean_bin=env["lean_bin"],
                lean_hash="abc123",
            )
            self.assertTrue(any("missing deps_meta.json" in e for e in fast_errs), fast_errs)

    def test_atomic_replace_of_transitive_leaf_caught_by_fast_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._make_tree(Path(tmp))
            tmp_file = env["pkg_a_sub"] / "List.olean.tmp"
            tmp_file.write_bytes(b"rebuilt-leaf")
            tmp_file.replace(env["f_leaf_a"])
            st = env["pkg_a_sub"].stat()
            os.utime(env["pkg_a_sub"], ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            errs = bb.check_transitive_deps_fast(
                env["bundle_dir"],
                env["meta"],
                lean_path=env["lean_path"],
                mathlib_root=env["mathlib"],
                lean_bin=env["lean_bin"],
                lean_hash="abc123",
            )
            self.assertTrue(any("transitive dependency directory modified" in e for e in errs), errs)

    def test_in_place_edit_of_transitive_leaf_caught_by_strict_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._make_tree(Path(tmp))
            env["f_leaf_a"].write_bytes(b"in-place-edited-with-different-length")
            errs = bb.check_transitive_deps_strict(env["bundle_dir"], env["meta"])
            self.assertTrue(any("transitive dep" in e for e in errs), errs)

    def test_same_size_same_mtime_byte_flip_caught_by_content_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._make_tree(Path(tmp))
            leaf = env["f_leaf_a"]
            orig_bytes = leaf.read_bytes()
            orig_st = leaf.stat()
            dir_st = env["pkg_a_sub"].stat()

            # Mutate 1 byte while keeping exact file size and restoring exact file & dir mtimes
            flipped = bytes([orig_bytes[0] ^ 0xFF]) + orig_bytes[1:]
            leaf.write_bytes(flipped)
            os.utime(leaf, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            os.utime(env["pkg_a_sub"], ns=(dir_st.st_atime_ns, dir_st.st_mtime_ns))

            # Fast & stat-only checks cannot observe a forged same-size/same-mtime byte flip
            self.assertEqual(bb.check_transitive_deps_strict(env["bundle_dir"], env["meta"], verify_content=False), [])
            # Full content-hash verification catches the 1-byte mutation fail-closed
            errs = bb.check_transitive_deps_strict(env["bundle_dir"], env["meta"], verify_content=True)
            self.assertTrue(any("content SHA-256 mismatch" in e for e in errs), errs)

            # Requesting verify_content=True on a bundle built without content hashes fails closed
            meta_no_hash = dict(env["meta"], deps_content_sha256=None)
            errs_no = bb.check_transitive_deps_strict(env["bundle_dir"], meta_no_hash, verify_content=True)
            self.assertTrue(any("without per-file content hashes" in e for e in errs_no), errs_no)

    def test_lake_manifest_change_caught_by_fast_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._make_tree(Path(tmp))
            env["manifest"].write_text('{"version": 1, "packages": ["new"]}\n', encoding="utf-8")
            errs = bb.check_transitive_deps_fast(
                env["bundle_dir"],
                env["meta"],
                lean_path=env["lean_path"],
                mathlib_root=env["mathlib"],
                lean_bin=env["lean_bin"],
                lean_hash="abc123",
            )
            self.assertTrue(any("lake-manifest.json changed" in e for e in errs), errs)

    def test_lean_path_change_caught_by_fast_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._make_tree(Path(tmp))
            errs = bb.check_transitive_deps_fast(
                env["bundle_dir"],
                env["meta"],
                lean_path=env["lean_path"] + ":/extra/pkg",
                mathlib_root=env["mathlib"],
                lean_bin=env["lean_bin"],
                lean_hash="abc123",
            )
            self.assertTrue(any("LEAN_PATH changed" in e for e in errs), errs)

    def test_caller_env_mismatch_triggers_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._make_tree(Path(tmp))
            env["meta"]["lean_root"] = str((Path(tmp) / "lean-root-a").resolve())
            self.assertEqual(
                bb.check_caller_env(env["meta"], caller_lean_path="", caller_lean_sysroot="", caller_lean_hash=""),
                [],
            )
            self.assertEqual(
                bb.check_caller_env(
                    env["meta"],
                    caller_lean_path=env["lean_path"],
                    caller_lean_sysroot=env["meta"]["lean_root"],
                    caller_lean_hash="abc123",
                ),
                [],
            )
            errs_lp = bb.check_caller_env(
                env["meta"],
                caller_lean_path=env["lean_path"] + ":/my/project/build",
                caller_lean_sysroot="",
                caller_lean_hash="abc123",
            )
            self.assertTrue(any("caller LEAN_PATH" in e for e in errs_lp), errs_lp)
            errs_sr = bb.check_caller_env(
                env["meta"],
                caller_lean_path="",
                caller_lean_sysroot=str(Path(tmp) / "lean-root-b"),
                caller_lean_hash="abc123",
            )
            self.assertTrue(any("caller LEAN_SYSROOT" in e for e in errs_sr), errs_sr)
            errs_gh = bb.check_caller_env(
                env["meta"],
                caller_lean_path="",
                caller_lean_sysroot="",
                caller_lean_hash="deadbeef",
            )
            self.assertTrue(any("caller lean githash" in e for e in errs_gh), errs_gh)

    def test_atomic_publish_defers_deletion_and_respects_reader_flock(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out_dir = base / "bundle-priv"

            gen1 = base / ".bundle-priv.gen-1"
            gen1.mkdir()
            (gen1 / "bundle.bin").write_bytes(b"GEN1-BUNDLE")
            (gen1 / "bundled_incr").write_bytes(b"GEN1-INCR")
            (gen1 / "deps.tsv").write_text("a\t1\t1\n", encoding="utf-8")
            (gen1 / "deps_meta.json").write_text("{}\n", encoding="utf-8")
            (gen1 / "bundle.json").write_text('{"gen": 1}\n', encoding="utf-8")

            bb.publish_generation_atomically(gen1, out_dir, gc_grace_seconds=60.0)
            self.assertTrue(out_dir.is_symlink())
            self.assertTrue((gen1 / ".lock").is_file())

            # Simulate concurrent reader holding LOCK_SH on gen1 before gen2 publishes
            reader_fd = os.open(str(gen1 / ".lock"), os.O_RDONLY)
            try:
                fcntl.flock(reader_fd, fcntl.LOCK_SH)

                gen2 = base / ".bundle-priv.gen-2"
                gen2.mkdir()
                (gen2 / "bundle.bin").write_bytes(b"GEN2-BUNDLE")
                (gen2 / "bundled_incr").write_bytes(b"GEN2-INCR")
                (gen2 / "deps.tsv").write_text("a\t2\t2\n", encoding="utf-8")
                (gen2 / "deps_meta.json").write_text("{}\n", encoding="utf-8")
                (gen2 / "bundle.json").write_text('{"gen": 2}\n', encoding="utf-8")

                # Swap atomically: gen1 MUST NOT be deleted immediately (retired + grace + reader lock)
                bb.publish_generation_atomically(gen2, out_dir, gc_grace_seconds=60.0)
                self.assertEqual((out_dir / "bundle.bin").read_bytes(), b"GEN2-BUNDLE")
                self.assertTrue(gen1.exists(), "gen1 deleted prematurely during swap!")
                self.assertTrue((gen1 / ".retired").is_file())

                # Even with grace=0, GC MUST skip gen1 while reader holds LOCK_SH
                rep_locked = bb.gc_old_generations(out_dir, grace_seconds=0.0)
                self.assertIn(gen1.name, rep_locked["skipped_locked"])
                self.assertTrue(gen1.exists())
            finally:
                fcntl.flock(reader_fd, fcntl.LOCK_UN)
                os.close(reader_fd)

            # While within grace window, GC still preserves gen1
            rep_grace = bb.gc_old_generations(out_dir, grace_seconds=60.0)
            self.assertIn(gen1.name, rep_grace["skipped_grace"])
            self.assertTrue(gen1.exists())

            # Once unlocked and past grace window, GC cleanly removes gen1
            past = time.time() - 120.0
            os.utime(gen1 / ".retired", (past, past))
            rep_done = bb.gc_old_generations(out_dir, grace_seconds=60.0)
            self.assertIn(gen1.name, rep_done["removed"])
            self.assertFalse(gen1.exists())
            self.assertTrue(gen2.exists())

    def test_runner_helper_parses_100kb_bundle_json(self):
        runner = ROOT / ".build/compact-lean-bin"
        if not runner.is_file():
            self.skipTest("compact-lean-bin not built")
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "bigmeta"
            bdir.mkdir()
            (bdir / ".lock").write_bytes(b"")
            # Build a ~100 KiB bundle.json with valid bases/sizes; expect runner to parse metadata
            # cleanly and fail ONLY on invalid bundled_incr header (not "missing or oversized bundle.json").
            big_meta = {
                "padding": ["x" * 64 for _ in range(1500)],
                "bundle_base": 0x200000000000,
                "bundle_size": 1024,
                "incr_base": 0x210000000000,
                "incr_size": 1024,
            }
            (bdir / "bundle.json").write_text(json.dumps(big_meta), encoding="utf-8")
            self.assertGreater((bdir / "bundle.json").stat().st_size, 100_000)
            (bdir / "bundle.bin").write_bytes(b"\x00" * 1024)
            (bdir / "bundled_incr").write_bytes(b"\x00" * 1024)
            p = subprocess.run(
                [str(runner), "--bundle-dir", str(bdir), str(ROOT / "tests/corpus/Simple.lean")],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(p.returncode, 74)
            self.assertIn("invalid bundled_incr header", p.stderr)
            self.assertNotIn("missing or oversized", p.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
