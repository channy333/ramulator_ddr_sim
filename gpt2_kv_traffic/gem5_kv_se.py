"""GPT-2 KV-cache decode with the same O3 DDR5 configuration as phase profiling."""

import argparse
import json
from pathlib import Path
import struct
import sys

import m5
import m5.debug
import m5.ticks
import m5.trace

from gem5.components.boards.simple_board import SimpleBoard
from gem5.components.processors.cpu_types import CPUTypes
from gem5.components.processors.simple_processor import SimpleProcessor
from gem5.isas import ISA
from gem5.resources.resource import BinaryResource
from gem5.simulate.exit_event import ExitEvent
from gem5.simulate.simulator import Simulator


p = argparse.ArgumentParser(description=__doc__)
for name in ("root", "cache-kit", "binary", "model", "tokens"):
    p.add_argument(f"--{name}", type=Path, required=True)
p.add_argument("--decode-steps", type=int, required=True)
p.add_argument("--prefetch", choices=("none", "l1", "l2", "both"), default="l1")
p.add_argument("--refresh", choices=("allbank", "refsb", "off"), default="allbank")
p.add_argument("--refresh-probe", action="store_true", help="Record issued decode requests and REFsb")
p.add_argument("--refsb-policy", choices=("rr", "queue", "history", "hybrid"), default="rr")
p.add_argument("--refsb-max-gap", type=int, choices=range(4, 8), default=5)
p.add_argument("--energy-trace", action="store_true", help="Write DRAMPower metadata for the decode ROI")
args = p.parse_args()

sys.path[:0] = [str(args.root / "python"), str(args.cache_kit)]
import ramulator
from cache_controls import make_cache_hierarchy

out = Path(m5.options.outdir).resolve()
out.mkdir(parents=True, exist_ok=True)
if args.decode_steps < 1:
    p.error("A positive decode step count is required")
if args.refresh_probe and args.refresh != "refsb":
    p.error("--refresh-probe requires --refresh refsb")

if args.refsb_policy != "rr" and (args.refresh != "refsb" or args.refresh_probe):
    p.error("Adaptive REFsb requires --refresh refsb with the full command trace")
if args.energy_trace and args.refresh_probe:
    p.error("--energy-trace uses the full command trace")

dram = ramulator.dram.DDR5(org_preset="DDR5_16Gb_x8", timing_preset="DDR5_4800AN", rank=1)
org, timing = dram.resolve()
refresh_class = {"allbank": "AllBank", "refsb": "DDR5SameBank", "off": "NoRefresh"}[args.refresh]
if not hasattr(ramulator.refresh_manager, refresh_class):
    p.error(f"The installed Ramulator does not provide {refresh_class}")
if args.refresh_probe:
    from ramulator.components import Component
    from ramulator.param import Param

    class KVRefreshTrace(Component):
        impl = "KVRefreshTrace"
        path = Param(str, required=True)

    plugins = [KVRefreshTrace(path=str(out / "kv_refresh.bin"))]
else:
    plugins = [ramulator.controller_plugin.CmdTraceRecorder(path=str(out / "commands.csv"))]

refresh_manager = getattr(ramulator.refresh_manager, refresh_class)
refresh = (refresh_manager(policy=args.refsb_policy, max_gap_slots=args.refsb_max_gap)
           if args.refsb_policy != "rr" else refresh_manager())
controller = ramulator.controller.GenericDDR(
    dram=dram,
    scheduler=ramulator.scheduler.FRFCFS(),
    refresh_manager=refresh,
    row_policy=ramulator.row_policy.Open(),
    addr_mapper=ramulator.addr_mapper.RoBaRaCoCh(),
    controller_plugins=plugins,
)
memory = ramulator.gem5.Memory(
    ramulator.memory_system.GenericDRAM(
        clock_ratio=1, controllers=[controller],
        channel_mapper=ramulator.channel_mapper.CacheLineInterleave(),
    ),
    size="8GiB",
)
board = SimpleBoard(
    clk_freq="3GHz", processor=SimpleProcessor(cpu_type=CPUTypes.O3, isa=ISA.X86, num_cores=1),
    memory=memory,
    cache_hierarchy=make_cache_hierarchy(
        "l1l2", l1d_prefetch=args.prefetch in ("l1", "both"),
        l2_prefetch=args.prefetch in ("l2", "both"),
    ),
)
board.set_se_binary_workload(
    binary=BinaryResource(local_path=str(args.binary)),
    exit_on_work_items=True,
    arguments=["--model", str(args.model), "--tokens", str(args.tokens), "--roi",
               "--decode-steps", str(args.decode_steps), "--kv-layout", str(out / "kv_layout.json")],
)

