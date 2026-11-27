"""GPT-2 CPU SE-mode configuration for Ramulator 2.1 + gem5 v25.1.

Run this with gem5.opt, not with the host's python interpreter.
The default /workspace layout assumes this directory is under the Ramulator root.
"""

import argparse
import json
import sys
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--ramulator-root", type=Path, default=Path(__file__).resolve().parent.parent)
parser.add_argument("--binary", type=Path, required=True)
parser.add_argument("--cpu", choices=("timing", "o3"), default="timing")
parser.add_argument("--cache", choices=("none", "l1", "l1l2"), default="l1l2")
parser.add_argument("--l1d-prefetch", choices=("on", "off"), default="on")
parser.add_argument("--l2-prefetch", choices=("on", "off"), default="on")
parser.add_argument("--refresh", choices=("allbank", "off", "refsb"), default="allbank")
parser.add_argument("--timing-preset", choices=("DDR5_4800AN", "DDR5_4800B"), default="DDR5_4800AN")
parser.add_argument("--expect-roi", action="store_true", help="reset at WORKBEGIN and stop at WORKEND")
parser.add_argument("workload_args", nargs=argparse.REMAINDER)
args = parser.parse_args()

root = args.ramulator_root.resolve()
binary = args.binary.resolve()
if not (root / "python" / "ramulator").is_dir():
    parser.error(f"Not a Ramulator source directory: {root}")
if not binary.is_file():
    parser.error(f"Workload binary not found: {binary}")
sys.path.insert(0, str(root / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import m5
import m5.ticks
import ramulator
from gem5.components.boards.simple_board import SimpleBoard
from cache_controls import make_cache_hierarchy
from gem5.components.processors.cpu_types import CPUTypes
from gem5.components.processors.simple_processor import SimpleProcessor
from gem5.isas import ISA
from gem5.resources.resource import BinaryResource
from gem5.simulate.simulator import Simulator
from gem5.simulate.exit_event import ExitEvent

out = Path(m5.options.outdir).resolve()
out.mkdir(parents=True, exist_ok=True)
plugins = [
    ramulator.controller_plugin.CommandCounter(
        commands_to_count=["ACT", "RD", "WR", "PREpb", "PREab", "PREsb", "REFab", "REFsb"],
        path=str(out / "command_counts.csv"),
    )
]
plugins.append(ramulator.controller_plugin.CmdTraceRecorder(path=str(out / "commands.csv")))

dram = ramulator.dram.DDR5(
    org_preset="DDR5_16Gb_x8", timing_preset=args.timing_preset, rank=1,
)
if args.refresh == "allbank":
    refresh = ramulator.refresh_manager.AllBank()
elif args.refresh == "off":
    refresh = ramulator.refresh_manager.NoRefresh()
else:
    if not hasattr(ramulator.refresh_manager, "DDR5SameBank"):
        parser.error("DDR5SameBank is not installed: apply the supplied REFsb update and rebuild Ramulator")
    refresh = ramulator.refresh_manager.DDR5SameBank()
ctrl = ramulator.controller.GenericDDR(
    dram=dram,
    scheduler=ramulator.scheduler.FRFCFS(),
    refresh_manager=refresh,
    row_policy=ramulator.row_policy.Open(),
    addr_mapper=ramulator.addr_mapper.RoBaRaCoCh(),
    controller_plugins=plugins,
)
mem_sys = ramulator.memory_system.GenericDRAM(
    # The gem5 wrapper schedules memory ticks using DRAM tCK.
    # The standalone frontend/memory clock_ratio loop is not used here.
    clock_ratio=1,
    controllers=[ctrl],
    channel_mapper=ramulator.channel_mapper.CacheLineInterleave(),
)
# 16Gb x8 dies on a 32-bit-wide, one-rank channel model have 8 GiB capacity.
memory = ramulator.gem5.Memory(mem_sys, size="8GiB")
cache = make_cache_hierarchy(
    args.cache, l1d_prefetch=args.l1d_prefetch == "on", l2_prefetch=args.l2_prefetch == "on",
)
board = SimpleBoard(
    clk_freq="3GHz",
    processor=SimpleProcessor(
        cpu_type=CPUTypes.TIMING if args.cpu == "timing" else CPUTypes.O3,
        isa=ISA.X86,
        num_cores=1,
    ),
    memory=memory,
    cache_hierarchy=cache,
)
workload_args = args.workload_args
if workload_args[:1] == ["--"]:
    workload_args = workload_args[1:]
board.set_se_binary_workload(
    binary=BinaryResource(local_path=str(binary)),
    arguments=workload_args,
)
print(f"Workload: {binary}, args={workload_args}")
print(f"CPU={args.cpu}, cache={args.cache}, refresh={args.refresh}")
print(f"Prefetch: L1D={args.l1d_prefetch if args.cache != 'none' else 'N/A'}, "
      f"L2={args.l2_prefetch if args.cache == 'l1l2' else 'N/A'}; L1I keeps the stock setting")
from energy_common import metadata_from_dram, write_json, sha256
metadata = metadata_from_dram(dram, refresh=args.refresh, cpu=args.cpu, root=root)
metadata.update(timing_preset=args.timing_preset, cache=args.cache,
    l1d_prefetch=args.l1d_prefetch, l2_prefetch=args.l2_prefetch,
    workload_binary=str(binary), workload_args=workload_args,
    note="SE timing mode from tick zero; no checkpoint, CPU switching or fast-forward")
if (root / "libramulator.so").is_file():
    metadata["ramulator_library_sha256"] = sha256(root / "libramulator.so")
write_json(out / "energy_run.json", metadata)
roi = {}
def roi_begin():
    while True:
        if int(m5.ticks.fromSeconds(1.0)) != 10**12:
            raise RuntimeError("Energy trace alignment requires gem5's 1 ps tick frequency")
        if "begin_tick" in roi:
            raise RuntimeError("This config expects one ROI per simulation")
        roi["begin_tick"] = int(m5.curTick())
        m5.stats.reset()
        print(f"ROI begins at gem5 tick {roi['begin_tick']}")
        yield False

def roi_end():
    while True:
        if "begin_tick" not in roi:
            raise RuntimeError("WORKEND occurred before WORKBEGIN")
        roi["end_tick"] = int(m5.curTick())
        roi["ticks"] = roi["end_tick"] - roi["begin_tick"]
        roi["seconds"] = roi["ticks"] / 1e12
        m5.stats.dump()
        (out / "roi.json").write_text(json.dumps(roi, indent=2) + "\n")
        print(f"ROI ends at gem5 tick {roi['end_tick']}; stopping before output/file cleanup")
        yield True

handlers = {ExitEvent.WORKBEGIN: roi_begin(), ExitEvent.WORKEND: roi_end()}
Simulator(board=board, on_exit_event=handlers).run()
if args.expect_roi and "end_tick" not in roi:
    raise RuntimeError("Expected an ROI, but none completed: build WITH_M5=1 and pass workload --roi")
print(f"Output directory: {out}")
if not roi:
    print("Whole-program run: initialization and output are included.")

if "end_tick" in roi:
    metadata["completed"] = True
    metadata["roi"] = roi
    write_json(out / "energy_run.json", metadata)
print("Full trace is flushed by the Ramulator exit callback; run energy analysis after gem5 exits.")
