# compact-lean4

Fast, low-memory runner for **unmodified** Lean 4 (`v4.36.0`) files using `import Mathlib` or `module; public import Mathlib`, with **zero modifications** to Lean's C++ compiler or runtime.

## Can I use this instead of `lean`?

**Yes, for checking a single file or writing its `.olean` with a supported Mathlib header.** Keep Lean 4 installed. This runner uses Lean's own parser, elaborator, tactics and module writer. It reuses an environment prepared for a specific Lean and Mathlib build.

| What you want to do | Command or tool |
|---|---|
| Check a file starting with `import Mathlib` | `./compact-lean File.lean` with the `priv` bundle |
| Write a compiled module | `./compact-lean -o File.olean File.lean` |
| Check a file starting with `module` followed by `public import Mathlib` | `./compact-lean File.lean` with the separate `exp` bundle |
| Run a batch of AI-generated proofs | Invoke the wrapper once per file with the same supported header |
| Build a Lake project, edit in VS Code, run the language server or use a different toolchain | Keep using the project's usual Lake, Lean and editor commands |

The fast path compares the parsed header with the saved header. An additional import, even after `import Mathlib`, can trigger fallback. For unsupported options, mismatched headers or missing or stale bundles, the wrapper runs `lean` from the caller's `PATH` with the original arguments. Ordinary proof errors are returned directly. Run in an environment where stock Lean can resolve your imports. **Keep the wrapper named `compact-lean`** so fallback cannot recursively invoke itself via `PATH`.

## Quick start