starts = []
end_tick = None
tlb = m5.debug.flags["TLB"]


def work_begin():
    while True:
        index = len(starts)
        tick = int(m5.curTick())
        if index >= 2 + args.decode_steps or (starts and tick <= starts[-1]):
            raise RuntimeError("Unexpected GPT-2 KV work markers")
        starts.append(tick)
        if index == 0:
            if int(m5.ticks.fromSeconds(1.0)) != 10**12:
                raise RuntimeError("The traffic analyzer requires a 1 ps gem5 tick")
            tlb.enable()
            m5.trace.enable()
        elif index == 1:
            tlb.disable()
            print(f"Prefill begins at tick {tick}", flush=True)
        elif index == 2:
            m5.stats.reset()
            print(f"Decode ROI begins at tick {tick}", flush=True)
        yield False


def work_end():
    global end_tick
    tick = int(m5.curTick())
    if len(starts) != 2 + args.decode_steps or tick <= starts[-1]:
        raise RuntimeError("Missing or invalid decode markers")
    end_tick = tick
    m5.stats.dump()
    print(f"Decode ROI ends at tick {tick}", flush=True)
    yield True


tlb.disable()
Simulator(board=board, on_exit_event={ExitEvent.WORKBEGIN: work_begin(), ExitEvent.WORKEND: work_end()}).run()
if end_tick is None:
    raise RuntimeError("Workload exited before completing decode")
metadata = {
    "schema_version": 1, "cpu": "o3", "prefetch": args.prefetch, "refresh": args.refresh,
    "refsb_policy": args.refsb_policy, "refsb_max_gap_slots": args.refsb_max_gap,
    "timing_preset": "DDR5_4800AN", "tck_ps": timing["tCK_ps"], "org": org,
    "dram_prefetch": dram.internal_prefetch_size,
    "address_mapper": "RoBaRaCoCh", "channel_mapper": "CacheLineInterleave",
    "channel_count": 1, "clock_origin": 1, "first_tick_ps": 0,
    "prompt_tokens": len(args.tokens.read_text().split()), "prefill_begin_tick": starts[1],
    "decode_begin_ticks": starts[2:], "decode_end_tick": end_tick,
}
if args.refresh_probe:
    with args.model.open("rb") as checkpoint:
        magic = checkpoint.read(8)
        header = checkpoint.read(32)
    if magic != b"G2CPU001" or len(header) != 32:
        raise RuntimeError("Invalid GPT-2 checkpoint header for KV address classification")
    _, _, _, dim, layers, heads, _, _ = struct.unpack("<8I", header)
    metadata["refresh_probe"] = {
        "dim": dim, "layers": layers, "heads": heads, "nRFCsb": timing["nRFCsb"],
        "nREFI": timing["nREFI"],
    }
(out / "kv_run.json").write_text(json.dumps(metadata, indent=2, allow_nan=False) + "\n")
if args.energy_trace:
    from energy_common import metadata_from_dram, write_json

    begin_tick = starts[2]
    roi = {"begin_tick": begin_tick, "end_tick": end_tick,
           "ticks": end_tick - begin_tick, "seconds": (end_tick - begin_tick) / 1e12}
    energy_meta = metadata_from_dram(dram, refresh=args.refresh, cpu="o3", root=args.root)
    energy_meta.update(completed=True, roi=roi, timing_preset="DDR5_4800AN",
                       refsb_policy=args.refsb_policy, refsb_max_gap_slots=args.refsb_max_gap)
    write_json(out / "roi.json", roi)
    write_json(out / "energy_run.json", energy_meta)
