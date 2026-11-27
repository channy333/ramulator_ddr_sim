#!/usr/bin/env python3
"""Optional real C++ Ramulator controller -> recorder -> DRAMPower smoke test.

Uses Ramulator's controller-test binding, not gem5 or GPT-2.
"""
import argparse
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from energy_common import metadata_from_dram, write_json
from analyze import analyze


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True)
    p.add_argument('--outdir',type=Path)
    p.add_argument('--cycles',type=int,default=30000)
    p.add_argument('--warmup',type=int,default=8000)
    p.add_argument('--request-interval',type=int,default=400)
    a=p.parse_args();root=a.root.resolve()
    if not 0<a.warmup<a.cycles or a.request_interval<=0:
        p.error('Require 0 < warmup < cycles and a positive request interval')
    sys.path[:0]=[str(root/'python'),str(root)]
    import ramulator
    from tests.controller_scheduling.harness import ControllerUnderTest
    temp=None
    if a.outdir:
        dest=a.outdir.resolve()
        if dest.exists() and any(dest.iterdir()):p.error('outdir must be new or empty')
    else:
        temp=tempfile.TemporaryDirectory(prefix='ddr5_energy_smoke_');dest=Path(temp.name)
    summary=[]
    for mode in ('off','allbank','refsb'):
        for preset in ('DDR5_4800AN','DDR5_4800B'):
            out=dest/(mode+'_'+preset);out.mkdir(parents=True,exist_ok=True)
            dram=ramulator.dram.DDR5(org_preset='DDR5_16Gb_x8',timing_preset=preset,rank=1)
            refresh={'off':ramulator.refresh_manager.NoRefresh,
                     'allbank':ramulator.refresh_manager.AllBank,
                     'refsb':ramulator.refresh_manager.DDR5SameBank}[mode]()
            recorder=ramulator.controller_plugin.CmdTraceRecorder(path=str(out/'commands.csv'))
            dut=ControllerUnderTest.make_generic_ddr(dram,refresh_manager=refresh,controller_plugins=[recorder])
            for tick in range(a.cycles):
                if tick==a.warmup:dut.reset_stats() # recorder MUST retain the prefix
                if tick%a.request_interval==0:
                    i=tick//a.request_interval
                    addr=dut.addr_vec(Channel=0,Rank=0,BankGroup=i%8,Bank=(i//8)%4,Row=i//32,Column=(i%64)*16)
                    dut.send_request('Write' if i%5==0 else 'Read',addr)
                dut.tick()
            dut.stats() # finalizes plugins and closes the real C++ recorder
            meta=metadata_from_dram(dram,refresh=mode,cpu='controller_smoke',root=root)
            meta.update(completed=True,timing_preset=preset)
            write_json(out/'energy_run.json',meta)
            write_json(out/'roi.json',{'begin_tick':a.warmup*416,'end_tick':a.cycles*416})
            with contextlib.redirect_stdout(io.StringIO()):r=analyze(out)
            assert r['warmup_commands']>0
            assert r['core_energy_J']>0
            if mode!='off':assert r['roi_command_counts'].get('REFab' if mode=='allbank' else 'REFsb',0)>0
            # Every targeted REFsb touches eight banks, and REFab touches 32.
            if mode=='refsb':
                assert sum(x['counts']['REFsb_bank_targets'] for x in r['bank_stats'])==8*r['roi_command_counts']['REFsb']
            if mode=='allbank':
                assert sum(x['counts']['REFab_bank_targets'] for x in r['bank_stats'])==32*r['roi_command_counts']['REFab']
            summary.append({'mode':mode,'preset':preset,'core_energy_J':r['core_energy_J'],
                            'warmup_commands':r['warmup_commands'],'roi_command_counts':r['roi_command_counts']})
            print(f'PASS: real Ramulator {mode} / {preset} -> DRAMPower, warmup retained')
    write_json(dest/'smoke_summary.json',summary)
    if temp:temp.cleanup()

if __name__=='__main__':main()