Use Bash from the repository root. You need a C compiler, Make, Python 3, Lean `leanprover/lean4:v4.36.0` (`611c117bfaf7b7ae1cfcf246ce6fba31e8f509e9`), and a built Mathlib checkout (tested on `fc4f59e577feb1a4956671bc04ac18aaaf8cd842`; any Mathlib revision is accepted automatically, and other Lean 4 builds can be tested with `--allow-untested-toolchain`, which runs an automatic ABI smoke test). Set `LEAN_ROOT` and `MATHLIB_ROOT` before sourcing [env.sh](env.sh) if your paths differ. The `priv` bundle takes about 7.6 GiB including the snapshot (mirroring compiled Mathlib's ~7.3 GiB for zero-copy native `mmap`, built once per machine and shared across all workers via the OS page cache); `exp` takes ~2.4 GiB. Only use trusted bundles built locally.

```bash
# Once per pinned build. Skip this block if the priv bundle is already built.
source env.sh
make all
python3 build_bundle.py build priv --out .build/bundle-priv
python3 build_bundle.py verify .build/bundle-priv
```

```bash
# Check a file or write a module. No source changes are required.
./compact-lean tests/corpus/Profile.lean
./compact-lean -o .build/Corpus.olean tests/corpus/Corpus.lean
```

For a known supported file, `./compact-lean --verbose tests/corpus/Profile.lean` prints `[COMPACT-TIMING]` and `[COMPACT-MEM]` on the fast path. Use plain calls for normal work. Wrapper-specific flags also pass through to stock Lean on fallback.

For the optional module header, build a second bundle.

```bash
python3 build_bundle.py build exp --out .build/bundle-exp --strict-excluded
./compact-lean tests/corpus/21_module_public_import.lean
```

## Experimental profile-guided layout

The [follow-up D3 experiment](layout/OLP.md) shares identical strings and uses an additional profile with 256-byte blocks. It reduced the median number of bundle pages touched from 5,130 to 4,513 on the same 13 files. The OLP2 compression test is separate. All runnable layouts retain native 64-bit Lean pointers. Use the same direct command below with `.build/layout/bundle-D3` after building D3.

The wrapper selects the standard bundles. **L3r is opt-in** and currently supports only the `priv` header. It puts frequently accessed objects together, then profiles the training files again to find accesses hidden on the first pass. See the [experiment, build instructions and raw measurements](layout/README.md) to create the additional bundle. With that bundle already built, run this command from the repository root.

```bash
bash -c 'source env.sh && .build/compact-lean-bin --bundle-dir .build/layout/bundle-L3r tests/corpus/Profile.lean'
```

The direct binary has **no fallback**. Exit 125 indicates an incompatible header or module name, 74 a loader or setup problem and 75 an address conflict. Use the wrapper for general CLI use.

On macOS arm64 with 16 KiB pages, the median number of distinct bundle pages touched across 13 held-out files fell from 9,535 to 5,130 (46% fewer). The table shows median peak RSS per process in batches of eight independent processes.

| File | Standard `priv` | L3r |
|---|---:|---:|
| Simple.lean | 267.7 MiB | 209.1 MiB |
| Profile.lean | 322.8 MiB | 248.4 MiB |

All 32 cases matched the standard runner's exit codes and diagnostics. Both tested `.olean` outputs matched the saved stock Lean hashes. The L3r export of 30 theorems passed leanchecker and lean4lean. Timing varied across runs. These results support a memory saving, with no established cold-start speedup.

## Why Stock `import Mathlib` Is Heavy

Lean 4 compiles Mathlib as 11,125 modules across **55,625 separate files** (`.olean`, `.olean.server`, `.olean.private`, `.ir.sig`, `.ir`) so Lake can update modules incrementally. At runtime, however, each `import Mathlib` maps all 55k regions separately at scattered virtual addresses (~139 TB VA span):
- **macOS arm64 (16 KiB pages):** ~383 MiB of kernel page tables alone (>50% of `phys_footprint`). Even Lean 4.36's built-in `--incr-load` keeps all 40k–55k regions separate.
- **Linux x86_64:** 55,625 VMAs sits close to the common default `vm.max_map_count = 65530`.
- **Extension merging:** `Compiler.LCNF.Specialize.specCacheExt` accounts for ~1.45 s of the ~3.35 s `addImportedFn` phase, and `runInitAttrsForModules` adds ~108 ms on every `--incr-load` invocation.

## Architecture

1. **One-time streaming bundle (`src/bundler.c`):**
   - Uses stock `lean --incr-header-save` once per Mathlib revision to capture the merged `Environment` and `DiscrTree` states (`simp`, `instances`, parser, all 347 extensions).
   - Performs a single linear `O(N)` streaming C pass (zero `std::unordered_map`, zero `max_sharing`) that packs all required `.olean*`/`.ir*` regions tightly (64-byte alignment) into one contiguous read-only `bundle.bin` relocated to a fixed VA (`0x200000000000`), and relocates the `.incr` snapshot to `0x210000000000`.
   - Two modes:
     - `priv` (`import Mathlib`): packs all 55,625 regions (`7.3 GiB`).
     - `exp` (`module; public import Mathlib`): packs 18,595 exported regions (`2.4 GiB`) and strictly verifies (`--strict-excluded`) that all 20,960 references to excluded `.olean.private`/`.olean.server` regions occur exclusively in `CompactedRegion.root` (`tag=0, cs_sz=56, nobj=2, field=1`), with `0` unmatched pointers.
2. **Full-semantics driver (`src/CompactLean.lean` + `src/runner_helper.c`):**
   - Maps `bundle.bin` read-only with non-overwriting fixed mapping (`MAP_FIXED_NOREPLACE` on Linux; hint + exact check on macOS) **before** `lean_setup_args`, with up to 5 ASLR retries before returning exit `75`.
   - Loads `bundled_incr` via Lean's own `CompactedRegion.read` (preserving v3 closure fixups) — **2 `mmap()` calls total** instead of 55,625.
   - Runs Lean's complete `Language.Lean.process` pipeline (`Elab.async`, `Linter.codeQualityLogExt`, `collectCommandLints`, `Linter.recordLints`, `writeIR`, `writeModule`, `moduleNameOfFileName`, exact header equality check).
3. **Safe wrapper (`compact-lean`) & atomic publishing (`build_bundle.py`):**
   - `build_bundle.py` stages `bundle.bin`, `bundled_incr`, `deps.tsv`, `deps_meta.json`, `.lock`, and compact `bundle.json` (<2 KiB) inside a fresh versioned generation directory, `fsync`s all files and directory metadata, and switches the bundle symlink in **one atomic POSIX `rename(2)`**. Retired generations are stamped `.retired` and never deleted synchronously during swap; `gc_old_generations` (`build_bundle.py gc`) only reclaims generations older than a grace window (default `60 s`) after acquiring a non-blocking exclusive `flock(LOCK_EX | LOCK_NB)` on `.lock` (while `runner_helper.c` holds `LOCK_SH`).
   - `compact-lean` pins the physical generation directory once per invocation (`pwd -P`), snapshots the caller's active `LEAN_PATH`, `LEAN_SYSROOT`, and `lean --githash` before loading `env.sh` (transparently falling back to the caller's untouched `lean` whenever the caller has a custom/conflicting environment such as `lake env`), verifies transitive staleness fail-closed via `deps_meta.json` (`lake-manifest.json`, root package `.olean`s, and atomic rebuilds across all ~1,325 unique transitive directories in ~8 ms; set `COMPACT_STRICT_DEPS=1` for per-file `stat` checks of all 55,625 files in `deps.tsv`, or `COMPACT_STRICT_DEPS=sha256` / `build_bundle.py verify --verify-content-hashes` to recompute per-file SHA-256 content hashes fail-closed across every transitive input), auto-selects `exp` vs `priv` from the header, and falls back to stock `lean` on unsupported flags, header mismatch (`125`), VA collision (`75`), or loader/staleness errors (`74`).
