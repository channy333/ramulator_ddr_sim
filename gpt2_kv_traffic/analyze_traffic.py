#!/usr/bin/env python3
"""Classify issued DDR5 column commands using gem5 KV page translations."""

import argparse
import csv
import json
from pathlib import Path
import re


TRANSLATION = re.compile(r"\bTranslated(?: \(functional\))? (0x[0-9a-fA-F]+|0) -> (0x[0-9a-fA-F]+|0)\.")
READ = ("RD", "RDA")
WRITE = ("WR", "WRA")
COUNTERS = ("rd", "k_rd", "v_rd", "wr", "kv_wr")


def physical_kv_page_bases(layout, trace):
    page = layout["page_bytes"]
    span = layout["plane_bytes"]
    logical = layout["logical_plane_bytes"]
    k_start, v_start = layout["key_vaddr"], layout["value_vaddr"]
    if page != 4096 or k_start <= 0 or k_start % page or v_start != k_start + span:
        raise ValueError("Unsupported KV allocation layout")
    if logical <= 0 or span != ((logical + page - 1) // page) * page:
        raise ValueError("Invalid KV allocation size")
    mappings = {}
    for line in trace:
        match = TRANSLATION.search(line)
        if not match:
            continue
        va, pa = (int(value, 16) for value in match.groups())
        if not k_start <= va < v_start + span:
            continue
        vpn, offset = divmod(va, page)
        ppn, physical_offset = divmod(pa, page)
        if physical_offset != offset or mappings.setdefault(vpn, ppn) != ppn:
            raise ValueError("Conflicting gem5 page translations for KV")
    expected = 2 * span // page
    if len(mappings) != expected or len(set(mappings.values())) != expected:
        raise ValueError(f"KV mapping incomplete or aliased: {len(mappings)}/{expected} pages. "
                         "Check kv_tlb.log and use the gem5.opt launch command.")
    return {ppn: vpn * page for vpn, ppn in mappings.items()}


def physical_kv_pages(layout, trace):
    bases = physical_kv_page_bases(layout, trace)
    return {ppn: "k" if va < layout["value_vaddr"] else "v" for ppn, va in bases.items()}


def decode_address(fields, sizes, transaction_bytes):
    """Invert one-channel RoBaRaCoCh. Fields are Column, Rank, BG, Bank, Row."""
    line = 0
    for value, size in zip(reversed(fields), reversed(sizes)):
        if not 0 <= value < size:
            raise ValueError(f"Invalid DDR5 column-command address: {fields}")
        line = line * size + value
    return line * transaction_bytes


def geometry(meta):
    if (meta["address_mapper"], meta["channel_mapper"], meta["channel_count"],
            meta["clock_origin"], meta["first_tick_ps"]) != (
            "RoBaRaCoCh", "CacheLineInterleave", 1, 1, 0):
        raise ValueError("Unsupported mapper or timing origin")
    org = meta["org"]
    internal_prefetch = meta["dram_prefetch"]
    sizes = (org["column"] // internal_prefetch, org["rank"], org["bankgroup"], org["bank"], org["row"])
    tx_bytes = internal_prefetch * org["channel_width"] // 8
    if sizes != (64, 1, 8, 4, 65536) or internal_prefetch != 16 or tx_bytes != 64:
        raise ValueError("Unsupported DDR5 geometry; expected one 8 GiB DDR5 x8 channel")
    if meta["tck_ps"] != 416:
        raise ValueError("Unsupported DDR5 tCK")
    return sizes, tx_bytes


def read_csv_trace(trace):
    rows = csv.reader(trace)
    header = next(rows, [])
    names = [name.strip().lower().replace("_", "") for name in header]
    expect = ("clock", "command", "channel", "column", "rank", "bankgroup", "bank", "row")
    if not set(expect).issubset(names) or len(names) != len(set(names)):
        raise ValueError(f"Unsupported CmdTraceRecorder header: {header}")
    clk, cmd, ch, *fields = (names.index(name) for name in expect)
    prev = 0
    for row in rows:
        if not row:
            continue
        if len(row) != len(header):
            raise ValueError("Malformed command trace row")
        clock = int(row[clk])
        if clock < 1 or clock < prev:
            raise ValueError("DRAM command clocks must be positive and nondecreasing")
        prev = clock
        if row[cmd] in READ + WRITE:
            if int(row[ch]) != 0:
                raise ValueError("Expected one DDR5 channel")
            yield clock, row[cmd], tuple(int(row[index]) for index in fields)


def add_counts(counts, command, owner):
    if command in READ:
        counts["rd"] += 1
        if owner:
            counts[owner + "_rd"] += 1
    else:
        counts["wr"] += 1
        if owner:
            counts["kv_wr"] += 1


def metrics(counts, ticks, tx_bytes):
    kv_reads = counts["k_rd"] + counts["v_rd"]
    read_count = counts["rd"]
    return {
        "duration_ms": ticks / 1e9,
        "dram_read_bytes": read_count * tx_bytes,
        "kv_read_bytes": kv_reads * tx_bytes,
        "key_read_bytes": counts["k_rd"] * tx_bytes,
        "value_read_bytes": counts["v_rd"] * tx_bytes,
        "kv_share_of_dram_reads_pct": 100 * kv_reads / read_count if read_count else None,
        "dram_write_bytes": counts["wr"] * tx_bytes,
        "kv_write_bytes": counts["kv_wr"] * tx_bytes,
    }


def write_rows(path, rows):
    with path.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def analyze(directory):
    meta = json.loads((directory / "kv_run.json").read_text())
    layout = json.loads((directory / "kv_layout.json").read_text())
    if meta["schema_version"] != 1:
        raise ValueError("Unsupported KV traffic schema")
    sizes, tx_bytes = geometry(meta)
    with (directory / "kv_tlb.log").open() as trace:
        pages = physical_kv_pages(layout, trace)
    page_bytes = layout["page_bytes"]
    if any(ppn < 0 or (ppn+1) * page_bytes > 8 * 1024**3 for ppn in pages):
        raise ValueError("A mapped KV page is outside the modeled DDR5 address range")

    starts = meta["decode_begin_ticks"]
    end = meta["decode_end_tick"]
    prefill_start = meta["prefill_begin_tick"]
    if not starts or any(a >= b for a, b in zip([prefill_start, *starts], [*starts, end])):
        raise ValueError("Invalid prefill or decode window")
    stops = starts[1:] + [end]
    prefill = dict.fromkeys(COUNTERS, 0)
    steps = [dict.fromkeys(COUNTERS, 0) for _ in starts]
    step = 0
    with (directory / "commands.csv.ch0").open(newline="") as trace:
        for clock, command, fields in read_csv_trace(trace):
            tick = (clock-1) * meta["tck_ps"]
            if tick >= end:
                break
            if tick < prefill_start:
                continue
            address = decode_address(fields, sizes, tx_bytes)
            owner = pages.get(address // page_bytes)
            if tick < starts[0]:
                add_counts(prefill, command, owner)
            else:
                while tick >= stops[step]:
                    step += 1
                add_counts(steps[step], command, owner)

    prompt = meta["prompt_tokens"]
    step_rows = [
        {"decode_step": i, "context_tokens": prompt+i,
         **metrics(counts, stop-start, tx_bytes)}
        for i, (counts, start, stop) in enumerate(zip(steps, starts, stops), 1)
    ]
    totals = {key: sum(step[key] for step in steps) for key in COUNTERS}
    decode = metrics(totals, end - starts[0], tx_bytes)
    summary = {
        "prompt_tokens": prompt, "decode_steps": len(starts), "cpu": meta["cpu"],
        "prefetch": meta["prefetch"], "refresh": meta["refresh"],
        "mean_decode_ms_per_step": decode["duration_ms"] / len(starts),
        **decode,
    }
    report = {
        "decode": summary, "prefill": metrics(prefill, starts[0]-prefill_start, tx_bytes),
        "kv_pages_mapped": len(pages), "kv_capacity_bytes": 2*layout["logical_plane_bytes"],
        "bytes_per_dram_command": tx_bytes,
        "accounting": "Classified DDR5 RD/RDA and WR/WRA bursts by physical page at command issue. "
                      "Includes prefetch fills and any phase-boundary requests whose command issues in the window.",
    }
    (directory / "kv_traffic.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    write_rows(directory / "decode_steps.csv", step_rows)
    return summary


def format_summary(row):
    share = row["kv_share_of_dram_reads_pct"]
    pct = f"{share:.3f}%" if share is not None else "N/A (zero DRAM reads)"
    return (f"Prompt {row['prompt_tokens']}, {row['decode_steps']} decode steps: "
            f"KV {row['kv_read_bytes']:,} / {row['dram_read_bytes']:,} DRAM read bytes ({pct}); "
            f"{row['mean_decode_ms_per_step']:.6f} ms/step")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result_directory", type=Path)
    args = parser.parse_args()
    try:
        print(format_summary(analyze(args.result_directory)))
    except (OSError, KeyError, ValueError) as error:
        parser.exit(1, f"KV traffic analysis failed: {error}\n")
