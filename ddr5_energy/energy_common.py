"""Standard-library-only metadata, profile and memspec helpers."""
import copy
import hashlib
import json
import math
from pathlib import Path

KIT = Path(__file__).resolve().parent
DEFAULT_PROFILE = KIT / 'profiles/micron_16gb_x8_4800_reva.json'


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, allow_nan=False) + '\n')


def metadata_from_dram(dram, *, refresh, cpu, root=None):
    org,timing=dram.resolve()
    config=dram.to_config()
    cycles=config.get('command_cycles',[1]*len(dram.commands))
    if len(cycles)!=len(dram.commands) or any(type(x) is not int or x<1 for x in cycles):
        raise ValueError('Unsupported command-cycle encoding')
    meta={'schema_version':1, 'trace_scope':'startup_to_workend', 'completed':False,
          'clock_origin':1, 'first_memory_tick_ps':0, 'gem5_tick_ps':1,
          'org':org, 'timing':timing, 'refresh':refresh, 'cpu':cpu,
          'command_delays':{name:n-1 for name,n in zip(dram.commands,cycles)},
          'command_start_policy':'internal start = issue clock - 1 + command_cycles - 1',
          'ramulator_dram_config':config}
    validate_metadata(meta)
    if root:
        root=Path(root)
        names=['python/ramulator/dram/ddr5.py',
               'resources/gem5_wrappers/ramulator2_base.cc',
               'resources/gem5_wrappers/ramulator2.cc']
        meta['ramulator_source_sha256']={n:sha256(root/n) for n in names if (root/n).is_file()}
    return meta


def validate_metadata(meta):
    if meta.get('schema_version') != 1 or meta.get('trace_scope') != 'startup_to_workend':
        raise ValueError('A complete startup-to-WORKEND trace and energy_run.json are required; ROI-only traces are unsupported')
    if meta.get('clock_origin') != 1 or meta.get('first_memory_tick_ps') != 0:
        raise ValueError('Unsupported clock origin; use the supplied SE config without checkpoint/CPU switching')
    o, t = meta['org'], meta['timing']
    expected = {'dq': 8, 'channel_width': 32, 'rank': 1, 'bankgroup': 8,
                'bank': 4, 'row': 65536, 'column': 1024}
    if any(o.get(k) != v for k, v in expected.items()):
        raise ValueError('This profile/adapter is scoped to one 32-bit channel, one rank, 16Gb x8, 8 BG x 4 banks')
    if t['rate'] != 4800 or t['tCK_ps'] != 416 or t['nBL'] != 8:
        raise ValueError('This current profile is scoped to DDR5-4800, tCK=416 ps, BL16')
    if meta['refresh'] not in ('allbank', 'off', 'refsb'):
        raise ValueError('Unsupported refresh mode')
    for k in ('nRAS', 'nRCD', 'nRTP', 'nCWL', 'nWR', 'nRP', 'nRFC', 'nRFCsb'):
        if type(t[k]) is not int or t[k] <= 0:
            raise ValueError(f'Invalid resolved timing {k}')


def make_memspec(meta, profile_path=DEFAULT_PROFILE, rho=None):
    validate_metadata(meta)
    profile = json.loads(Path(profile_path).read_text())
    profile = copy.deepcopy(profile)
    if rho is not None:
        profile['rho'] = rho
    rho = profile['rho']
    if not isinstance(rho, (float, int)) or not math.isfinite(rho) or not 0 <= rho <= 1:
        raise ValueError('rho must be finite and within [0,1]')
    p = profile['current_mA']
    for k in ('idd0','idd2n','idd3n','idd4r','idd4w','idd5b','idd5c','idd5f',
              'idd6n','idd2p','idd3p','ipp0','ipp2n','ipp3n','ipp4r','ipp4w',
              'ipp5b','ipp5c','ipp5f','ipp6n','ipp2p','ipp3p'):
        if k not in p or not isinstance(p[k], (int, float)) or not math.isfinite(p[k]) or p[k] < 0:
            raise ValueError(f'Missing/invalid profile current: {k}')
    # An uncalibrated rho can produce negative command energy for this device.
    # Reject it instead of silently clipping away an inconsistent model.
    for prefix in ('idd', 'ipp'):
        i0, i2, ib = (p[prefix+k] / 1000 for k in ('0','2n','3n'))
        irho = i2 + rho * (ib-i2)
        i1 = (ib + 31*irho) / 32
        if i0 < i1 - 1e-15:
            raise ValueError(f'rho={rho} gives negative ACT energy in {prefix}; use an admissible rho or a calibrated profile')
        if p[prefix+'5c']/1000 < irho + 8*(i1-irho) - 1e-15:
            raise ValueError(f'rho={rho} gives negative REFsb incremental energy in {prefix}')
    # Upstream fixture is used ONLY for the JSON schema and disabled interface
    # fields. Every core-power field and every timing used by DDR5Core is replaced.
    spec = json.loads((KIT/'vendor/DRAMPower/tests/tests_drampower/resources/ddr5.json').read_text())
    m = spec['memspec']; o, t = meta['org'], meta['timing']
    a = m['memarchitecturespec']
    a.update(nbrOfChannels=1, nbrOfColumns=o['column'], nbrOfRows=o['row'], width=o['dq'],
             burstLength=2*t['nBL'], maxBurstLength=2*t['nBL'], dataRate=2,
             nbrOfBankGroups=o['bankgroup'], nbrOfBanks=o['bankgroup']*o['bank'],
             nbrOfRanks=o['rank'], nbrOfDevices=o['channel_width']//o['dq'],
             RefMode=2 if meta['refresh']=='refsb' else 1)
    # VDDQ is parsed by MemSpecDDR5 but never evaluated: core-only backend.
    m['mempowerspec'] = {**{k: v/1000 for k,v in p.items()},
                         **profile['voltage_V'], 'vddq':1.1,
                         'iBeta_vdd':p['idd0']/1000, 'iBeta_vpp':p['ipp0']/1000}
    m['bankwisespec'] = {'factRho':rho}
    m['memtimingspec'].update(tCK=t['tCK_ps']*1e-12, RAS=t['nRAS'], RCD=t['nRCD'],
        RTP=t['nRTP'], WL=t['nCWL'], WR=t['nWR'], RP=t['nRP'], RL=t['nCL'],
        RFC1=t['nRFC'], RFC1_slr=t['nRFC'], RFCsb=t['nRFCsb'], RFCsb_slr=t['nRFCsb'],
        # REFsb mode does not issue REFab. RFC2 is retained for internal schema
        # consistency; mixed REFab/REFsb traces are rejected below.
        RFC2=t.get('nRFC2',t['nRFC']), RFC2_slr=t.get('nRFC2',t['nRFC']),
        REFI1=t['nREFI'], REFI2=t['nREFI']/2,
        REFISB=t['nREFI']/(2*o['bank']), REFSBRD_slr=t['nREFSBRD'], PPD=t['nPPD'])
    m['memoryId'] = 'Ramulator_DDR5_16Gb_x8_4800_core_reference'
    return spec, profile


def cycle_window(roi, tck_ps):
    if type(roi.get('begin_tick')) is not int or type(roi.get('end_tick')) is not int:
        raise ValueError('ROI begin_tick and end_tick must be integers')
    b, e = roi['begin_tick'], roi['end_tick']
    if not 0 <= b < e:
        raise ValueError('ROI must satisfy 0 <= begin_tick < end_tick')
    if roi.get('ticks', e-b) != e-b:
        raise ValueError('ROI tick count mismatch')
    return (b+tck_ps-1)//tck_ps, (e+tck_ps-1)//tck_ps