4. **Optional experimental fork server (`src/fork_server.c`):**
   - Eliminates the ~108 ms per-process `runInitAttrsForModules` cost for trusted local batch benchmarks by forking up to 8 children from a warmed 2-`mmap` parent (`COMPACT_EXPERIMENTAL_FORK=1` required when Darwin retains 2 threads; set `UV_USE_IO_URING=0` on Linux kernels with libuv `io_uring` enabled).

## Benchmarks (Linux x86_64, 16-core / 32-thread Zen 3, 128 GiB RAM, 4 KiB pages)

Measured on Linux x86_64 (AMD Ryzen 9 5950X, 16 cores / 32 threads, 128 GiB RAM, 4 KiB pages, Lean 4.36.0, Mathlib `fc4f59e5`, `LEAN_NUM_THREADS=1`, warm page cache). Wall times are medians of 3 warmed runs; `PSS`, `Private_Dirty`, `VmPTE`, and VMA counts are live snapshots from `/proc/<pid>/smaps_rollup`, `/proc/<pid>/status`, and `/proc/<pid>/maps` on `Profile.lean`. Full raw Linux artifacts: [baselines.json](results/linux-x86_64/baselines.json), [bench.json](results/linux-x86_64/bench.json), [scaling.csv](results/linux-x86_64/scaling.csv), [scaling.json](results/linux-x86_64/scaling.json), [lsp-memory.json](results/linux-x86_64/lsp-memory.json), [verify.json](results/linux-x86_64/verify.json), [checks.txt](results/linux-x86_64/checks.txt), [machine.json](results/linux-x86_64/machine.json).

### Single Worker (Linux x86_64)

| Mode | `Simple.lean` | `Profile.lean` | `PSS` | `Private_Dirty` | `VmPTE` | Lean data VMAs | Total VMAs |
|---|---:|---:|---:|---:|---:|---:|---:|
| Stock `lean 4.36` | `2,495.8 ms` | `3,586.0 ms` | `6,755.3 MiB` | `290.9 MiB` | `185.7 MiB` | `55,625` | `55,717` |
| Stock `lean --incr-load` | `1,274.4 ms` | `442.4 ms` | `2,545.0 MiB` | `74.0 MiB` | `185.0 MiB` | `55,626` | `55,716` |
| Warmed `lean --server` (LSP worker)* | `201.5 ms` | `202.1 ms` | `6,725.5 MiB` | `303.8 MiB` | `185.7 MiB` | `55,625` | `55,728` |
| **`compact-lean` CLI (`priv`)** | **`115.7 ms`** (21.6×) | **`196.9 ms`** (18.2×) | **`817.1 MiB`** (8.3×) | **`36.6 MiB`** (7.9×) | **`9.9 MiB`** (18.7×) | **`2`** | **`70`** (796×) |

*\*LSP numbers measure warm re-checks of an already-opened file and the resident file worker (cold open took `2,946.1 ms`). Direct `--verbose` invocation with default threads ([profile.txt](results/linux-x86_64/profile.txt)) reported `106.1 ms` total (`map_ms = 0.007 ms`), 90 total VMAs, `797.7 MiB` PSS, and `45.2 MiB` `Private_Dirty`.*

Lean data mappings drop from **55,625 to 2** (`bundle.bin` and `bundled_incr`), total process VMAs drop from **55,717 to 70** (on the common Linux default `vm.max_map_count = 65530`, stock Lean consumes ~85% of the per-process VMA limit while `compact-lean` uses 0.11%), and per-process kernel page tables (`VmPTE`) drop from **185.7 MiB to 9.9 MiB**.

### Parallel Scaling: 8–64 Concurrent Workers (`Profile.lean`, Linux x86_64)

