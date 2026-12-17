#!/usr/bin/env python3
"""Run a GPT-2 context-length sweep and measure DDR5 KV read share."""

import argparse
import os
from pathlib import Path
import shlex
import struct
import subprocess

from analyze_traffic import analyze, format_summary, write_rows


HERE = Path(__file__).resolve().parent


def read_prompt(model, tokens):
    with model.open("rb") as file:
        header = file.read(44)
    if len(header) != 44 or header[:8] != b"G2CPU001":
        raise ValueError(f"Expected a G2CPU001 checkpoint: {model}")
    version, vocab, context, *_ = struct.unpack("<8If", header[8:])
    if version != 1 or min(vocab, context) <= 0:
        raise ValueError("Invalid GPT-2 checkpoint header")
    ids = [int(token) for token in tokens.read_text().split()]
    if not ids or any(not 0 <= token < vocab for token in ids):
        raise ValueError(f"Empty or out-of-range token file: {tokens}")
    return ids, context


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=HERE.parent)
    p.add_argument("--gem5", type=Path)
    p.add_argument("--cache-kit", type=Path, help="Directory containing cache_controls.py")
    p.add_argument("--workload", choices=("tiny", "full"), default="full")
    p.add_argument("--model", type=Path)
    p.add_argument("--tokens", type=Path, help="Use prefixes from the same whitespace-separated token file")
    p.add_argument("--lengths", help="Comma-separated prompt lengths. Full default: 16,128,512")
    p.add_argument("--decode-steps", type=int, help="Extra forwards after prefill. Full default: 4")
    p.add_argument("--repeat-tokens", action="store_true", help="Repeat short input explicitly for a traffic-only test")
    p.add_argument("--outdir", type=Path, required=True)
    p.add_argument("--prefetch", choices=("none", "l1", "l2", "both"), default="l1")
    p.add_argument("--refresh", choices=("allbank", "refsb", "off"), default="allbank")
    p.add_argument("--refresh-probe", action="store_true",
                   help="Profile KV request timing with the existing REFsb policy")
    p.add_argument("--refsb-policy", choices=("rr", "queue", "history", "hybrid"), default="rr")
    p.add_argument("--refsb-max-gap", type=int, choices=range(4, 8), default=5)
    p.add_argument("--energy-trace", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if args.refresh_probe and args.refresh != "refsb":
        p.error("--refresh-probe requires --refresh refsb")
    if args.refsb_policy != "rr" and (args.refresh != "refsb" or args.refresh_probe):
        p.error("Adaptive REFsb requires --refresh refsb with the full command trace")
    if args.energy_trace and args.refresh_probe:
        p.error("--energy-trace uses the full command trace")

    root, out = args.root.resolve(), args.outdir.resolve()
    gem5 = (args.gem5 or root / "tools/gem5/build/X86/gem5.opt").resolve()
    cache_kit = (args.cache_kit or root / "ddr5_energy").resolve()
    binary = HERE / "bin/gpt2_kv_m5"
    tiny = args.workload == "tiny"
    model_dir = root / ("gpt2_cpu_port/tiny_fixture" if tiny else "workloads/gpt2/models")
    model = (args.model or model_dir / ("tiny.bin" if tiny else "gpt2_cpu.bin")).resolve()
    tokens = (args.tokens or model_dir / "tokens.txt").resolve()
    steps = args.decode_steps
    if steps is None:
        steps = 1 if args.refresh_probe else (2 if tiny else 4)
    try:
        ids, max_context = read_prompt(model, tokens)
        source_length = len(ids)
        if args.lengths:
            lengths = [int(item) for item in args.lengths.split(",")]
        else:
            lengths = [len(ids)] if tiny else ([16] if args.refresh_probe else [16, 128, 512])
        if steps < 1 or min(lengths) < 1 or len(lengths) != len(set(lengths)):
            raise ValueError("Choose positive, distinct prompt lengths and a positive decode step count")
        required_length = max(lengths)
        if required_length + steps > max_context:
            raise ValueError(f"Prompt + decode steps exceeds checkpoint context {max_context}")
        repeated = required_length > source_length
        if repeated and not args.repeat_tokens:
            raise ValueError(f"Need {required_length} source tokens but found {source_length}. "
                             "Supply a longer --tokens file or explicitly use --repeat-tokens.")
        if repeated:
            ids *= (required_length + source_length - 1) // source_length
        if not args.dry_run:
            for file in (gem5, binary, cache_kit / "cache_controls.py"):
                if not file.is_file():
                    raise ValueError(f"Missing {file}; check the paths and run build.sh")
            if not (root / "python/ramulator").is_dir():
                raise ValueError(f"Expected python/ramulator under {root}")
            if out.exists() and (not out.is_dir() or any(out.iterdir())):
                raise ValueError(f"Choose a new or empty output directory: {out}")
            out.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, [str(root), env.get("LD_LIBRARY_PATH")]))
        summaries = []
        for length in lengths:
            run = out / f"t{length}"
            prefix = run / "prompt.txt"
            cmd = [str(gem5), f"--outdir={run}", "--debug-flags=-TLB", "--debug-file=kv_tlb.log",
                   str(HERE / "gem5_kv_se.py"), "--root", str(root), "--cache-kit", str(cache_kit),
                   "--binary", str(binary), "--model", str(model), "--tokens", str(prefix),
                   "--decode-steps", str(steps), "--prefetch", args.prefetch, "--refresh", args.refresh]
            if args.refresh_probe:
                cmd.append("--refresh-probe")
            if args.refsb_policy != "rr":
                cmd.extend(["--refsb-policy", args.refsb_policy,
                            "--refsb-max-gap", str(args.refsb_max_gap)])
            if args.energy_trace:
                cmd.append("--energy-trace")
            print(shlex.join(cmd), flush=True)
            if args.dry_run:
                continue
            run.mkdir()
            prefix.write_text(" ".join(map(str, ids[:length])) + "\n")
            executable = ["env", f"LD_LIBRARY_PATH={env['LD_LIBRARY_PATH']}", *cmd]
            (run / "command.sh").write_text("#!/usr/bin/env bash\ncd -- " + shlex.quote(str(root)) +
                                            "\nexec " + shlex.join(executable) + "\n")
            log_path = run / "terminal.log"
            with log_path.open("w") as log:
                run_result = subprocess.run(cmd, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
            if run_result.returncode:
                raise ValueError(f"gem5 exited {run_result.returncode}; see {log_path}")
            if args.refresh_probe:
                from analyze_kv_refresh import analyze_probe
                report = analyze_probe(run)
                print(f"KV refresh probe: {report['kv_reads']:,} KV reads, "
                      f"{report['kv_reads_with_refsb_overlap']:,} with same-BA overlap", flush=True)
                continue
            summary = analyze(run)
            print(format_summary(summary), flush=True)
            summary["refsb_policy"] = args.refsb_policy
            summary["tokens_source"] = str(tokens)
            summary["input_repeated"] = source_length < length
            summaries.append(summary)
            write_rows(out / "sweep.csv", summaries)
    except (OSError, ValueError, KeyError) as error:
        p.exit(1, f"KV traffic run failed: {error}\n")


if __name__ == "__main__":
    main()
