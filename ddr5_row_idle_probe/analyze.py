#!/usr/bin/env python3
"""Measure unused open-row tails in existing DDR5 energy command traces.

Python standard library only. This is an observation tool, not a new policy,
queue-idleness detector, timing simulator, or energy-saving measurement.
"""
import argparse
from collections import Counter
import csv
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
import hashlib
import heapq
import json
from pathlib import Path
import tempfile

VERSION = "1.0.0"
COMMANDS = {"ACT", "RD", "WR", "RDA", "WRA", "PREpb", "PREab", "PREsb", "REFab", "REFsb"}
REQUIRED_COLUMNS = {"clock", "command", "Channel", "Rank", "BankGroup", "Bank", "Row", "Column", "type", "source"}
REFRESH_KINDS = ("refresh_ab", "refresh_sb")
KINDS = (*REFRESH_KINDS, "other_precharge", "auto_precharge", "unmatched_scoped_precharge", "roi_end_open")
EVENT_FIELDS = ["kind", "bankgroup", "bank", "row", "act_cycle", "last_access_cycle",
                "last_access_command", "accesses", "reads", "writes", "pre_command",
                "pre_type", "close_cycle", "refresh_cycle", "full_tail_cycles",
                "roi_tail_cycles", "bank_local_pre_ready_cycle", "eligible_tail_cycles",
                "full_tail_ns", "roi_tail_ns", "eligible_tail_ns", "left_clipped_at_roi"]


