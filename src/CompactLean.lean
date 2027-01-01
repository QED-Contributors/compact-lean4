module
import Lean
import all Lean.Elab.Frontend
import all Lean.CompactedRegion

/-!
Full-semantics Lean 4.36 compiler driver over a 2-`mmap` contiguous Mathlib bundle.
Combines the single-bundle loader (`helver`) with the complete `Language.Lean.process`
pipeline including async elaboration, linters, IR emission, exact header matching,
and optional experimental fork-server batch execution (`asver`).

Licensed under the Apache License, Version 2.0.
-/

open Lean Lean.Elab

@[extern "compact_get_bundle_region"] opaque getBundleRegion : IO CompactedRegion
@[extern "compact_get_incr_path"]     opaque getIncrPath     : IO String
@[extern "compact_mem_json"]          opaque memJson         : IO String
@[extern "compact_serve_fork"]        opaque serveFork       : @& Language.Lean.InitialSnapshot → IO Unit
@[extern "compact_raw_exit"]          opaque rawExit         : UInt32 → IO Unit

def compileOpts : Options :=
  Lean.internal.cmdlineSnapshots.set (Elab.async.set {} true) true

def startProcess (input file : String) (mod : Name) (old? : Option Language.Lean.InitialSnapshot) :
    IO Language.Lean.InitialSnapshot := do
  let ctx := Parser.mkInputContext input file
  Language.Lean.process (fun stx => pure <| .ok {
    imports := stx.imports
    isModule := stx.isModule
    mainModuleName := mod
    opts := compileOpts
    trustLevel := 1025
  }) old? { ctx with }

@[export compact_job]
def runJob (old : Language.Lean.InitialSnapshot) (file output : String) : IO UInt32 := do
  let input ← IO.FS.readFile file
  let mod ← try
    moduleNameOfFileName file none
  catch e =>
    if !output.isEmpty then
      return 125
    pure `_stdin
  let (header, _, msgs) ← Parser.parseHeader (Parser.mkInputContext input file)
  if msgs.hasErrors || !(header.raw.unsetTrailing.eqWithInfo old.stx.unsetTrailing) then
    return 125
  let snap ← startProcess input file mod (some (Lean.Elab.setMainModule old mod))
  let snaps := Language.toSnapshotTree snap
  let errors ← snaps.runAndReport compileOpts false {}
  let some cmdState := Language.Lean.waitForFinalCmdState? snap | return 1
  if errors then return 1
  if !output.isEmpty then
    let mut env := cmdState.env
    let entries := Language.Lean.foldCmdSnaps? snap #[]
      (· ++ ·.elabSnap.resultSnap.get.codeQualityEntryTasks) |>.getD #[]
    for task in entries do
      env := Linter.codeQualityLogExt.modifyState env fun es => es ++ task.get
    let commandLints := Lean.Elab.collectCommandLints snaps none #[]
    env ← Linter.recordLints (FileMap.ofString input) env commandLints
    writeModule (writeIR := !Compiler.compiler.postponeCompile.get cmdState.scopes[0]!.opts) env output
  Runtime.forget snaps
  return 0

private structure ParsedArgs where
  file    : String := ""
  output  : String := ""
  fork    : Bool   := false
  verbose : Bool   := false
  noInit  : Bool   := false

private def parseCli (args : List String) : Except String ParsedArgs := do
  let mut p : ParsedArgs := {}
  let mut rest := args
  let mut positionalOnly := false
  while !rest.isEmpty do
    match rest with
    | [] => break
    | "--" :: tail =>
      positionalOnly := true
      rest := tail
    | "--bundle-dir" :: _ :: tail =>
      if positionalOnly then
        .error "unexpected option after --"
      else
        rest := tail
    | "--verbose" :: tail =>
      if positionalOnly then
        .error "unexpected option after --"
      else
        p := { p with verbose := true }
        rest := tail
    | "--no-init" :: tail =>
      if positionalOnly then
        .error "unexpected option after --"
      else
        p := { p with noInit := true }
        rest := tail
    | "-o" :: out :: tail =>
      if positionalOnly then
        .error "unexpected option after --"
      else
        p := { p with output := out }
        rest := tail
    | "fork" :: tail =>
      if !positionalOnly && p.file.isEmpty then
        p := { p with fork := true }
        rest := tail
      else if p.file.isEmpty then
        p := { p with file := "fork" }
        rest := tail
      else if p.output.isEmpty then
        p := { p with output := "fork" }
        rest := tail
      else
        .error "unexpected argument: fork"
    | arg :: tail =>
      if !positionalOnly && arg.startsWith "-" then
        .error s!"unsupported option: {arg}"
      else if p.file.isEmpty then
        p := { p with file := arg }
        rest := tail
      else if p.output.isEmpty then
        p := { p with output := arg }
        rest := tail
      else
        .error s!"unexpected argument: {arg}"
  return p

public unsafe def main (args : List String) : IO UInt32 := do
  let t0 ← IO.monoNanosNow
  let cli ← match parseCli args with
    | .ok c => pure c
    | .error e =>
      IO.eprintln s!"compact-lean-bin: {e}"
      return 74

  if !cli.fork && cli.file.isEmpty then
    IO.eprintln "usage: compact-lean-bin --bundle-dir <DIR> [--verbose] [-o out.olean] <file.lean> | fork"
    return 74

  initSearchPath (← findSysroot)
  enableInitializersExecution

  let tMap0 ← IO.monoNanosNow
  let bundleReg ← getBundleRegion
  let incrPath ← getIncrPath
  let tMap1 ← IO.monoNanosNow
  let memBundle ← if cli.verbose then memJson else pure ""

  let (incr, incrReg) ← CompactedRegion.read (α := Lean.Elab.IncrSnapshot) incrPath #[bundleReg]
  let tIncr1 ← IO.monoNanosNow
  let memIncr ← if cli.verbose then memJson else pure ""

  let some hps := incr.snap.processedResult.get
    | do
      IO.eprintln "compact-lean-bin: snapshot missing processedResult"
      Runtime.forget incrReg
      Runtime.forget bundleReg
      return 74

  let tInit0 ← IO.monoNanosNow
  if !cli.noInit then
    withImporting <| runInitAttrsForModules hps.cmdState.env incr.initModIdxs compileOpts
  let tInit1 ← IO.monoNanosNow
  let memInit ← if cli.verbose then memJson else pure ""

  if cli.fork then
    serveFork incr.snap
    Runtime.forget incrReg
    Runtime.forget bundleReg
    return 0

  let tElab0 ← IO.monoNanosNow
  let rc ← runJob incr.snap cli.file cli.output
  let tElab1 ← IO.monoNanosNow
  if cli.verbose then
    let memFinal ← memJson
    IO.eprintln s!"[COMPACT-TIMING] rc={rc} map_ms={(tMap1 - tMap0).toFloat / 1e6} incr_ms={(tIncr1 - tMap1).toFloat / 1e6} init_ms={(tInit1 - tInit0).toFloat / 1e6} elab_ms={(tElab1 - tElab0).toFloat / 1e6} total_ms={(tElab1 - t0).toFloat / 1e6}"
    IO.eprintln s!"[COMPACT-MEM] after_bundle={memBundle}"
    IO.eprintln s!"[COMPACT-MEM] after_incr={memIncr}"
    IO.eprintln s!"[COMPACT-MEM] after_init={memInit}"
    IO.eprintln s!"[COMPACT-MEM] final={memFinal}"

  Runtime.forget incrReg
  Runtime.forget bundleReg
  rawExit rc
  return rc
