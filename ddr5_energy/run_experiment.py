#!/usr/bin/env python3
"""Run GPT-2 with a full DRAM trace, then estimate ROI core energy."""
import argparse
import csv
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from energy_common import KIT, DEFAULT_PROFILE
from analyze import analyze


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,default=KIT.parent)
    p.add_argument('--gem5',type=Path)
    p.add_argument('--binary',type=Path)
    p.add_argument('--model',type=Path)
    p.add_argument('--tokens',type=Path)
    p.add_argument('--workload',choices=['tiny','block1','full'],default='block1')
    p.add_argument('--policy',choices=['allbank','off','refsb','all'],default='allbank')
    p.add_argument('--cpu',choices=['timing','o3'],default='timing')
    p.add_argument('--cache',choices=['none','l1','l1l2'],default='l1l2')
    p.add_argument('--prefetch',choices=['none','l1','l2','both'],default='l1')
    p.add_argument('--timing-preset',choices=['DDR5_4800AN','DDR5_4800B'],default='DDR5_4800AN')
    p.add_argument('--profile',type=Path,default=DEFAULT_PROFILE)
    p.add_argument('--rho',type=float)
    p.add_argument('--outdir',type=Path,required=True)
    p.add_argument('--dry-run',action='store_true')
    a=p.parse_args()
    root=a.root.resolve(); dest=a.outdir.resolve()
    gem5=(a.gem5 or root/'tools/gem5/build/X86/gem5.opt').resolve()
    binary=(a.binary or root/'gpt2_cpu_port/bin/gpt2_cpu_m5').resolve()
    model_base=root/'gpt2_cpu_port/tiny_fixture' if a.workload=='tiny' else root/'workloads/gpt2/models'
    model=(a.model or model_base/('tiny.bin' if a.workload=='tiny' else 'gpt2_cpu.bin')).resolve()
    tokens=(a.tokens or model_base/'tokens.txt').resolve()
    modes=['allbank','off','refsb'] if a.policy=='all' else [a.policy]
    if not a.dry_run:
        for file in [gem5,binary,model,tokens,a.profile,KIT/'build/bin/ddr5_replay']:
            if not file.is_file(): p.error(f'Missing file: {file}; build the energy backend first with setup.sh')
        if not (root/'python/ramulator').is_dir(): p.error(f'Not a Ramulator root: {root}')
        if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
            p.error(f'Output must be new or empty; existing results are preserved: {dest}')
        # Validate the selected profile/rho and the REFsb manager before running
        # an expensive gem5 workload. This resolves Python configuration only.
        sys.path.insert(0,str(root/'python'))
        try:
            import ramulator
            from energy_common import metadata_from_dram,make_memspec
            if 'refsb' in modes and not hasattr(ramulator.refresh_manager,'DDR5SameBank'):
                raise ValueError('DDR5SameBank is missing; install your existing REFsb update first')
            d=ramulator.dram.DDR5(org_preset='DDR5_16Gb_x8',timing_preset=a.timing_preset,rank=1)
            make_memspec(metadata_from_dram(d,refresh=modes[0],cpu=a.cpu,root=root),a.profile,a.rho)
        except (ImportError,OSError,ValueError,KeyError) as e:
            p.error(f'Preflight failed: {e}')
    reports=[]
    for mode in modes:
        output=dest/mode if a.policy=='all' else dest
        workload=['--model',str(model),'--tokens',str(tokens)]
        if a.workload=='block1':workload+=['--mode','hidden','--blocks','1']
        workload+=['--roi']
        cmd=[str(gem5),f'--outdir={output}',str(KIT/'gem5_energy_se.py'),
             '--ramulator-root',str(root),'--binary',str(binary),'--cpu',a.cpu,
             '--cache',a.cache,'--l1d-prefetch','on' if a.prefetch in ('l1','both') else 'off',
             '--l2-prefetch','on' if a.prefetch in ('l2','both') else 'off',
             '--refresh',mode,'--timing-preset',a.timing_preset,'--expect-roi','--',*workload]
        print(shlex.join(cmd),flush=True)
        if a.dry_run:continue
        output.mkdir(parents=True,exist_ok=True)
        (output/'command.sh').write_text('#!/usr/bin/env bash\n'+shlex.join(cmd)+'\n')
        env=os.environ.copy()
        env['LD_LIBRARY_PATH']=str(root)+(os.pathsep+env['LD_LIBRARY_PATH'] if env.get('LD_LIBRARY_PATH') else '')
        with (output/'terminal.log').open('w') as log:
            process=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env=env,cwd=root)
            try:
                for line in process.stdout:
                    print(line,end='',flush=True);log.write(line)
                status=process.wait()
            except KeyboardInterrupt:
                process.terminate();process.wait();raise
        if status: p.exit(status if status>0 else 1,f'gem5 failed; preserved partial outputs: {output}\n')
        try:
            report=analyze(output,profile_path=a.profile,rho=a.rho)
        except (OSError,ValueError,KeyError,TypeError) as e:
            p.exit(1,f'Simulation completed, energy analysis failed: {e}\nRe-run analyze.py on {output} after fixing the cause.\n')
        reports.append({'policy':mode,'roi_ms':report['roi_seconds']*1000,
                        'core_energy_mJ':report['core_energy_J']*1000,
                        'core_average_power_W':report['core_average_power_W']})
    if len(reports)>1:
        with (dest/'energy_comparison.csv').open('w',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=list(reports[0]));writer.writeheader();writer.writerows(reports)
    print('Dry run complete; no simulation or result writes.' if a.dry_run else f'Completed: {dest}')

if __name__=='__main__':main()
