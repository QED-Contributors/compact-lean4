# Profile-Guided Layout Refinement (D1–D3) and OLP2 Pointer Compression

This follow-up continues the [L3r layout measurements](README.md) on macOS arm64 (16 KiB pages), Lean 4.36.0, and Mathlib `fc4f59e5`. All changes are confined to the laboratory repacker in `compact-lean4`; stock Lean and the default CLI wrapper remain unchanged.

## Physical Bundle Comparison

Medians across the same 13 evaluation files excluded from profile construction (note that this set was visible during algorithm development). Distinct touched pages are counted once per process. "Hot region" is the aligned hot tail appended to the bundle, not total bundle size.

| Variant | Hot region (MiB) | Init pages | Total pages / proc | Touched pages (MiB) |
|---|---:|---:|---:|---:|
| L0 (standard `compact-lean4`) | — | 6,800 | 9,535 | 149.0 |
| L3r (previous experiment) | 50.2 | 3,633 | 5,130 | 80.2 |
| D1 (string deduplication) | 45.3 | 3,530 | 4,962 | 77.5 |
| D2 (string dedup + IR search nodes) | 54.1 | 3,795 | 5,260 | 82.2 |
| **D3 (string dedup + extra 256-byte profile)** | **46.8** | **3,242** | **4,513** | **70.5** |

`D3` touched **12.0% fewer pages** than `L3r` and **52.7% fewer** than `L0`, improving all 13 evaluation files. Tracing covers only the bundle mapping; process RSS also includes other mappings, heap, code, and the `.incr` snapshot.

* **D1** retains the `L3r` plan and deduplicates 112,943 repeated `LeanString` objects inside the hot region, saving 5,076,192 bytes. Equality compares full object bytes including header and padding; hashing selects table buckets only, so hash collisions never merge distinct strings. Other object classes remain distinct. Internal repacker references use 32-bit offsets in 8-byte units.
* **D2** tested pre-packing binary-search nodes of sorted `IR.Decl` arrays. Across 1,025 modules whose `.ir` regions were touched during init, the first six binary-search levels, `Name` chains, and small declaration arrays were collected ([plan](results/olp/ir.json): 1,094,760 bytes). During init, touched pages outside the hot region dropped from 2,297 to 2,182, while touched pages inside the hot region rose from 1,233 to 1,613 vs D1. This strategy is not worth adopting.
* **D3** retains `L3r` coverage and adds one residual profiling pass on the same 11 training files, selecting 6,028 extra 256-byte blocks outside the previously moved region. Ordering uses `(file, phase)` pair counts and pair bitmasks (original 1 KiB blocks are split into four 256-byte blocks). Repacking from L0 moved 1,407,681 objects and deduplicated 116,382 string duplicates, for a net moved size of 49,109,160 bytes. Building and hashing D3 took 48.8 s (excluding trace capture and input hash checks). The D2 IR heuristic is disabled. Separating the 256-byte block granularity effect from the extra profiling pass requires an additional ablation.

## OLP2 Pointer-Compression Codec Probe

[Measurements](results/olp/olp.json) evaluate an offline 32-bit relative-pointer transform (`words.c`) over 4 GiB sub-ranges. The codec reversibly transforms all matching pointer-shaped words (including coincidental scalars) in frames up to 256 KiB; sizes sum frame lengths without an external index, and every decoded frame is verified byte-for-byte against the original.

| Hot region | Raw bytes | After pointer transform | Direct Zstd -3 | Transform + Zstd -3 |
|---|---:|---:|---:|---:|
| L3r | 52,625,408 | 42,506,064 | 15,021,595 | 14,598,219 |
| D1 | 47,546,368 | 37,347,664 | 14,027,181 | 13,860,825 |
| D2 | 56,754,176 | 43,907,884 | 16,911,173 | 16,524,202 |
| D3 | 49,119,232 | 38,576,700 | 14,534,308 | 14,335,219 |

On `D3`, pointer replacement saves 21.5% before Zstd but only 1.4% on top of direct Zstd -3. These figures apply only to the ~47 MiB hot region and cannot be extrapolated to the full 7.3 GiB bundle. This probe is offline only: Lean reads native 64-bit pointers directly, so codec savings do not reduce runtime RSS without modifying Lean's object representation.

## Reproducing

Run from the `compact-lean4` root after building `L3r` and its traces from the [initial experiment](README.md). Building `D3` requires ~7.6 GiB free space plus temporary workspace (~23 GiB if keeping D1, D2, and D3 simultaneously).

```bash
bash layout/build.sh
python3 layout/test_repack.py
python3 layout/lab.py residual
python3 layout/lab.py build D3
python3 layout/lab.py check D3
python3 layout/lab.py kernel D3
python3 layout/holdout.py
python3 layout/check_diagnostic.py
python3 layout/lab.py bench L3r D3 --repeats 6
python3 layout/batch.py D3
python3 layout/lab.py report L3r D3
```