Throughput (files/s, median of 3 batches with 1 file per worker) and combined **Sum PSS (GiB)** / **Sum `VmPTE`** across all live workers ([scaling.csv](results/linux-x86_64/scaling.csv); for experimental `fork`, 1 warmed parent per 8 workers is included in Sum PSS and `VmPTE`; parent startup is excluded from throughput; `UV_USE_IO_URING=0`):

| Workers | Stock `lean` (files/s · Sum PSS) | `--incr-load` (files/s · Sum PSS) | **`compact-lean` CLI (`priv`)** | **`compact-lean` fork (`priv`)** |
|---:|---:|---:|---:|---:|
| **8** | `2.06/s` · `8.60 GiB` | `6.79/s` · `3.38 GiB` | **`43.70/s` · `1.05 GiB`** | **`59.98/s` · `0.87 GiB`** |
| **16** | `3.49/s` · `10.87 GiB` | `9.10/s` · `3.77 GiB` | **`74.38/s` · `1.34 GiB`** | **`152.64/s` · `0.97 GiB`** |
| **32** | `3.98/s` · `15.19 GiB` | `11.64/s` · `4.59 GiB` | **`91.07/s` · `1.91 GiB`** | **`212.52/s` · `1.19 GiB`** |
| **64** | `4.35/s` · `24.22 GiB`† | `10.93/s` · `8.18 GiB` | **`80.42/s` · `3.08 GiB`** | **`213.92/s` · `1.60 GiB`** |

*†At 64 workers, stock Lean reached the host's 56 GiB cgroup limit including page cache (causing cache eviction without OOM kills), and both stock Lean (`11.60 GiB`) and `--incr-load` (`11.56 GiB`) consumed over **11.5 GiB of kernel page tables (`Sum VmPTE`) alone**, compared to `634.6 MiB` for `compact-lean` CLI and `421.1 MiB` for `compact-lean` fork (**28× less**).*

- At **32 workers**, `compact-lean` CLI achieves **91.07 files/s in 1.91 GiB Sum PSS** (**22.9×** faster than stock at **8.0×** less RAM; **7.8×** faster than `--incr-load` at **2.4×** less RAM), and experimental `fork` reaches **212.52 files/s in 1.19 GiB Sum PSS** (**53.4×** faster than stock at **12.8×** less RAM).
- On the separate `module; public import Mathlib` workload (`21_module_public_import.lean`, `exp` bundle, not directly comparable to `Profile.lean`), `exp` CLI reached **104.55 files/s** (`2.96 GiB` Sum PSS) and `exp` fork reached **263.34 files/s** (`1.48 GiB` Sum PSS) at 64 workers.

## Benchmarks (macOS Apple Silicon, 16 GiB RAM, 16 KiB pages)

These earlier measurements use `python3 tests/bench.py` and `/usr/bin/time -l`. Compact timings use the standard binary directly and exclude shell wrapper overhead. See [raw results](results/bench.json) for the repeated runs.

| Mode | Workload | Wall time | Max RSS | `phys_footprint` | CPU (`u + s`) |
|---|---|---:|---:|---:|---:|
| Stock `lean 4.36` | `Profile.lean` (`ring`, `simp`, `ModEq`, `omega`) | `3,830 ms` | `5,448.4 MiB` | `703.4 MiB` | `1,505 + 2,015 ms` |
| Stock `lean 4.36` | `Simple.lean` (1 `Nat` theorem) | `3,390 ms` | `5,447.2 MiB` | `698.4 MiB` | `1,465 + 1,875 ms` |
| **`compact-lean` (`priv`)** | `Profile.lean` | **`180 ms`** (21.3×) | **`323.7 MiB`** (16.8×) | **`40.5 MiB`** (17.4×) | `140 + 60 ms` |
| **`compact-lean` (`priv`)** | `Simple.lean` | **`150 ms`** (22.6×) | **`268.2 MiB`** (20.3×) | **`36.3 MiB`** (19.2×) | `100 + 40 ms` |
| **`compact-lean` (`exp`)** | `module; public import Mathlib` | **`170 ms`** | **`290.5 MiB`** | **`37.1 MiB`** | `130 + 40 ms` |

Internal phase breakdown (`Simple.lean`, `priv`): `incr_ms = 5.0 ms`, `init_ms = 108.2 ms` (87%), `elab_ms = 10.7 ms`.

### Comparison Against `--incr-load` and Persistent LSP Workers

Measured on the same Apple Silicon 16 GiB host with `python3 tests/bench_baselines.py` (raw data in [results/baselines.json](results/baselines.json)):

