# Profile-Guided Layout for compact-lean4

**Follow-up:** [D3, second-pass 256-byte profiling, string deduplication, and OLP2 codec evaluation](OLP.md). This document reports the baseline L0–L3r measurements.

This experimental branch targets standard `import Mathlib` (`priv` mode). It takes an already built `compact-lean4` bundle, relocates hot objects into a dense region, and patches pointers in `bundle.bin` and `bundled_incr`. User files, the Lean toolchain, and the original `.olean` files remain untouched.

**Main result:** after a second profiling pass, the median number of touched Mathlib bundle pages dropped by **46.2%**. Simple frequency-based grouping already achieved 38.9%. On a single pass, co-access grouping showed no clear advantage over frequency grouping on this metric.

## Reproducing the Measurements

Tested on macOS 26.5.1 arm64 (16 KiB pages), Lean 4.36.0 (`611c117b`), and Mathlib `fc4f59e5`. Requires Python 3.10+, a C11 compiler, and `LEAN_ROOT` / `MATHLIB_ROOT` configured via `env.sh`. Run from the `compact-lean4` repository root in a fresh working directory. Keeping all four bundles on disk requires roughly 31 GiB of free space plus temporary workspace. Both the tracer and the repacker are disabled in standard builds.

```bash
bash layout/build.sh
python3 layout/test_repack.py
bash tests/test_bundler_asan.sh
python3 layout/lab.py base
python3 layout/lab.py profile
python3 layout/lab.py replay
python3 layout/lab.py build L2 L3
python3 layout/lab.py check L2 L3
python3 layout/lab.py refine
python3 layout/lab.py build L3r
python3 layout/lab.py check L3r
python3 layout/lab.py kernel L3r
python3 layout/lab.py report L2 L3 L3r
python3 layout/lab.py bench L3 L3r
python3 layout/batch.py
python3 layout/lab.py bench L3r --repeats 12
```

`base` builds `.build/bundle-priv` and writes the region size table. If a verified bundle and its matching dependency list already exist, pass `python3 layout/lab.py base --deps path/to/header.incr.deps`. For these measurements the size list was generated from the manifest of the same build. Profiles, plans, reports, and alternate bundles live under `.build/layout`. Rebuilding directly over an existing bundle is disallowed. To invoke a prebuilt layout directly:

```bash
bash -c 'source env.sh && .build/compact-lean-bin --bundle-dir .build/layout/bundle-L3r tests/corpus/Profile.lean'
```

## Touched Bundle Pages

The training profile uses 11 corpus files (`01, 02, 04, 06, 07, 09, 10, 11, 14, 16, 19`). Evaluation uses the remaining 9 files from `01–20` plus `Simple`, `Profile`, `Overlay`, and `Corpus` (`Corpus` contains 30 theorems from MathlibTest). Splitting is per file; some tactics and problem families appear in both sets. The refinement pass (`L3r`) re-profiled the same 11 training files. Because the evaluation set was inspected after the first pass before deciding to refine, any further layout iteration should be validated on a fresh hold-out set.

Medians across the 13 evaluation files. "Total" counts each distinct page once per process. "Runs" is the number of contiguous page runs in the sorted set of touched page numbers (access ordering and SSD read requests cannot be inferred from this count alone).

| Variant | Init | Elaboration | Total | Touched MiB | Runs |
|---|---:|---:|---:|---:|---:|
| L0 (standard `compact-lean4`) | 6,800 | 3,837 | 9,535 | 149.0 | 5,057 |
| L2 (frequency) | 3,981 | 2,798 | 5,826 | 91.0 | 1,934 |
| L3 (frequency + co-access) | 4,100 | 2,631 | 5,858 | 91.5 | 1,923 |
| L3r (refined L3 profile) | 3,633 | 2,268 | 5,130 | 80.2 | 1,789 |

`L3r` reduced touched pages on all 13 files: `Simple` dropped `7,683 -> 3,926`, `Profile` dropped `9,748 -> 4,979`, and `Corpus` dropped `18,346 -> 11,939`. Zero accesses to tracked bundle pages occurred while reading the `.incr` snapshot itself. The snapshot file, heap, and shared libraries lie outside the traced range.

## Methodology