Control ablations (and the optional offline codec probe, which requires Python 3.14+ with `compression.zstd` and a path to an external `words.c` codec implementation):

```bash
python3 layout/lab.py build D1 D2
python3 layout/lab.py check D1 D2
python3 layout/lab.py bench L3r D1 --repeats 4
python3 layout/lab.py bench L3r D2 --repeats 6
python3 layout/lab.py kernel D2
python3 layout/lab.py report L3r D1 D2 D3
python3 layout/olp_probe.py /path/to/words.c
```

To run an already built `D3` bundle directly:

```bash
bash -c 'source env.sh && .build/compact-lean-bin --bundle-dir .build/layout/bundle-D3 tests/corpus/Profile.lean'
```

Only use trusted local bundles matching the `import Mathlib` header. The direct binary returns an error on incompatible headers, and the standard wrapper defaults to unmodified bundles. String deduplication alters pointer identity observable by unsafe code; equivalence for arbitrary unsafe plugins is not established.

## Compatibility and Independent Hold-Out

All three variants (`D1`, `D2`, `D3`) matched `L0` exit codes, stdout, and stderr across all 32 corpus files (including 8 negative tests), and produced `Corpus.olean` and `Overlay.olean` matching the saved stock Lean SHA-256 hashes. Synthetic repacker unit tests pass under both normal and UBSan builds (cross-region pointers, MPZ objects, scalars, merging two identical strings while preserving a distinct third string, and rejecting invalid identifiers).

After finalizing the algorithm, an independent hold-out check ran on [10 additional MathlibTest files](results/olp/holdout.json) (using temporary copies with `module` stripped from 9 files and leading comments trimmed from 2 so headers match the `priv` snapshot; theorem bodies unchanged). `L0`, `L3r`, and `D3` agreed on verdicts and diagnostics on all 10 files. Across the 9 passing files, median touched pages dropped from **6,202 (`L3r`) to 5,657 (`D3`)** (**-8.8%**), improving all 9 files.

One hold-out file (`FinCoercions.lean`) expects `?_` in `#guard_msgs` but produces `?m.4` under standalone invocation; [stock Lean and D3 produced the identical diagnostic](results/olp/diagnostic.json) because the pinned `lakefile.lean` disables `pp.mvars.anonymous` via `mathlibTestOptions`. Adding `set_option pp.mvars.anonymous false` to a separate copy made [all three (`L0`, `L3r`, `D3`) pass](results/olp/project-option.json) (tracked separately and excluded from the 9-file median).

For `D2` and `D3`, `Corpus.olean` was re-exported via `leanexport`; `leanchecker` accepted all 30 theorems and `lean4lean` verified all 16,460 declarations. See [results/olp/report.json](results/olp/report.json) for bundle hashes and page counts.

## RSS and Wall Time

[Repeated measurements](results/olp/bench-L3r-D3.json) ran with the standard binary (one warmup + six interleaved runs per file, warm page cache, separate processes). Table shows medians:

| File | L0 peak (MiB) | L3r peak (MiB) | D3 peak (MiB) | L3r -> D3 (ms) |
|---|---:|---:|---:|---:|
| Simple | 268.0 | 209.3 | 202.0 | 264 -> 260 |
| Profile | 323.5 | 249.0 | 239.9 | 253 -> 252 |
| 13_commring | 375.4 | 299.2 | 289.8 | 517 -> 563 |
| 18_category_theory | 295.3 | 240.8 | 233.1 | 242 -> 251 |

`D3` saved an additional 7–10 MiB of peak RSS per process, without a consistent wall-time speedup (`CommRing` median wall time rose ~9%). Control runs for [D1](results/olp/bench-L3r-D1.json), [D2](results/olp/bench-L3r-D2.json), and earlier loaded-host [single-process](results/olp/bench-L3r-D3-busy.json) and [batch](results/olp/batch-D3-busy.json) runs are archived alongside. Cold starts, SSD I/O, and hardware cache/TLB counters were not measured.

In [8-way parallel batches](results/olp/batch-D3.json) (four timed batches after warmup), median per-process peak RSS fell `208.9 -> 201.5 MiB` on `Simple` and `248.4 -> 239.4 MiB` on `Profile`, while batch wall times moved `529 -> 516 ms` and `607 -> 596 ms`. (Per-process RSS includes shared pages and cannot be summed for total physical RAM.)

**Decision:** keep `D3` available for memory-constrained experiments and compare it against a control with the same third pass minus string deduplication on other projects and Linux. For the default wrapper, the incremental gain does not yet justify the extra profiling pass or the pointer-identity trade-off of string deduplication.
