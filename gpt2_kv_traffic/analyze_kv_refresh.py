#!/usr/bin/env python3
"""Count observed REFsb overlap and screen alternate banks on a fixed trace."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass, field
import json
from pathlib import Path
from struct import Struct

from analyze_traffic import geometry, physical_kv_page_bases


HEADER = Struct("<8s4Q")
RECORD = Struct("<3Q")
RD, WR, REF, REOPEN, END = range(5)
BA_COUNT = 4


def records(trace):
    with trace.open("rb") as file:
        file.seek(HEADER.size)
        for chunk in iter(lambda: file.read(RECORD.size * 16384), b""):
            if len(chunk) % RECORD.size:
                raise ValueError("Truncated probe record")
            for clock, aux, payload in RECORD.iter_unpack(chunk):
                yield clock, aux, payload & 63, payload & ~63


@dataclass
class RefreshWindow:
    start: int
    end: int
    ordinal: int
    ba: int
    total: list[int] = field(default_factory=lambda: [0] * BA_COUNT)
    kv: list[int] = field(default_factory=lambda: [0] * BA_COUNT)
    placed_total: list[int] = field(default_factory=lambda: [0] * BA_COUNT)
    placed_kv: list[int] = field(default_factory=lambda: [0] * BA_COUNT)


def read_windows(trace, begin, rfc, refi):
    windows = []
    end = None
    last_clock = 0
    for clock, aux, kind, payload in records(trace):
        if end is not None or clock < last_clock:
            raise ValueError("Probe clocks are out of order or data follows END")
        last_clock = clock
        if kind == END:
            end = clock
        elif kind == REF:
            ba = payload >> 6
            due = (aux * refi + 2 * BA_COUNT - 1) // (2 * BA_COUNT)
            if (not aux or ba != (aux - 1) % BA_COUNT or clock < due
                    or (windows and (aux != windows[-1].ordinal + 1 or clock < windows[-1].end))):
                raise ValueError("REF trace differs from DDR5SameBank round-robin or overlaps")
            windows.append(RefreshWindow(clock, clock + rfc, aux, ba))
        elif kind not in (RD, WR, REOPEN) or clock < begin:
            raise ValueError("Unknown event or access before the decode trace")
    if end is None or end <= begin:
        raise ValueError("Trace lacks a valid finalization marker")
    return windows, end


def percentile(hist, numerator, denominator):
    count = sum(hist.values())
    if not count:
        return None
    target = (numerator * count + denominator - 1) // denominator
    for value, frequency in sorted(hist.items()):
        target -= frequency
        if target <= 0:
            return value


def best_alternate(window, total, kv):
    # On this fixed round-robin prefix, earlier BA values were already issued.
    candidates = [ba for ba in range(window.ba + 1, BA_COUNT)
                  if kv[ba] < kv[window.ba] and total[ba] <= total[window.ba]]
    return min(candidates, key=lambda ba: (kv[ba], total[ba], ba), default=None)


def analyze_probe(directory):
    meta = json.loads((directory / "kv_run.json").read_text())
    layout = json.loads((directory / "kv_layout.json").read_text())
    if meta["schema_version"] != 1 or meta["refresh"] != "refsb":
        raise ValueError("The probe requires the existing REFsb baseline")
    geometry(meta)  # Scope the PA -> BA rule to exactly this mapper and DDR5 geometry.
    shape = meta["refresh_probe"]
    layers, heads, dim = (shape[k] for k in ("layers", "heads", "dim"))
    capacity = meta["prompt_tokens"] + len(meta["decode_begin_ticks"])
    if min(layers, heads, dim, capacity) <= 0 or dim % heads:
        raise ValueError("Invalid GPT-2 KV dimensions")
    head_bytes = capacity * (dim // heads) * 4
    if head_bytes * layers * heads != layout["logical_plane_bytes"]:
        raise ValueError("Unexpected GPT-2 KV layout")
    with (directory / "kv_tlb.log").open() as tlb:
        bases = physical_kv_page_bases(layout, tlb)

    page = layout["page_bytes"]
    key, value = layout["key_vaddr"], layout["value_vaddr"]
    plane_bytes = layout["logical_plane_bytes"]
    trace = directory / "kv_refresh.bin.ch0"
    with trace.open("rb") as file:
        raw = file.read(HEADER.size)
    if len(raw) != HEADER.size:
        raise ValueError("Missing binary probe header")
    magic, begin, rfc, refi, tck = HEADER.unpack(raw)
    if magic != b"KVREF001" or (rfc, refi, tck) != (shape["nRFCsb"], shape["nREFI"], meta["tck_ps"]):
        raise ValueError("Probe magic or timing differs from run metadata")
    windows, end = read_windows(trace, begin, rfc, refi)
    if (abs(begin - (meta["decode_begin_ticks"][0] // tck + 1)) > 1
            or abs(end - (meta["decode_end_tick"] // tck + 1)) > 1):
        raise ValueError("Trace reset/finalization do not match the gem5 decode ROI")

    ends = [window.end for window in windows]
    starts = [window.start for window in windows]
    totals = Counter()
    latencies = Counter()
    per_head = defaultdict(Counter)
    with (directory / "kv_reads.csv").open("w", newline="") as reads_file:
        read_writer = csv.writer(reads_file)
        read_writer.writerow(["layer", "head", "plane", "ba", "physical_line", "arrival_cycle",
                               "rd_issue_cycle", "first_refsb_cycle", "first_ready_cycle",
                               "overlap_cycles"])
        for clock, arrive, kind, addr in records(trace):
            if kind == REF or kind == END:
                continue
            if addr >= 8 * 1024**3 or arrive > clock:
                raise ValueError("Unexpected physical address or queue timestamp")
            if kind == REOPEN:
                totals["same_row_reopens_after_refresh"] += 1
                continue
            # 64 B column burst * 64 columns * 8 bank groups.
            ba = (addr // (64 * 64 * 8)) % BA_COUNT
            va_base = bases.get(addr // page)
            mapped_ba = ba
            is_kv = False
            if va_base is not None:
                va = va_base + addr % page
                offset = va - (key if va < value else value)
                if 0 <= offset < plane_bytes:
                    is_kv = True
                    layer, head = divmod(offset // head_bytes, heads)
                    mapped_ba = head * BA_COUNT // heads
                    group = per_head[layer, head, "K" if va < value else "V", ba]
                    group["reads" if kind == RD else "writes"] += 1
            totals["dram_reads" if kind == RD else "dram_writes"] += 1
            if is_kv:
                totals["kv_reads" if kind == RD else "kv_writes"] += 1

            overlap = 0
            first_hit = None
            queue_begin = max(arrive, begin)
            first = bisect_right(ends, queue_begin)
            last = bisect_right(starts, clock, lo=first)
            for j in range(first, last):
                window = windows[j]
                window.total[ba] += 1
                window.placed_total[mapped_ba] += 1
                if is_kv and kind == RD:
                    window.kv[ba] += 1
                    window.placed_kv[mapped_ba] += 1
                    if ba == window.ba:
                        cycles = min(clock, window.end) - max(queue_begin, window.start)
                        if cycles > 0:
                            overlap += cycles
                            if first_hit is None:
                                first_hit = window
            if is_kv and kind == RD:
                latencies[clock - arrive] += 1
                group["queue_cycles"] += clock - arrive
                group["refsb_overlap_cycles"] += overlap
                if overlap:
                    totals["kv_reads_with_refsb_overlap"] += 1
                    totals["kv_queue_overlap_cycles"] += overlap
                    group["reads_with_refsb_overlap"] += 1
                read_writer.writerow([layer, head, "K" if va < value else "V", ba, hex(addr),
                                      arrive, clock, first_hit.start if first_hit else None,
                                      first_hit.end if first_hit else None, overlap])

    with (directory / "kv_head_reads.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        columns = ["reads", "writes", "queue_cycles", "reads_with_refsb_overlap", "refsb_overlap_cycles"]
        writer.writerow(["layer", "head", "plane", "ba", *columns])
        for (layer, head, plane, ba), counts in sorted(per_head.items()):
            writer.writerow([layer, head, plane, ba, *(counts[k] for k in columns)])

    report = {
        "kv_reads": totals["kv_reads"],
        "kv_writes": totals["kv_writes"],
        "dram_reads": totals["dram_reads"],
        "dram_writes": totals["dram_writes"],
        "kv_reads_with_refsb_overlap": totals["kv_reads_with_refsb_overlap"],
        "kv_read_overlap_pct": (100 * totals["kv_reads_with_refsb_overlap"] / totals["kv_reads"]
                                if totals["kv_reads"] else None),
        "kv_queue_overlap_cycles": totals["kv_queue_overlap_cycles"],
        "kv_queue_p50_cycles": percentile(latencies, 50, 100),
        "kv_queue_p95_cycles": percentile(latencies, 95, 100),
        "same_row_reopens_after_refresh": totals["same_row_reopens_after_refresh"],
        "tck_ps": tck,
        "decode_steps": len(meta["decode_begin_ticks"]),
        "head_boundaries_cacheline_aligned": head_bytes % 64 == 0,
        "nRFCsb": rfc,
        "refsb_in_roi": sum(begin <= window.start < end for window in windows),
        "fully_observed_refsb_windows": 0,
        "observed_windows_with_kv_on_target": 0,
        "observed_local_alternates": 0,
        "hypothetical_windows_with_kv_on_target": 0,
        "hypothetical_local_alternates": 0,
    }
    with (directory / "refsb_windows.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        keys = ["observed_total", "observed_kv_reads", "hypothetical_total", "hypothetical_kv_reads"]
        writer.writerow(["ordinal", "due_cycle", "issue_cycle", "ready_cycle", "target_ba",
                         *(f"{key}_ba{ba}" for key in keys for ba in range(BA_COUNT)),
                         "observed_alternate_ba", "hypothetical_alternate_ba"])
        for window in windows:
            if window.start < begin or window.end > end:
                continue
            observed = best_alternate(window, window.total, window.kv)
            placed = best_alternate(window, window.placed_total, window.placed_kv)
            report["fully_observed_refsb_windows"] += 1
            report["observed_windows_with_kv_on_target"] += window.kv[window.ba] > 0
            report["observed_local_alternates"] += observed is not None
            report["hypothetical_windows_with_kv_on_target"] += window.placed_kv[window.ba] > 0
            report["hypothetical_local_alternates"] += placed is not None
            due = (window.ordinal * refi + 2 * BA_COUNT - 1) // (2 * BA_COUNT)
            writer.writerow([window.ordinal, due, window.start, window.end, window.ba,
                             *window.total, *window.kv, *window.placed_total, *window.placed_kv,
                             observed, placed])
    (directory / "kv_refresh_probe.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result_directory", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(analyze_probe(args.result_directory), indent=2))
    except (OSError, KeyError, ValueError) as error:
        parser.exit(1, f"KV refresh probe failed: {error}\n")