def dump_json(path, obj):
    path.write_text(json.dumps(obj, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def overlap(start, end, begin, finish):
    return max(0, min(end, finish) - max(start, begin))


def integer(value, label, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")
    return value


def cycles_for_ns(ns, tck_ps):
    return int((Decimal(str(ns)) * 1000 / tck_ps).to_integral_value(rounding=ROUND_CEILING))


def load_run(directory):
    meta_path, roi_path = directory / "energy_run.json", directory / "roi.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    roi = json.loads(roi_path.read_text(encoding="utf-8"))
    if meta.get("schema_version") != 1 or meta.get("trace_scope") != "startup_to_workend":
        raise ValueError("Use a full startup-to-WORKEND trace from ddr5_energy; ROI-only traces are unsupported")
    if meta.get("completed") is not True:
        raise ValueError("Run is incomplete: energy_run.json must have completed=true")
    if meta.get("clock_origin") != 1 or meta.get("first_memory_tick_ps") != 0 or meta.get("gem5_tick_ps", 1) != 1:
        raise ValueError("Unsupported clock origin/tick unit; checkpoint and CPU-switch traces are unsupported")
    org, timing = meta["org"], meta["timing"]
    if org.get("rank") != 1 or org.get("bankgroup") != 8 or org.get("bank") != 4:
        raise ValueError("This version supports one rank with 8 bank groups x 4 banks on channel 0")
    for key in ("row", "column"):
        integer(org[key], f"org.{key}", 1)
    for key in ("tCK_ps", "nRAS", "nRCD", "nRTP", "nCWL", "nBL", "nWR", "nRP", "nRFC", "nRFCsb"):
        integer(timing[key], f"timing.{key}", 1)
    if meta.get("refresh") not in ("allbank", "off", "refsb"):
        raise ValueError("Expected fixed allbank/off/refsb refresh mode")
    if not isinstance(meta.get("command_delays"), dict):
        raise ValueError("Missing per-command internal-start delays in energy_run.json")
    for key, value in meta["command_delays"].items():
        integer(value, f"command_delays.{key}")
    begin_tick = integer(roi["begin_tick"], "ROI begin_tick")
    end_tick = integer(roi["end_tick"], "ROI end_tick")
    if end_tick <= begin_tick or roi.get("ticks", end_tick - begin_tick) != end_tick - begin_tick:
        raise ValueError("Invalid ROI tick range/count")
    tck = timing["tCK_ps"]
    begin, end = (begin_tick + tck - 1) // tck, (end_tick + tck - 1) // tck
    if end <= begin:
        raise ValueError("ROI is shorter than one memory cycle")
    if "roi" in meta and any(meta["roi"].get(k) != roi[k] for k in ("begin_tick", "end_tick")):
        raise ValueError("ROI disagrees with energy_run.json")
    return meta, roi, begin, end


@dataclass(slots=True)
class Episode:
    row: int
    act: int
    pre_ready: int
    last: int | None = None
    last_command: str = ""
    reads: int = 0
    writes: int = 0
    auto_pre: int | None = None


class Distribution:
    def __init__(self):
        self.hist = Counter()
        self.total = 0
        self.n = 0

    def add(self, value):
        self.hist[value] += 1
        self.total += value
        self.n += 1

    def quantile(self, fraction):
        target = int((Decimal(str(fraction)) * self.n).to_integral_value(rounding=ROUND_CEILING))
        seen = 0
        for value, count in sorted(self.hist.items()):
            seen += count
            if seen >= target:
                return value
        return None

    def report(self, tck):
        scale = tck / 1000
        out = {"samples": self.n, "sum_cycles": self.total, "sum_ns": self.total * scale,
               "mean_ns": self.total / self.n * scale if self.n else None}
        for name, fraction in (("min", 0), ("p50", .5), ("p90", .9), ("p95", .95), ("p99", .99), ("max", 1)):
            value = self.quantile(fraction) if self.n else None
            out[name + "_ns"] = value * scale if value is not None else None
        return out


class Probe:
    def __init__(self, meta, begin, end, thresholds_ns, event_writer=None):
        self.meta, self.begin, self.end = meta, begin, end
        self.timing, self.org = meta["timing"], meta["org"]
        self.tck = self.timing["tCK_ps"]
        self.banks = [None] * 32
        self.available = [0] * 32
        self.refresh_until = [0] * 32
        # At most one unresolved closure per bank: bounded memory, not per command.
        self.pending = {}
        self.auto_events = []
        self.writer = event_writer
        self.counts = Counter()
        self.commands = Counter()
        self.open_cycles = [0] * 32
        self.samples = {kind: Counter() for kind in KINDS}
        self.distributions = {kind: {key: Distribution() for key in ("full_tail", "roi_tail", "eligible_tail")} for kind in KINDS}
        self.refresh_dist = {key: Distribution() for key in ("full_tail", "roi_tail", "eligible_tail")}
        self.thresholds = [{"timeout_ns": ns, "timeout_cycles": cycles_for_ns(ns, self.tck),
                            "samples_tail_at_least_timeout": 0, "samples_with_positive_opportunity": 0,
                            "opportunity_bank_cycles": 0} for ns in thresholds_ns]
        self.by_bank = [Counter() for _ in range(32)]

    def record(self, record, kind, refresh_cycle=None):
        if record is None:
            return
        record = dict(record, kind=kind, refresh_cycle=refresh_cycle)
        totals = self.samples[kind]
        totals["episodes"] += 1
        bank = record["bankgroup"] * 4 + record["bank"]
        self.by_bank[bank][kind + "_episodes"] += 1
        if record["last_access_cycle"] is None:
            totals["without_rdwr"] += 1
        else:
            totals["with_rdwr"] += 1
            totals["left_clipped"] += record["left_clipped_at_roi"]
            for key in ("full_tail", "roi_tail", "eligible_tail"):
                self.distributions[kind][key].add(record[key + "_cycles"])
            if kind in REFRESH_KINDS:
                for key in self.refresh_dist:
                    self.refresh_dist[key].add(record[key + "_cycles"])
                self.by_bank[bank]["refresh_eligible_tail_cycles"] += record["eligible_tail_cycles"]
                for entry in self.thresholds:
                    timeout = entry["timeout_cycles"]
                    if record["full_tail_cycles"] >= timeout:
                        entry["samples_tail_at_least_timeout"] += 1
                    start = max(record["last_access_cycle"] + timeout,
                                record["bank_local_pre_ready_cycle"], self.begin)
                    duration = max(0, record["close_cycle"] - start)
                    entry["samples_with_positive_opportunity"] += duration > 0
                    entry["opportunity_bank_cycles"] += duration
        if self.writer:
            self.writer.writerow({key: record.get(key) for key in EVENT_FIELDS})

    def discard_pending(self, bank):
        record = self.pending.pop(bank, None)
        if record is not None:
            self.record(record, "unmatched_scoped_precharge")

    def close(self, bank, t, command, req_type=None, censored=False):
        state = self.banks[bank]
        if state is None:
            return None
        self.open_cycles[bank] += overlap(state.act, t, self.begin, self.end)
        self.banks[bank] = None
        # An observation is owned by its PRE, not by its subsequent REF.
        # Unclosed rows at ROI end are a separate right-censored cohort.
        if not censored and not self.begin <= t < self.end:
            return None
        last = state.last
        full = t - last if last is not None else None
        tail = overlap(last, t, self.begin, self.end) if last is not None else None
        eligible = overlap(state.pre_ready, t, self.begin, self.end) if last is not None else None
        return {"bankgroup": bank // 4, "bank": bank % 4, "row": state.row,
                "act_cycle": state.act, "last_access_cycle": last,
                "last_access_command": state.last_command,
                "accesses": state.reads + state.writes, "reads": state.reads, "writes": state.writes,
                "pre_command": command, "pre_type": req_type, "close_cycle": t,
                "full_tail_cycles": full, "roi_tail_cycles": tail,
                "bank_local_pre_ready_cycle": state.pre_ready,
                "eligible_tail_cycles": eligible,
                "full_tail_ns": full * self.tck / 1000 if full is not None else None,
                "roi_tail_ns": tail * self.tck / 1000 if tail is not None else None,
                "eligible_tail_ns": eligible * self.tck / 1000 if eligible is not None else None,
                "left_clipped_at_roi": int(last is not None and last < self.begin)}

    def advance(self, t):
        while self.auto_events and self.auto_events[0][0] <= t:
            due, bank = heapq.heappop(self.auto_events)
            state = self.banks[bank]
            if state is None or state.auto_pre != due:
                raise ValueError("Auto-precharge episode disappeared before its scheduled PRE")
            self.record(self.close(bank, due, "AUTO"), "auto_precharge")
            self.available[bank] = due + self.timing["nRP"]

    def targets(self, command, bg, ba):
        single = command in {"ACT", "RD", "WR", "RDA", "WRA", "PREpb"}
        same = command in {"PREsb", "REFsb"}
        if (single or same) and not 0 <= ba < 4:
            raise ValueError("Bank address is out of range")
        if single:
            if not 0 <= bg < 8:
                raise ValueError("BankGroup is out of range")
            return [bg * 4 + ba]
        if same:
            if bg != -1:
                raise ValueError("PREsb/REFsb must target all bank groups (BankGroup=-1)")
            return list(range(ba, 32, 4))
        if bg != -1 or ba != -1:
            raise ValueError("PREab/REFab must have BankGroup=Bank=-1")
        return list(range(32))

    def process(self, t, command, bg, ba, row, column, req_type):
        self.advance(t)
        if self.begin <= t < self.end:
            self.commands[command] += 1
        else:
            self.counts["warmup_commands"] += 1
        if command == "REFab" and self.meta["refresh"] != "allbank":
            raise ValueError("REFab disagrees with fixed refresh mode")
        if command == "REFsb" and self.meta["refresh"] != "refsb":
            raise ValueError("REFsb disagrees with fixed refresh mode")
        for bank in self.targets(command, bg, ba):
            state = self.banks[bank]
            pre = command in {"PREpb", "PREab", "PREsb"}
            redundant_pre = pre and state is None and t >= self.refresh_until[bank]
            if t < self.available[bank] and not redundant_pre:
                raise ValueError(f"bank {bank}: command during refresh/precharge recovery")
            if command == "ACT":
                if state is not None:
                    raise ValueError(f"bank {bank}: ACT on an open row")
                if not 0 <= row < self.org["row"]:
                    raise ValueError("ACT row is out of range")
                self.discard_pending(bank)
                self.banks[bank] = Episode(row, t, t + self.timing["nRAS"])
            elif command in {"RD", "WR", "RDA", "WRA"}:
                if state is None or state.auto_pre is not None:
                    raise ValueError(f"bank {bank}: RD/WR without an available open row; full warmup trace required")
                if row != state.row or not 0 <= column < self.org["column"]:
                    raise ValueError(f"bank {bank}: RD/WR row/column mismatch")
                if t < state.act + self.timing["nRCD"]:
                    raise ValueError(f"bank {bank}: RD/WR before tRCD")
                state.last, state.last_command = t, command
                if command in {"RD", "RDA"}:
                    state.reads += 1
                    ready = t + self.timing["nRTP"]
                else:
                    state.writes += 1
                    ready = t + self.timing["nCWL"] + self.timing["nBL"] + self.timing["nWR"]
                # An older write can constrain PRE even after a subsequent RD.
                state.pre_ready = max(state.pre_ready, ready)
                if command in {"RDA", "WRA"}:
                    state.auto_pre = state.pre_ready
                    heapq.heappush(self.auto_events, (state.auto_pre, bank))
            elif pre:
                if redundant_pre:
                    if self.begin <= t < self.end:
                        self.counts["redundant_pre_target_banks"] += 1
                    continue  # Preserve both existing tRP and original closure provenance.
                if state is None or state.auto_pre is not None or t < state.pre_ready:
                    raise ValueError(f"bank {bank}: PRE before bank-local timing recovery")
                record = self.close(bank, t, command, req_type)
                self.available[bank] = t + self.timing["nRP"]
                if record is not None and command in {"PREab", "PREsb"} and req_type == -1:
                    self.pending[bank] = record
                else:
                    self.record(record, "other_precharge")
            else:  # REF: confirm a preceding, effective scope-matching Cmd PRE.
                if state is not None:
                    raise ValueError(f"bank {bank}: refresh target is still open")
                record = self.pending.pop(bank, None)
                expected_pre = "PREab" if command == "REFab" else "PREsb"
                if record is not None:
                    if record["pre_command"] == expected_pre:
                        self.record(record, "refresh_ab" if command == "REFab" else "refresh_sb", t)
                    else:
                        self.record(record, "unmatched_scoped_precharge")
                duration = self.timing["nRFC"] if command == "REFab" else self.timing["nRFCsb"]
                self.available[bank] = self.refresh_until[bank] = t + duration
                if self.begin <= t < self.end:
                    self.counts["refresh_target_bank_operations"] += 1

    def finish(self):
        # Events exactly at end belong to the next interval, not this ROI.
        self.advance(self.end - 1)
        for bank in range(32):
            self.discard_pending(bank)
            if self.banks[bank] is not None:
                self.record(self.close(bank, self.end, "ROI_END", censored=True), "roi_end_open")

    def report(self):
        length = self.end - self.begin
        scale = self.tck / 1000
        total = self.refresh_dist["eligible_tail"].total
        rows = self.refresh_dist["eligible_tail"].n
        timeout_rows = []
        for entry in self.thresholds:
            entry = dict(entry)
            entry.update(effective_timeout_ns=entry["timeout_cycles"] * scale,
                         sample_fraction_percent=100 * entry["samples_with_positive_opportunity"] / rows if rows else None,
                         opportunity_bank_us=entry["opportunity_bank_cycles"] * scale / 1000,
                         average_equivalent_banks=entry["opportunity_bank_cycles"] / length,
                         bank_capacity_percent=100 * entry["opportunity_bank_cycles"] / (32 * length))
            timeout_rows.append(entry)
        return {"schema_version": 1, "probe_version": VERSION,
                "refresh": self.meta["refresh"], "cpu": self.meta.get("cpu"),
                "tck_ps": self.tck, "begin_cycle": self.begin, "end_cycle": self.end,
                "roi_ms": length * self.tck * 1e-9,
                "counts": dict(self.counts), "roi_command_counts": dict(self.commands),
                "observed_open_bank_cycles": sum(self.open_cycles),
                "mean_open_banks": sum(self.open_cycles) / length,
                "refresh_tail": {key: value.report(self.tck) for key, value in self.refresh_dist.items()},
                "refresh_tail_average_equivalent_banks": total / length,
                "refresh_tail_bank_capacity_percent": 100 * total / (32 * length),
                "refresh_tail_percent_of_observed_open_bank_cycles": 100 * total / sum(self.open_cycles) if sum(self.open_cycles) else None,
                "cohorts": {kind: {"episodes": self.samples[kind]["episodes"],
                                   "with_rdwr": self.samples[kind]["with_rdwr"],
                                   "without_rdwr": self.samples[kind]["without_rdwr"],
                                   "left_clipped": self.samples[kind]["left_clipped"],
                                   **{key: dist.report(self.tck) for key, dist in self.distributions[kind].items()}}
                            for kind in KINDS},
                "timeout_screen": timeout_rows,
                "banks": [{"bankgroup": i // 4, "bank": i % 4,
                           "observed_open_cycles": self.open_cycles[i], **self.by_bank[i]} for i in range(32)],
                "accounting": {
                    "clock": "internal cycle = CSV clock - 1 + metadata command_delays[command]",
                    "roi": "Half-open [ceil(begin_tick/tCK_ps), ceil(end_tick/tCK_ps)); replay warmup, clip durations",
                    "refresh_attribution": "Effective PREab/PREsb with type=-1, then matching REFab/REFsb before ACT; association in the current Open controller, not queue intent instrumentation",
                    "raw_tail": "PRE start minus last RD/WR internal start in that ACT episode",
                    "bank_local_pre_ready": "max(ACT+nRAS, every RD+nRTP, every WR+nCWL+nBL+nWR)",
                    "eligible_tail": "max(0, PRE start - max(bank_local_pre_ready, ROI begin)); no read/write to that open row in the interval",
                    "timeout_screen": "Post-hoc interval opportunity after max(last_access+timeout, bank_local_pre_ready, ROI begin), only refresh-associated closed episodes",
                    "bank_time": "Summed bank-time, not elapsed runtime; divide by ROI cycles for equivalent banks, or by 32*ROI cycles for capacity percent",
                    "scope": "channel 0, rank 0, 8BG x 4 banks; no mixed refresh modes, RFM, power-down or self-refresh commands",
                    "limitations": [
                        "No actual early PRE is issued and no alternate request schedule is simulated.",
                        "Bank-local timing omits shared command-bus/other-bank constraints and controller decision latency; opportunities are optimistic.",
                        "No queue occupancy, in-flight request completion, or demand/prefetch usefulness is inferred from commands.",
                        "No re-access means before this PRE in this ACT episode; the same row may be activated again after refresh.",
                        "The last access is known in hindsight; real hardware cannot identify it perfectly.",
                        "Refresh-tail results exclude other PREs, rows without RD/WR, unmatched scoped PREs, and open rows right-censored at ROI end; these are reported separately.",
                        "An energy-saving percentage cannot be inferred from bank-time percentages.",
                        "Completed metadata declares a full trace; the tool cannot detect every externally truncated trace."
                    ]}}


def fmt(value, digits=3):
    return "N/A" if value is None else f"{value:,.{digits}f}"


def summary_text(report):
    tail = report["refresh_tail"]
    lines = ["DDR5 refresh-associated unused open-row tails", f"Probe version: {VERSION}",
             f"CPU / refresh: {report['cpu']} / {report['refresh']}",
             f"ROI: {report['roi_ms']:.9f} ms; tCK={report['tck_ps']} ps", "",
             f"Refresh-closed bank episodes WITH RD/WR: {tail['roi_tail']['samples']:,}",
             "RD/WR includes demand and prefetch-origin traffic; they are not distinguished.",
             "", "Raw tail inside ROI (last RD/WR -> effective PRE):",
             f"  mean / p50 / p95 / max: {fmt(tail['roi_tail']['mean_ns'])} / {fmt(tail['roi_tail']['p50_ns'])} / {fmt(tail['roi_tail']['p95_ns'])} / {fmt(tail['roi_tail']['max_ns'])} ns",
             "Bank-local eligible tail (after tRAS/RTP/write recovery, clipped to ROI):",
             f"  mean / p50 / p95 / max: {fmt(tail['eligible_tail']['mean_ns'])} / {fmt(tail['eligible_tail']['p50_ns'])} / {fmt(tail['eligible_tail']['p95_ns'])} / {fmt(tail['eligible_tail']['max_ns'])} ns",
             f"  summed opportunity: {tail['eligible_tail']['sum_ns'] / 1000:,.6f} bank-us",
             f"  average equivalent banks: {report['refresh_tail_average_equivalent_banks']:.6f}",
             f"  fraction of 32-bank time capacity: {report['refresh_tail_bank_capacity_percent']:.6f}%",
             f"  fraction of observed open-bank time: {fmt(report['refresh_tail_percent_of_observed_open_bank_cycles'], 6)}%",
             "", "Cohorts (bank episodes; one REFsb targets EIGHT banks, one REFab targets 32):"]
    for kind, cohort in report["cohorts"].items():
        lines.append(f"  {kind:28s} episodes={cohort['episodes']:,}, with_RDWR={cohort['with_rdwr']:,}, no_RDWR={cohort['without_rdwr']:,}")
    lines += ["", "Hypothetical idle-timeout screen (hindsight, not actual policy execution):"]
    for entry in report["timeout_screen"]:
        lines.append(f"  {entry['timeout_ns']:g} ns: positive={entry['samples_with_positive_opportunity']:,} episodes; {entry['opportunity_bank_us']:,.6f} bank-us; equivalent banks={entry['average_equivalent_banks']:.6f}")
    lines += ["", "First compare eligible-tail p95, summed bank-time, and timeout_screen.csv.",
              "Small refresh-tail opportunity weakens this particular early-PRE idea; it does not rule out other power policies.",
              "This is NOT measured energy savings, rank idle time, or power-down residency.",
              "Open rows at ROI end are censored, not force-closed by a refresh.",
              "See report.json accounting/limitations and README.md for exact definitions."]
    return "\n".join(lines) + "\n"


def write_csv(path, fields, rows):
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def analyze_into(directory, output, thresholds_ns=(50, 100, 250, 500, 1000), events=True):
    directory = Path(directory).resolve()
    meta, roi, begin, end = load_run(directory)
    trace = directory / "commands.csv.ch0"
    initial_stat = trace.stat()
    output.mkdir(parents=True)
    event_file = (output / "row_intervals.csv").open("w", newline="", encoding="utf-8") if events else None
    try:
        writer = csv.DictWriter(event_file, fieldnames=EVENT_FIELDS) if event_file else None
        if writer:
            writer.writeheader()
        probe = Probe(meta, begin, end, thresholds_ns, writer)
        last_t = -1
        read = 0
        with trace.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.reader(handle)
            header = next(reader, None)
            if header is None or len(set(header)) != len(header) or not REQUIRED_COLUMNS <= set(header):
                raise ValueError("Missing/duplicate CSV header fields; need text CmdTraceRecorder with type/source")
            index = {key: header.index(key) for key in REQUIRED_COLUMNS}
            for number, values in enumerate(reader, 2):
                if not values:
                    continue
                read += 1
                try:
                    if len(values) != len(header):
                        raise ValueError("CSV column count mismatch")
                    command = values[index["command"]]
                    if command not in COMMANDS:
                        raise ValueError(f"Unsupported command {command!r}; not silently skipped")
                    if command not in meta["command_delays"]:
                        raise ValueError(f"Missing metadata delay for {command}")
                    clock = int(values[index["clock"]])
                    if clock < 1:
                        raise ValueError("CSV clock precedes clock_origin=1")
                    t = clock - 1 + meta["command_delays"][command]
                    if t < last_t:
                        raise ValueError("Trace internal command starts are not sorted")
                    last_t = t
                    if t >= end:
                        break
                    def val(key):
                        return int(values[index[key]])
                    if val("Channel") != 0 or val("Rank") != 0:
                        raise ValueError("Only channel 0 / rank 0 is supported")
                    probe.process(t, command, val("BankGroup"), val("Bank"), val("Row"), val("Column"), val("type"))
                except (ValueError, IndexError) as error:
                    raise ValueError(f"{trace.name} line {number}: {error}") from error
        probe.finish()
    finally:
        if event_file:
            event_file.close()
    current_stat = trace.stat()
    if (initial_stat.st_size, initial_stat.st_mtime_ns) != (current_stat.st_size, current_stat.st_mtime_ns):
        raise ValueError("Trace changed during analysis; wait until gem5 exits")
    report = probe.report()
    report.update(source_directory=str(directory), trace_size_bytes=initial_stat.st_size,
                  trace_rows_read=read, events_written=events,
                  source_sha256={name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
                                 for name in ("energy_run.json", "roi.json")},
                  roi_boundary_rounding_ps={"begin": begin * probe.tck - roi["begin_tick"],
                                            "end": end * probe.tck - roi["end_tick"]})
    if report["refresh_tail"]["eligible_tail"]["sum_cycles"] > report["observed_open_bank_cycles"]:
        raise ValueError("Internal accounting error: eligible time exceeds observed open-bank time")
    dump_json(output / "report.json", report)
    (output / "summary.txt").write_text(summary_text(report), encoding="utf-8")
    write_csv(output / "timeout_screen.csv", list(report["timeout_screen"][0]), report["timeout_screen"])
    banks = report["banks"]
    fields = ["bankgroup", "bank", "observed_open_cycles", "refresh_eligible_tail_cycles"] + [kind + "_episodes" for kind in KINDS]
    write_csv(output / "per_bank.csv", fields, [{key: row.get(key, 0) for key in fields} for row in banks])
    hist = [{"eligible_tail_cycles": cycles, "eligible_tail_ns": cycles * probe.tck / 1000, "bank_episodes": count}
            for cycles, count in sorted(probe.refresh_dist["eligible_tail"].hist.items())]
    write_csv(output / "eligible_tail_histogram.csv", ["eligible_tail_cycles", "eligible_tail_ns", "bank_episodes"], hist)
    return report


def comparison_row(report):
    return {"cpu": report["cpu"], "refresh": report["refresh"], "roi_ms": report["roi_ms"],
            "refresh_closed_rows_with_rdwr": report["refresh_tail"]["roi_tail"]["samples"],
            "mean_roi_tail_ns": report["refresh_tail"]["roi_tail"]["mean_ns"],
            "mean_eligible_tail_ns": report["refresh_tail"]["eligible_tail"]["mean_ns"],
            "p95_eligible_tail_ns": report["refresh_tail"]["eligible_tail"]["p95_ns"],
            "eligible_bank_us": report["refresh_tail"]["eligible_tail"]["sum_ns"] / 1000,
            "average_equivalent_banks": report["refresh_tail_average_equivalent_banks"],
            "bank_capacity_percent": report["refresh_tail_bank_capacity_percent"],
            "unmatched_scoped_precharges": report["cohorts"]["unmatched_scoped_precharge"]["episodes"],
            "open_rows_censored_at_end": report["cohorts"]["roi_end_open"]["episodes"]}


def check_output(output):
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError(f"Output exists and is not empty; choose a new --output-dir: {output}")


def run(source, output, *, group=False, policies=("allbank", "off", "refsb"), thresholds_ns=(50, 100, 250, 500, 1000), events=True):
    source, output = Path(source).resolve(), Path(output).resolve()
    check_output(output)
    directories = [source / policy for policy in policies] if group else [source]
    for directory in directories:
        for filename in ("commands.csv.ch0", "energy_run.json", "roi.json"):
            if not (directory / filename).is_file():
                raise ValueError(f"Missing {directory / filename}; use an existing ddr5_energy result")
    output.parent.mkdir(parents=True, exist_ok=True)
    reports = []
    with tempfile.TemporaryDirectory(prefix=".row_idle_stage_", dir=output.parent) as temporary:
        stage = Path(temporary) / "probe"
        for directory in directories:
            report = analyze_into(directory, stage / directory.name if group else stage, thresholds_ns, events)
            if group and report["refresh"] != directory.name:
                raise ValueError(f"Directory name {directory.name} disagrees with recorded refresh mode")
            reports.append(report)
        if group:
            rows = [comparison_row(report) for report in reports]
            write_csv(stage / "comparison.csv", list(rows[0]), rows)
            dump_json(stage / "comparison.json", rows)
            (stage / "summary.txt").write_text("\n\n".join(summary_text(report).rstrip() for report in reports) + "\n", encoding="utf-8")
        check_output(output)
        if output.exists():
            output.rmdir()
        stage.rename(output)
    return reports


def threshold_argument(value):
    try:
        values = sorted(set(float(item) for item in value.split(",")))
        if not values or any(not Decimal(str(item)).is_finite() or item < 0 for item in values):
            raise ValueError
        return values
    except (ValueError, ArithmeticError):
        raise argparse.ArgumentTypeError("Use comma-separated finite, nonnegative ns values") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result_directory", type=Path, nargs="?")
    parser.add_argument("--group", type=Path, help="Parent containing allbank/off/refsb subdirectories")
    parser.add_argument("--policies", nargs="+", choices=("allbank", "off", "refsb"), default=["allbank", "off", "refsb"])
    parser.add_argument("--output-dir", type=Path, help="Must be new or empty; default RESULT/row_idle_probe")
    parser.add_argument("--timeouts-ns", type=threshold_argument, default=[50, 100, 250, 500, 1000])
    parser.add_argument("--no-events", action="store_true", help="Omit row_intervals.csv; retain aggregates and histogram")
    args = parser.parse_args()
    if (args.result_directory is None) == (args.group is None):
        parser.error("Specify exactly one result_directory or --group PARENT")
    if len(set(args.policies)) != len(args.policies):
        parser.error("Do not repeat --policies")
    source = args.group or args.result_directory
    output = args.output_dir or source / "row_idle_probe"
    try:
        reports = run(source, output, group=args.group is not None, policies=args.policies,
                      thresholds_ns=args.timeouts_ns, events=not args.no_events)
    except (OSError, ValueError, KeyError, TypeError, csv.Error) as error:
        parser.exit(1, f"Row-idle analysis failed: {error}\n")
    for report in reports:
        print(summary_text(report))
    print(f"Results: {output.resolve()}")


if __name__ == "__main__":
    main()
