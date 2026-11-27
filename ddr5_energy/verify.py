#!/usr/bin/env python3
"""Independent closed-form and state-boundary checks for the compiled adapter."""
import contextlib
import copy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from energy_common import KIT, cycle_window, make_memspec, write_json
from analyze import analyze

ORG={'dq':8,'channel_width':32,'rank':1,'bankgroup':8,'bank':4,'row':65536,'column':1024}
TIMING={'rate':4800,'tCK_ps':416,'nBL':8,'nCL':34,'nRCD':34,'nRP':34,'nRAS':77,
        'nCWL':32,'nRTP':18,'nWR':72,'nRFC':708,'nRFCsb':312,'nREFI':9375,
        'nREFSBRD':72,'nPPD':2}
HEADER='clock,command,Channel,Rank,BankGroup,Bank,Row,Column,type,source\n'


def metadata(mode='off'):
    return {'schema_version':1,'trace_scope':'startup_to_workend','completed':True,
            'clock_origin':1,'first_memory_tick_ps':0,'org':copy.deepcopy(ORG),
            'timing':copy.deepcopy(TIMING),'refresh':mode,'cpu':'test','command_delays':{}}


def row(t, cmd, bg=0, bank=0, r=0, col=0):
    return f'{t+1},{cmd},0,0,{bg},{bank},{r},{col},0,0\n'


class EnergyTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='ddr5_energy_test_')
        self.root=Path(self.tmp.name)
    def tearDown(self):self.tmp.cleanup()
    def replay(self, rows, begin=0, end=1000, mode='off', devices=4, delays=None, success=True):
        meta=metadata(mode);spec,_=make_memspec(meta)
        spec['memspec']['memarchitecturespec']['nbrOfDevices']=devices
        write_json(self.root/'memspec.json',spec)
        (self.root/'commands.csv.ch0').write_text(HEADER+''.join(rows))
        job={'memspec':str(self.root/'memspec.json'),'trace':str(self.root/'commands.csv.ch0'),
             'clock_origin':1,'begin_cycle':begin,'end_cycle':end,'rows':65536,'columns':1024,
             'refresh':mode,'command_delays':delays or {}}
        write_json(self.root/'job.json',job)
        p=subprocess.run([str(KIT/'build/bin/ddr5_replay'),str(self.root/'job.json')],capture_output=True,text=True)
        if not success:
            self.assertNotEqual(p.returncode,0);return p.stderr
        self.assertEqual(p.returncode,0,p.stderr)
        return json.loads(p.stdout)
    def close(self, actual, expected):self.assertAlmostEqual(actual,expected,delta=max(abs(expected)*1e-10,1e-18))
    def test_precharged_idle_closed_form(self):
        r=self.replay([])
        self.close(r['core_energy_J'],4*(1.1*.092+1.8*.006)*1000*416e-12)
        self.assertEqual(r['rank_precharged_cycles'],1000)
    def test_warmup_open_row_is_preserved(self):
        r=self.replay([row(10,'ACT',7,3),row(110,'PREpb',7,3)],50,150)
        self.assertEqual(r['warmup_commands'],1)
        self.assertNotIn('ACT',r['roi_command_counts'])
        self.assertEqual(r['bank_stats'][31]['active_cycles'],60)
        self.assertEqual(sum(x['active_cycles'] for x in r['bank_stats']),60)
        i1dd=.092+(.142-.092)/32; i1pp=.006+(.007-.006)/32
        bg=4*((1.1*i1dd+1.8*i1pp)*60+(1.1*.092+1.8*.006)*40)*416e-12
        pre=4*(1.1*(.103-.092)+1.8*(.008-.006))*34*416e-12
        self.close(r['components_J']['ACT'],0)
        self.close(r['core_energy_J'],bg+pre)
    def test_allbank_refresh_energy_and_targets(self):
        r=self.replay([row(50,'REFab',-1,-1,-1,-1)],mode='allbank')
        self.assertEqual(sum(b['counts']['REFab_bank_targets'] for b in r['bank_stats']),32)
        e=4*(1.1*(.277-.142)+1.8*(.028-.007))*708*416e-12
        self.close(r['components_J']['REFab'],e)
        self.assertEqual(r['rank_active_cycles'],708)
    def test_samebank_refresh_eight_target_banks(self):
        r=self.replay([row(50,'REFsb',-1,2,-1,-1)],mode='refsb')
        targets=[x['bank'] for x in r['bank_stats'] if x['counts']['REFsb_bank_targets']]
        self.assertEqual(targets,list(range(2,32,4)))
        e=4*(1.1*(.135-(.092+8*(.142-.092)/32))+1.8*(.012-(.006+8*(.007-.006)/32)))*312*416e-12
        self.close(r['components_J']['REFsb'],e)
    def test_samebank_precharge_scope(self):
        rows=[row(g*10,'ACT',g,2) for g in range(8)]+[row(160,'PREsb',-1,2)]
        r=self.replay(rows)
        self.assertEqual(sum(b['counts']['PRE_effective'] for b in r['bank_stats']),8)
    def test_redundant_allbank_pre_during_existing_tRP(self):
        # User trace: PREpb@609359, PREab@609375, REFab@609409.
        # An already-closed bank is a no-op target of PREab, not an error.
        rows=[row(1,'ACT',1,3),row(609358,'PREpb',1,3),
              row(609374,'PREab',-1,-1,-1,-1),row(609408,'REFab',-1,-1,-1,-1),
              row(610115,'ACT',1,3)]
        r=self.replay(rows,end=611000,mode='allbank',delays={'ACT':1})
        self.assertEqual(r['bank_stats'][7]['counts']['PRE_effective'],1)
        self.assertEqual(r['bank_stats'][7]['counts']['ACT'],2)
    def test_redundant_samebank_pre_does_not_restart_tRP(self):
        rows=[row(1,'ACT',3,2),row(100,'PREpb',3,2),row(116,'PREsb',-1,2),row(134,'ACT',3,2)]
        r=self.replay(rows)
        self.assertEqual(r['bank_stats'][14]['counts']['PRE_effective'],1)
    def test_redundant_pre_is_energy_neutral(self):
        rows=[row(1,'ACT'),row(100,'PREpb')]
        base=self.replay(rows)
        redundant=self.replay(rows+[row(116,'PREab',-1,-1,-1,-1)])
        self.close(base['core_energy_J'],redundant['core_energy_J'])
    def test_early_activate_after_redundant_pre_still_rejected(self):
        rows=[row(1,'ACT'),row(100,'PREpb'),row(116,'PREab',-1,-1,-1,-1),row(133,'ACT')]
        self.assertIn('recovery',self.replay(rows,success=False))
    def test_precharge_during_refresh_still_rejected(self):
        rows=[row(100,'REFab',-1,-1,-1,-1),row(116,'PREab',-1,-1,-1,-1)]
        self.assertIn('recovery',self.replay(rows,mode='allbank',success=False))
    def test_pending_auto_precharge_across_roi(self):
        r=self.replay([row(10,'ACT'),row(50,'RDA')],70,110)
        self.assertEqual(r['bank_stats'][0]['counts']['PRE_effective'],1)
        self.assertEqual(r['bank_stats'][0]['active_cycles'],17)
        self.assertEqual(r['roi_command_counts'],{})
    def test_four_device_scaling_is_applied_once(self):
        rows=[row(10,'ACT'),row(50,'RD'),row(110,'PREpb')]
        one=self.replay(rows,devices=1);four=self.replay(rows,devices=4)
        self.close(four['core_energy_J'],4*one['core_energy_J'])
    def test_multicycle_command_internal_start(self):
        r=self.replay([row(10,'ACT'),row(111,'PREpb')],delays={'ACT':1})
        self.assertEqual(r['bank_stats'][0]['active_cycles'],100)
    def test_half_open_roi_excludes_end_command(self):
        r=self.replay([row(50,'ACT'),row(150,'PREpb')],50,150)
        self.assertEqual(r['roi_command_counts'],{'ACT':1})
        self.assertEqual(r['rank_active_cycles'],100)
    def test_refresh_already_running_at_roi_start(self):
        r=self.replay([row(10,'REFab',-1,-1,-1,-1)],100,800,mode='allbank')
        self.assertEqual(r['rank_active_cycles'],618)
        self.close(r['components_J']['REFab'],0) # dynamic charged before ROI
    def test_reject_missing_warmup(self):
        self.assertIn('without open row',self.replay([row(50,'RD')],success=False))
    def test_reject_unsupported_and_wrong_refresh(self):
        self.assertIn('Unsupported command',self.replay([row(10,'RFMab')],success=False))
        self.assertIn('fixed refresh mode',self.replay([row(10,'REFab')],success=False))
    def test_reject_coordinates_and_unsorted(self):
        self.assertIn('Bank group',self.replay([row(10,'ACT',8,0)],success=False))
        self.assertIn('Unsorted',self.replay([row(50,'ACT'),row(10,'PREpb')],success=False))
    def test_profile_rejects_negative_energy_rho(self):
        with self.assertRaisesRegex(ValueError,'negative ACT'):make_memspec(metadata(),rho=.5)
    def test_integer_roi_rounding(self):
        self.assertEqual(cycle_window({'begin_tick':417,'end_tick':1249},416),(2,4))
    def test_analyzer_end_to_end_and_missing_trace(self):
        write_json(self.root/'energy_run.json',metadata())
        write_json(self.root/'roi.json',{'begin_tick':50*416,'end_tick':150*416})
        (self.root/'commands.csv.ch0').write_text(HEADER+row(10,'ACT')+row(110,'PREpb'))
        with contextlib.redirect_stdout(io.StringIO()): report=analyze(self.root)
        self.assertIsNone(report['interface_energy_J'])
        self.assertEqual(report['number_of_devices'],4)
        self.assertTrue((self.root/'energy/energy.txt').is_file())
        with self.assertRaisesRegex(ValueError,'output exists'):analyze(self.root)
        (self.root/'commands.csv.ch0').unlink()
        with self.assertRaisesRegex(ValueError,'trace missing'):analyze(self.root,output_dir=self.root/'new_energy')
        self.assertFalse((self.root/'new_energy').exists())
    def test_cli_dry_run_preserves_output_and_quotes_paths(self):
        out=self.root/'output with spaces'
        cmd=[sys.executable,str(KIT/'run_experiment.py'),'--root',str(self.root/'root with spaces'),
             '--workload','tiny','--policy','all','--outdir',str(out),'--dry-run']
        r=subprocess.run(cmd,capture_output=True,text=True)
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertIn('refsb',r.stdout)
        self.assertFalse(out.exists())


if __name__=='__main__':
    unittest.main(verbosity=2)
