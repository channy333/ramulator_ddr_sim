"""Compare serial refresh choices on fixed REFsb windows using past observations."""
import argparse
import csv
from itertools import permutations
from pathlib import Path

ORDERS = tuple(permutations(range(4)))
N = 4


def read_trace(path):
    with path.open(newline="") as file:
        samples = []
        for row in csv.DictReader(file):
            total = tuple(int(row[f"observed_total_ba{ba}"]) for ba in range(N))
            sample = (int(row["ordinal"]), int(row["target_ba"]), int(row["issue_cycle"]), total)
            if sample[1] != (sample[0] - 1) % N or (samples and
               (sample[0] != samples[-1][0] + 1 or sample[2] <= samples[-1][2])):
                raise ValueError("Expected contiguous REFsb RR trace")
            samples.append(sample)
    return samples


def choose_schedule(samples, mode, limit):
    """Fix the future cost estimate for one decision and find a feasible remaining order."""
    pending = set(range(N))
    last = [ba - N for ba in range(N)]
    history = [0] * N
    target = []
    for slot, sample in enumerate(samples):
        if not pending:
            pending = set(range(N))
        if mode == "rr":
            chosen = sample[1]
        else:
            chosen = None
            for candidate in sorted(pending, key=lambda ba: (history[ba], last[ba], ba)):
                other = sorted(pending - {candidate}, key=last.__getitem__)
                if all(slot + offset - last[ba] <= limit
                       for offset, ba in enumerate([candidate, *other])):
                    chosen = candidate
                    break
            if chosen is None:
                raise RuntimeError(f"Refresh slot {slot} has no feasible continuation")
        pending.remove(chosen)
        last[chosen] = slot
        target.append(chosen)
        history = sample[3]
    return target


def baseline_score(samples, targets):
    prev = {}
    max_gap_slots = 0
    max_gap_clocks = 0
    requests = 0
    windows = 0
    segments = [[0, 0], [0, 0]]
    for i, (sample, ba) in enumerate(zip(samples, targets)):
        _, _, clk, weight = sample
        if ba in prev:
            prev_slot, prev_clk = prev[ba]
            max_gap_slots = max(max_gap_slots, i - prev_slot)
            max_gap_clocks = max(max_gap_clocks, clk - prev_clk)
        prev[ba] = i, clk
        hits = weight[ba]
        requests += hits
        windows += hits > 0
        segment = segments[int(i >= len(samples) // 2)]
        segment[0] += hits > 0
        segment[1] += hits
    return windows, requests, max_gap_slots, max_gap_clocks, segments


def oracle(samples, limit, metric):
    """Minimize cost across the entire run. Every round refreshes each BA once."""
    # A transition is valid when the per-BA gap from last round is within limit.
    pos = [tuple(order.index(ba) for ba in range(N)) for order in ORDERS]
    prev = [[i for i, old in enumerate(pos)
             if all(N + new[ba] - old[ba] <= limit for ba in range(N))]
            for new in pos]
    best = [0] * len(ORDERS)
    for i in range(0, len(samples), N):
        values = [sample[3] for sample in samples[i:i+N]]
        if metric == "windows":
            values = [tuple(cost > 0 for cost in row) for row in values]
        best = [min(best[j] for j in prev[k]) +
                sum(values[slot][ba] for slot, ba in enumerate(order))
                for k, order in enumerate(ORDERS)]
    return min(best)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("--output", type=Path, help="Write metrics as CSV")
    args = parser.parse_args()
    rows = read_trace(args.trace)
    start = next(i for i, row in enumerate(rows) if row[1] == 0)
    end = start + (len(rows) - start) // 4 * 4
    samples = rows[start:end]
    assert samples
    print(f"{len(samples):,} slots / {len(samples)//4:,} complete REFsb rounds")
    report = []
    for mode, cap in [("rr", 4), ("history", 7), ("history", 6), ("history", 5)]:
        score = baseline_score(samples, choose_schedule(samples, mode, cap))
        assert score[2] <= cap
        print(mode, cap, score)
        report.append([mode, cap, *score[:4], *score[4][0], *score[4][1]])
    for cap in (5, 6, 7):
        minimum_windows = oracle(samples, cap, "windows")
        minimum_pairs = oracle(samples, cap, "pairs")
        print("oracle", cap, minimum_windows, minimum_pairs)
        report.append(["oracle", cap, minimum_windows, minimum_pairs, "", "", "", "", "", ""])
    if args.output:
        with args.output.open("w", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(["policy", "slot_gap_limit", "overlapped_windows",
                             "request_window_pairs", "max_slot_gap", "max_gap_cycles_on_fixed_trace",
                             "first_half_windows", "first_half_pairs", "second_half_windows",
                             "second_half_pairs"])
            writer.writerows(report)


if __name__ == "__main__":
    main()