* `trace.c` hooks the four existing telemetry points in `CompactLean.lean`. It protects the bundle mapping with `PROT_NONE`, logs the faulting address on first touch, restores `PROT_READ`, and re-protects at phase boundaries. Each event is 8 bytes (high byte: phase; low 56 bits: offset). During training, a 128-page FIFO ring allows capturing repeated touches; when counting distinct pages, the ring is disabled across all variants. On L0 both configurations yielded identical distinct-page counts on all 13 files.
* `L2` counts how many training files touch each 1 KiB block. `L3` breaks frequency ties by a bitmask of `(file, phase)` pairs, then by original offset. `L3r` adds newly exposed accesses at old addresses after relocating hot objects and builds a fresh plan relative to L0. A profile is tied to a specific binary bundle and must be regenerated when rebuilding the bundle.
* Trace-only simulation at 16 KiB pages predicted `L0 = 9,535`, `L1 = 9,440`, `L2 = 2,002`, `L3 = 1,814` (`L1` is a static heuristic selecting `ModuleData`, its arrays, and top-level `Name`/`ConstantInfo` objects; it was evaluated only in simulation). Physical relocation exposes secondary accesses previously hidden on the same page and preserves object boundaries, so trace simulation substantially overestimates savings. The 4 KiB estimates in the JSON artifacts are derived from the same incomplete 16 KiB traces; Linux 4 KiB measurements require native runs.
* `repack.c` compiles with two conditional extension hooks in `src/bundler.c`. Pass 1 selects whole objects overlapping chosen blocks while pinning the first object (synthetic root) and objects larger than 16 KiB in place, building a sparse relocation map including internal MPZ pointers. Pass 2 rewrites typed pointer fields and region roots, zeros vacated slots, appends hot objects to the hot tail, and updates pointers in the v3 snapshot while preserving its trailer. `L3r` relocated 1,361,193 objects, growing the bundle by ~50.2 MiB. In this run, L0 took 234.83 s before hashing; repacking + hashing took 33.31 s for L3 and 47.11 s for L3r (excluding trace collection and input hash checks).
* Repacked bundles are consumed by the unmodified standard runner. Because repacking leaves zeroed gaps inside regions, linear scanning as raw `.olean` regions is no longer valid and repacking always takes L0 as input. Only trusted local snapshots from the pinned Lean build should be used. The `mprotect` signal handler is OS-specific and restricted to the laboratory binary; never use the tracing binary for timing benchmarks.

## Correctness

All three physical layouts were checked directly with `.build/compact-lean-bin`. Every variant matched L0 exit codes, stdout, and stderr across all 32 corpus files (including 8 expected-error cases). Both `Corpus.olean` and `Overlay.olean` matched L0 byte-for-byte and matched the saved stock Lean SHA-256 hashes from [results/verify.json](../results/verify.json) (the full corpus was not re-run under stock Lean during this experiment). For `L3r`, all 30 theorems in `Corpus` were re-exported via `leanexport` (`73,698,038` bytes); `leanchecker` accepted the export and `lean4lean` verified all 16,460 declarations.

Unit tests in `layout/test_repack.py` cover MPZ pointers on block boundaries, scalar fields, cross-region references, v3 snapshot trailers, and rejection of malformed plans. The standard bundler test suite passed 12/12 under UBSan (the ASan binary did not start within the script timeout on this host). `module; public import Mathlib`, interactive LSP, and the fork server were not exercised under repacked layouts.

## Eight Concurrent Processes

Each worker runs the standard runner with its own `argv`. Each variant/file pair runs one warmup batch followed by four timed batches in interleaved order. Times are whole-batch wall times; RSS is the median of per-process peaks across 32 observations (per-process RSS cannot be summed to estimate total RAM because pages are shared).

| File | L0 (ms) | L3r (ms) | L0 (MiB / proc) | L3r (MiB / proc) |
|---|---:|---:|---:|---:|
| Simple | 393 | 375 | 267.7 | 209.1 |
| Profile | 540 | 512 | 322.8 | 248.4 |

The highest observed single-process peak for `L3r` was 209.61 MiB (`Simple`) and 249.19 MiB (`Profile`). See [raw batch data](results/batch.json) and [page counts, metadata, and checks](results/report.json).

## Single Process

One warmup run per variant, then 12 interleaved runs per file. Wall time is measured from process spawn to `wait4` return; RSS and minor page faults come from `rusage` of the same process. Table shows medians.

| File | L0 (ms) | L3r (ms) | L0 peak (MiB) | L3r peak (MiB) | Minor faults (L0 -> L3r) |
|---|---:|---:|---:|---:|---:|
| Simple | 231.4 | 217.3 | 268.0 | 209.3 | 34,553 -> 30,795 |
| Profile | 311.9 | 300.8 | 323.5 | 249.0 | 39,260.5 -> 34,489.5 |
| 13_commring | 358.9 | 357.5 | 375.4 | 299.2 | 42,735.5 -> 37,861 |
| 18_category_theory | 243.3 | 239.1 | 295.3 | 240.7 | 36,599 -> 33,103 |

See [12-run benchmark](results/bench-L3r.json) and [initial 6-run L3/L3r series](results/bench-L3-L3r.json). In the initial series `Simple` measured 223.4 ms (L0) vs 252.0 ms (L3r). In the 12-run series `L3r` was faster in 10/12 pairs on `Simple`, 8/12 on `Profile`, 6/12 on `CommRing`, and 9/12 on `CategoryTheory`, with substantial run-to-run variance, so claiming a consistent startup speedup is premature. Median major faults were 1 across every cell (warm page cache). Cold SSD reads, CPU/TLB misses, and `Private_Dirty` were not measured separately.

## Decision

Keep as an opt-in memory-saving experiment. Simple frequency grouping captures most of the first-pass gain; a controlled follow-up should re-profile `L2` as well and test `L2`/`L3` on fresh projects on Linux with 4 KiB pages. Enabling by default would require independent cold-start validation and accounting for profiling cost. Porting across Lean versions requires auditing the `CompactedRegion` ABI, `ModuleData` and snapshot layouts, object tagging, pointer fields, and initialization phases.
