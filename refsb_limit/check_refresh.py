#!/usr/bin/env python3
"""Validate issued REFsb commands and count them inside the decode ROI."""

import argparse
import csv
import json
from pathlib import Path


def verify_trace(path, refi, rfc, max_gap_slots, begin_tick, end_tick, tck_ps, policy):
    counts = [0] * 4
    last_clock = [None] * 4
    last_slot = [None] * 4
    max_time = 0
    max_ordinal_gap = 0
    latest_lag = 0
    issued = 0
    seen = set()

    def due(ordinal):
        return (ordinal * refi + 7) // 8

    previous_clock = 0
    with path.open(newline="") as file:
        rows = csv.reader(file)
        header = [value.strip().lower() for value in next(rows)]
        clock_col, command_col, ba_col = map(header.index, ("clock", "command", "bank"))
        for row in rows:
            clock = int(row[clock_col])
            if row[command_col] == "REFab":
                raise ValueError("Found REFab in REFsb run")
            if row[command_col] != "REFsb":
                continue

            issued += 1
            ba = int(row[ba_col])
            if not 0 <= ba < 4 or ba in seen:
                raise ValueError(f"Invalid BA coverage at REFsb {issued}")
            if policy == "rr" and ba != (issued - 1) % 4:
                raise ValueError(f"REFsb {issued} violates RR order")
            if clock < due(issued) or clock >= due(issued + 1):
                raise ValueError(f"REFsb {issued} issued outside its nominal slot")
            latest_lag = max(latest_lag, clock - due(issued))
            if previous_clock and clock - previous_clock < rfc:
                raise ValueError(f"REFsb {issued} violates tRFCsb")
            previous_clock = clock
            if last_slot[ba] is not None:
                gap = issued - last_slot[ba]
                if gap > max_gap_slots:
                    raise ValueError(f"BA{ba} gap {gap} exceeds {max_gap_slots} slots")
                max_ordinal_gap = max(max_ordinal_gap, gap)
                max_time = max(max_time, clock - last_clock[ba])
            last_slot[ba] = issued
            last_clock[ba] = clock
            seen.add(ba)
            if len(seen) == 4:
                seen.clear()
            tick = (clock - 1) * tck_ps
            if begin_tick <= tick < end_tick:
                counts[ba] += 1

    if not issued or (due(issued + 2) - 1) * tck_ps < end_tick:
        raise ValueError("Missing REFsb command before the end of an elapsed slot")
    return {"policy": policy, "refsb_per_ba_in_decode": counts, "refsb_in_decode": sum(counts),
            "max_observed_refsb_gap_slots": max_ordinal_gap,
            "max_observed_refsb_gap_ns": max_time * tck_ps / 1000,
            "max_issue_lag_ns": latest_lag * tck_ps / 1000, "total_refsb_issued": issued}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path, help="gem5 result directory containing energy_run.json")
    args = parser.parse_args()
    meta = json.loads((args.run / "energy_run.json").read_text())
    timing = meta["timing"]
    roi = meta["roi"]
    policy = meta["refsb_policy"]
    result = verify_trace(args.run / "commands.csv.ch0", timing["nREFI"], timing["nRFCsb"],
                          4 if policy == "rr" else meta["refsb_max_gap_slots"],
                          roi["begin_tick"], roi["end_tick"], timing["tCK_ps"], policy)
    contents = json.dumps(result, indent=2) + "\n"
    (args.run / "refresh_validation.json").write_text(contents)
    print(contents, end="")


if __name__ == "__main__":
    main()