| Baseline / Mode | `Simple.lean` wall | `Profile.lean` wall | Max RSS | `phys_footprint` | Process isolation |
|---|---:|---:|---:|---:|---|
| Stock `lean --incr-load` (55k mmaps) | `1,170 ms` *(2.18 s sys)* | `1,370 ms` *(2.71 s sys)* | `1,647–1,682 MiB` | `689.0 MiB` | Full (fresh process) |
| Warmed `lean --server` (persistent LSP) | `204.9 ms` *(warm)* | `206.3 ms` *(warm)* | `4,053.5 MiB` | `284+ MiB`* | None (shared worker) |
| **`compact-lean` CLI (`priv`, 2 mmaps)** | **`190 ms`** *(60 ms sys)* | **`220 ms`** *(60 ms sys)* | **`266.8–320.7 MiB`** | **`35.1–37.5 MiB`** | **Full (fresh process)** |
| **`compact-lean` fork (`priv`, 8-way)** | — | **`~11.5 ms / file`** *(91.6 ms / 8)* | **`150.3 MiB / child`** | **`17.8 MiB / child`** | **Full (fresh child)** |

*\*For `lean --server`, `/usr/bin/time -l` on the parent server reports peak RSS across the worker (`4,053.5 MiB`) while attributing `phys_footprint` (`284.2 MiB`) to the watchdog process; warm latencies (`205–206 ms`) re-elaborate fresh theorem bodies inside a unique namespace while reusing the loaded Mathlib header (including Lean LSP's built-in edit debounce).*

Even Lean 4.36's built-in `--incr-load` still creates ~55k separate `mmap` regions per process (`689 MiB` `phys_footprint` and `2.2–2.7 s` kernel sys CPU). `compact-lean` cuts `phys_footprint` by **18–19×** and sys CPU by **36–45×** versus `--incr-load`, while matching a warmed persistent LSP worker's latency from a fully isolated process at **12–15× lower RSS**.

### 8-Way Parallel Throughput

| Mode | 8 concurrent files | Wall time | Median RSS / proc | Median `phys_footprint` / proc |
|---|---|---:|---:|---:|
| CLI (`priv`) | 8 × `Profile.lean` | `382.4 ms` | `322.0 MiB` | `39.2 MiB` |
| CLI (`priv`) | 8 distinct Mathlib files | `1,726.3 ms` | `296.0 MiB` | `39.6 MiB` |
| CLI (`exp`) | 8 × `module` file | `340.7 ms` | `289.4 MiB` | `36.0 MiB` |
| Fork (`priv`, exp.) | 8 × `Profile.lean` | **`91.6 ms`** | `150.3 MiB` | **`17.8 MiB`** *(parent `33.9 MiB` fp)* |
| Fork (`priv`, exp.) | 8 distinct Mathlib files | **`126.8 ms`** | `111.1 MiB` | **`16.8 MiB`** *(parent `33.9 MiB` fp)* |
| Fork (`exp`, exp.) | 8 × `module` file | **`75.2 ms`** | `127.7 MiB` | **`14.3 MiB`** *(parent `31.7 MiB` fp)* |

## Verification

- **Corpus equivalence (`tests/verify.py`):** **30 / 30** exact verdict and diagnostic match against stock Lean 4.36.0 on **both macOS arm64 and Linux x86_64** (`tests/corpus/`: `Nat.ModEq`, `simp`, `ring`, `omega`, `linarith`, `nlinarith`, `field_simp`, `norm_num`, `aesop`, `CommRing`, `Group`, `LinearAlgebra`, `Analysis`, `CategoryTheory`, custom macros/notations, `module; public import Mathlib`, and 7 negative cases).
- **Bit-identical `.olean` output:** `Corpus.olean` (`51cf9563...`) and `Overlay.olean` (`48de9568...`) match stock Lean byte-for-byte on **both macOS arm64 and Linux x86_64**.
- **External kernel replay:** all 30 theorems exported via `leanexport` (`73,698,038 B` NDJSON, 16,460 declarations) accepted by both `leanchecker --from-export` and `lean4lean --import` on both platforms.
- **Sibling isolation (`fork`):** compiling `Overlay.lean` alongside `Isolation.lean` confirms child definitions never leak across sibling workers.
- **Formal proofs — Lean model (`proofs/BundleModel.lean`):** **15 / 15** Lean 4 theorems (zero `sorry`, standard axioms) verified by Lean's kernel, `leanchecker`, and `lean4lean` — covering disjoint 64-byte packing, pointer relocation soundness/tag-preservation/injectivity, stream validator bounds, and `Environment`/`DiscrTree` overlay equivalence (`sibling_isolation` shows a sibling overlay `lookupOverlay frozen child2` depends only on `frozen` and `child2`, independent of any other sibling's local entries).
- **Formal proofs — production C bundler (`proofs/cbmc_bundler.c`):** **4 / 4** CBMC bounded model checking harnesses (**4,898 / 4,898** symbolic properties verified, 0 failures via `make cbmc`) included directly over verbatim `src/bundler.c` — proving overflow-free `u64_add_ok`/`u64_mul_ok`/`align_up`, memory/bounds safety of `parse_region_header` across arbitrary 104-byte headers, binary-search & fail-closed soundness of `relocate_ptr`, and zero out-of-bounds/overflow errors in `relocate_buffer` across all symbolic Lean object tags. Scope notes: fatal `exit()` paths are modeled as `__CPROVER_assume(0)`, `harness_relocate_buffer` checks a 128-byte v2 region (96-byte header + 32-byte symbolic payload) with `COMPACT_LAYOUT` excluded.
- **Transitive staleness, content hashing, large metadata & flock-safe atomic GC (`tests/test_staleness.py`):** 11/11 unit tests covering `<2 KiB` `bundle.json` with 1,500 transitive dirs, `>100 KiB` `bundle.json` parsing in compiled `compact-lean-bin`, fail-closed missing `deps.tsv`/`deps_meta.json`, transitive leaf directory invalidation, in-place `stat` detection, forged same-size/same-mtime 1-byte flip detection via per-file SHA-256 (`--verify-content-hashes` / `COMPACT_STRICT_DEPS=sha256`), `lake-manifest.json`/`LEAN_PATH` drift, caller-environment preservation/fallback, and deferred `flock`-safe generation GC.
- **Bundler hardening (`tests/test_bundler_asan.sh`):** 12/12 malformed-input/overflow/overlap/excluded-site tests pass under **full ASan+UBSan on Linux x86_64 (GCC)** and UBSan on macOS arm64 (Clang).
- **Continuous integration (`.github/workflows/ci.yml`):** builds and runs `make all` (`-Werror`), `make test-asan` (full ASan+UBSan), `make test-staleness`, `layout/repack.c` tests, `make proofs`, and `make cbmc` on `ubuntu-latest` (Linux x86-64 GCC). Full Mathlib bundle builds (~7.6 GiB) and 30-file equivalence/scaling benchmarks exceed standard GitHub-hosted runner disk budgets and are reproduced on dedicated Linux x86_64 and macOS arm64 hosts.

