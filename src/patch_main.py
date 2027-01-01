#!/usr/bin/env python3
"""Patch Lean-generated CompactLean.c to invoke compact_premap_early() before
lean_setup_args and run run_main() directly on the main thread."""
from pathlib import Path
import sys


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: patch_main.py <CompactLean.c>")
    p = Path(sys.argv[1])
    s = p.read_text(encoding="utf-8")
    assert s.count("lean_run_main(&run_main, argc, argv)") == 1, "unexpected Lean main wrapper"
    assert s.count("  argv = lean_setup_args") == 1, "unexpected lean_setup_args site"
    s = s.replace(
        "  argv = lean_setup_args",
        "  extern int compact_premap_early(int, char **);\n"
        "  int _cp_rc = compact_premap_early(argc, argv);\n"
        "  if (_cp_rc) return _cp_rc;\n"
        "  argv = lean_setup_args",
        1,
    )
    s = s.replace("lean_run_main(&run_main, argc, argv)", "run_main(argc, argv)", 1)
    p.write_text(s, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
