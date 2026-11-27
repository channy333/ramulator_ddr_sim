# Validation record

Validated on Linux with GCC 14.2, CMake 4.4, Python 3.12.14.
Pinned DRAMPower: `a2068bc58411ff36abb2f6aab74b1a5fbe98e93d`.

## Completed

- Offline configure and native build using the bundled vendor sources.
- `verify_sources.py`: all 404 vendor files match their recorded SHA-256.
- `verify.py`: **22 tests passed**. Closed forms are computed independently in Python
  from the voltage/current values, bank target count, duration and device count.
- `smoke_ramulator.py`: actual C++ Ramulator controller, actual CmdTraceRecorder,
  stats reset after 8,000 cycles, stop after 30,000 cycles, replay of the whole prefix.
  All six combinations passed:

| Refresh | DDR5_4800AN | DDR5_4800B |
| --- | --- | --- |
| REFno | PASS | PASS |
| REFab | PASS | PASS |
| REFsb | PASS | PASS |

These smoke tests verify adapter integration and state preservation. They are synthetic
controller tests, **not GPT-2 measurements or policy comparisons**.

## precharge-noop-v2 regression

The user-provided failing neighborhood contains PREpb at 609359, PREab at 609375,
REFab at 609409 and ACT at 610116, with tRP=34, tRFC=708 and ACT offset=1.
The old adapter rejected PREab's no-op target 16 CK after the previous PREpb.
The new check preserves the original precharge recovery and does not charge an extra PRE
for an already-precharged bank. It keeps refresh recovery and too-early ACT checks.

Five additional tests cover this sequence, redundant same-bank PRE, energy neutrality,
too-early ACT rejection and PRE rejection during a refresh. All 22 tests pass.
The full user GPT-2 trace is not available here; the exact provided neighborhood was reproduced.

The actual C++ controller -> CmdTraceRecorder -> DRAMPower integration also passed six
heavier-traffic conditions (REFno/REFab/REFsb x AN/B): 150,000 cycles, 30,000 warmup cycles,
one request every 40 cycles, with writes mixed into reads. This exercises more refresh/precharge
overlap than the original one-request-per-400-cycle smoke test.

The smoke assertion checks REFab's 32 target banks and REFsb's eight target banks per command.
It also checks that commands preceding the reset remain in the trace and are replayed as warmup.
Multi-cycle command offsets and flat bank addressing match the inspected Ramulator source.

Python syntax compilation and Bash syntax checks passed. The runner dry-run handles paths with spaces,
does not create result files and prints all three policy commands. Existing output/energy files are protected.

## Execution still required in the user's container

The user's gem5 binary and GPT-2 model run in a different Docker environment. They were not executed here.
Run the documented tiny command first to verify the final gem5 workload/ROI integration there.
No user GPT-2 energy results are supplied or fabricated by this kit.

## Model limits

No hardware power measurement, PMIC/PHY calibration, interface switching-data validation,
retention-error validation or newly implemented low-power controller policy is claimed.
Datasheet current limits and an explicit uncalibrated bank-background assumption are inputs
to the model, not experimentally fitted parameters.