### Reproduce the standard checks

With both standard bundles built, run these commands from the repository root in Bash.

```bash
source env.sh
make test-asan
make test-staleness
make cbmc
make proofs
python3 tests/verify.py
python3 tests/bench.py
python3 tests/bench_baselines.py
```

## Limitations

- Depends on Lean 4's internal `CompactedRegion` / `IncrSnapshot` binary layouts. Any Mathlib revision works automatically, and untested Lean 4 builds can be tried via `--allow-untested-toolchain` (which runs an automatic ABI smoke test); bundles must be rebuilt on toolchain or transitive dependency updates.
- `priv` bundles occupy ~7.6 GiB on disk because they preserve compiled Mathlib's native 64-bit object layout (~7.3 GiB) for zero-copy `mmap` with zero modifications to Lean (`exp` mode is ~2.4 GiB; see [layout/OLP.md](layout/OLP.md) for offline 32-bit pointer compression measurements). One bundle is shared across all concurrent processes via the OS page cache.
- Bundles contain raw relocated pointers and closure layouts — **only load locally built, trusted bundles on the same machine/architecture**.
- Not yet wired into VS Code LSP, Lake, or arbitrary custom import headers (other headers and custom caller environments transparently fall back to stock `lean`).
- Experimental `fork` mode is intended only for trusted local batch runs (set `UV_USE_IO_URING=0` on Linux kernels with libuv `io_uring`); multi-threaded system/FFI state across `fork()` is not guaranteed safe for arbitrary plugins.
- macOS 26 Apple Clang ASan runtime currently hangs on a trivial `main()`; `tests/test_bundler_asan.sh` auto-detects this and runs UBSan locally while running full ASan+UBSan on Linux/CI.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

Built by QED Contributors.
