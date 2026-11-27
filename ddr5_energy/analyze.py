#!/usr/bin/env python3
"""Replay a complete Ramulator trace through pinned DRAMPower DDR5Core."""
import argparse
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from energy_common import KIT, DEFAULT_PROFILE, cycle_window, make_memspec, sha256, write_json


def _analyze_stage(result, *, profile_path=DEFAULT_PROFILE, rho=None, output_dir=None):
    result=Path(result).resolve()
    meta=json.loads((result/'energy_run.json').read_text())
    if not meta.get('completed'):
        raise ValueError('Run is incomplete: energy_run.json has no completed marker')
    roi=json.loads((result/'roi.json').read_text())
    spec, profile=make_memspec(meta, profile_path, rho)
    tck=meta['timing']['tCK_ps']
    begin,end=cycle_window(roi,tck)
    if begin==end:
        raise ValueError('ROI is shorter than one memory clock')
    trace=result/'commands.csv.ch0'
    if not trace.is_file():
        raise ValueError(f'Full command trace missing: {trace}')
    native=KIT/'build/bin/ddr5_replay'
    if not native.is_file():
        raise ValueError('Energy backend is not built; run bash ddr5_energy/setup.sh')
    output=Path(output_dir).resolve() if output_dir else result/'energy'
    output.mkdir(parents=True,exist_ok=True)
    write_json(output/'memspec.json',spec)
    job={'memspec':str(output/'memspec.json'), 'trace':str(trace),
         'begin_cycle':begin, 'end_cycle':end, 'clock_origin':meta['clock_origin'],
         'rows':meta['org']['row'], 'columns':meta['org']['column'],
         'refresh':meta['refresh'],
         'command_delays':meta.get('command_delays',{})}
    write_json(output/'replay_job.json',job)
    run=subprocess.run([str(native),str(output/'replay_job.json')],text=True,capture_output=True)
    if run.returncode:
        raise ValueError(run.stderr.strip() or f'Energy backend exited {run.returncode}')
    report=json.loads(run.stdout)
    counts=report['roi_command_counts']
    bad = ((meta['refresh']=='refsb' and counts.get('REFab',0)) or
           (meta['refresh']=='allbank' and counts.get('REFsb',0)) or
           (meta['refresh']=='off' and (counts.get('REFab',0) or counts.get('REFsb',0))))
    if bad:
        raise ValueError('Trace refresh commands disagree with recorded mode; dynamic mode switching is unsupported')
    seconds=(end-begin)*tck*1e-12
    report.update(roi_seconds=seconds, gem5_roi_seconds=(roi['end_tick']-roi['begin_tick'])*1e-12,
        core_average_power_W=report['core_energy_J']/seconds,
        roi_boundary_rounding_ps={'begin':begin*tck-roi['begin_tick'],'end':end*tck-roi['end_tick']},
        refresh=meta['refresh'], cpu=meta.get('cpu'), timing_preset=meta.get('timing_preset'),
        profile=profile, number_of_devices=spec['memspec']['memarchitecturespec']['nbrOfDevices'],
        drampower_commit='a2068bc58411ff36abb2f6aab74b1a5fbe98e93d',
        native_backend_sha256=sha256(native), trace_sha256=sha256(trace),
        profile_file_sha256=sha256(profile_path),
        metadata_sha256=sha256(result/'energy_run.json'),
        accounting='Replay from reset; delta of cumulative energy at half-open [begin,end); dynamic energy assigned at internal command start; background integrated by state duration.',
        interface_energy_J=None, dimm_total_energy_J=None, system_energy_J=None,
        interface_fields_in_memspec='unused upstream schema placeholders; no interface model is evaluated',
        validation_scope='Coordinate/basic bank-state checks; full JEDEC timing legality remains the Ramulator model responsibility.')
    write_json(output/'energy.json',report)
    rows=['DDR5 energy estimate — core VDD+VPP only',
          f"Adapter revision: {report.get('adapter_revision','original')}",
          f"CPU / refresh: {meta.get('cpu','unknown')} / {meta['refresh']}",
          f"ROI: {seconds*1000:.9f} ms (memory-clock quantized)",
          f"Core energy: {report['core_energy_J']*1000:.9f} mJ",
          f"Core average power: {report['core_average_power_W']:.9f} W",
          f"x8 devices on 32-bit channel: {report['number_of_devices']} (already included; do not multiply again)",
          f"rho: {profile['rho']} (model assumption, not measured)", '', 'Component breakdown:']
    for k,v in report['components_J'].items():
        fraction=v/report['core_energy_J']*100 if report['core_energy_J'] else 0
        rows.append(f'  {k:24s} {v*1000:16.9f} mJ {fraction:10.5f} %')
    rows += ['',f"Warmup commands replayed: {report['warmup_commands']}",
             f"Rank active / precharged cycles: {report['rank_active_cycles']} / {report['rank_precharged_cycles']}",
             f"Commands whose internal starts fall in ROI: {json.dumps(counts,sort_keys=True)}",'',
             'Reference uses datasheet MAX currents; not a calibrated measurement of an actual DIMM.',
             'DDR5_4800AN timing + Rev A current table is a reference combination, not an exact commercial part.',
             'No DQ/VDDQ, termination, PMIC, DIMM peripherals, CPU or cache energy is included.',
             'No power-down/self-refresh policy is enabled by this tool.',
             'Boundary rounding is < 1 tCK per endpoint. No forced PRE/END command is injected.']
    text='\n'.join(rows)+'\n'
    (output/'energy.txt').write_text(text)
    print(text,end='')
    return report


def analyze(result, *, profile_path=DEFAULT_PROFILE, rho=None, output_dir=None):
    result=Path(result).resolve()
    if not result.is_dir():
        raise ValueError(f'Result directory does not exist: {result}')
    output=Path(output_dir).resolve() if output_dir else result/'energy'
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError(f'Energy output exists; choose a new --output-dir: {output}')
    output.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.energy_stage_',dir=output.parent) as temp:
        stage=Path(temp)/'energy'
        text=io.StringIO()
        with contextlib.redirect_stdout(text):
            report=_analyze_stage(result,profile_path=profile_path,rho=rho,output_dir=stage)
        job=json.loads((stage/'replay_job.json').read_text())
        job['memspec']=str(output/'memspec.json')
        write_json(stage/'replay_job.json',job)
        if output.exists():output.rmdir() # only an already-verified empty directory
        stage.rename(output)
    print(text.getvalue(),end='')
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('result_directory',type=Path)
    p.add_argument('--profile',type=Path,default=DEFAULT_PROFILE)
    p.add_argument('--rho',type=float)
    p.add_argument('--output-dir',type=Path)
    a=p.parse_args()
    try:
        analyze(a.result_directory,profile_path=a.profile,rho=a.rho,output_dir=a.output_dir)
    except (OSError,ValueError,KeyError,TypeError,json.JSONDecodeError) as e:
        p.exit(1,f'Energy analysis failed: {e}\n')

if __name__=='__main__':
    main()
