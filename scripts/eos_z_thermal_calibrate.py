#!/usr/bin/env python3
"""EOS temporary nozzle expansion calibration via local Moonraker (no firmware patch)."""
import argparse
import csv
import json
import math
import statistics
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = 'http://127.0.0.1:7125'


def api(path, data=None, timeout=15):
    body = None if data is None else json.dumps(data).encode()
    req = urllib.request.Request(BASE + path, data=body,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        result = json.load(response)
    if 'error' in result:
        raise RuntimeError(str(result['error']))
    return result['result']


def query(*names):
    result = api('/printer/objects/query', {'objects': dict.fromkeys(names)})['status']
    if any(n not in result for n in names):
        raise RuntimeError('Missing required status object: ' + str(set(names)-set(result)))
    return result


def gcode(script, timeout=90):
    if api('/printer/gcode/script', {'script': script}, timeout) != 'ok':
        raise RuntimeError('Unexpected G-code API result')


def fit(points):
    x = [p[0] for p in points]
    y = [p[1] for p in points]
    xm, ym = statistics.mean(x), statistics.mean(y)
    xx = sum((v-xm)**2 for v in x)
    if xx <= 0:
        raise ValueError('No temperature variation')
    slope = sum((a-xm)*(b-ym) for a,b in points)/xx
    intercept = ym - slope*xm
    residuals = [b-(intercept+slope*a) for a,b in points]
    sst = sum((b-ym)**2 for b in y)
    return slope, intercept, math.sqrt(statistics.mean(r*r for r in residuals)), (1-sum(r*r for r in residuals)/sst if sst else 0.0)


def has_active_mesh(mesh):
    # Kalico may report a cleared mesh as [[]] rather than [].
    # A populated row is active even if all height values are zero.
    return bool(mesh['profile_name']) or any(mesh['mesh_matrix']) or any(mesh['probed_matrix'])


def dwell_seconds(a, sweep, index):
    # The final baseline needs the same stabilization as the initial baseline.
    if (sweep == 'heating' and index == 0) or (sweep == 'cooling' and index == a.measurements-1):
        return a.initial_soak
    return a.soak_time


def self_test():
    for empty in ([], [[]]):
        assert not has_active_mesh(dict(profile_name='', mesh_matrix=empty, probed_matrix=empty))
    assert has_active_mesh(dict(profile_name='default', mesh_matrix=[[]], probed_matrix=[[]]))
    assert has_active_mesh(dict(profile_name='', mesh_matrix=[[0.0]], probed_matrix=[[]]))
    assert has_active_mesh(dict(profile_name='', mesh_matrix=[[]], probed_matrix=[[0.0]]))
    print('Mesh guard tests passed (empty, nested empty, named, and populated meshes).')
    s, _, rms, r2 = fit([(t, 0.1+0.00045*(t-150)) for t in (150,175,200,225,250)])
    assert abs(s-0.00045)<1e-12 and rms<1e-12 and abs(r2-1)<1e-12
    print('Synthetic regression test passed; no printer commands sent.')
    timing = argparse.Namespace(initial_soak=300, soak_time=120, measurements=5)
    assert [dwell_seconds(timing, 'heating', i) for i in range(5)] == [300,120,120,120,120]
    assert [dwell_seconds(timing, 'cooling', i) for i in range(5)] == [120,120,120,120,300]
    print('Initial, intermediate, and final soak timing tests passed.')


def args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--min-temp', type=float, default=150)
    p.add_argument('--max-temp', type=float, default=175)
    p.add_argument('--measurements', type=int, default=5, help='points per sweep, including endpoints')
    p.add_argument('--initial-soak', type=int, default=300, help='continuous seconds within +/- 1 C at initial and final baseline')
    p.add_argument('--soak-time', type=int, default=120, help='continuous seconds within +/- 1 C at other points')
    p.add_argument('--samples', type=int, default=5, help='Beacon samples at each point')
    p.add_argument('--output-dir', type=Path, default=Path.home()/'printer_data'/'logs')
    p.add_argument('--run', action='store_true', help='enable motion/heating after interactive confirmation')
    p.add_argument('--self-test', action='store_true')
    return p.parse_args()


def main():
    a = args()
    if a.self_test:
        self_test(); return
    if not (math.isfinite(a.min_temp) and math.isfinite(a.max_temp) and 100 <= a.min_temp < a.max_temp <= 300 and a.max_temp-a.min_temp >= 20 and 3 <= a.measurements <= 20 and 10 <= a.soak_time <= 600 and 10 <= a.initial_soak <= 900 and 2 <= a.samples <= 5):
        raise ValueError('Invalid parameters: require 100-300 C, span >=20 C, 3-20 points, 10-600s step soak, 10-900s initial/final soak, 2-5 samples.')
    if api('/printer/info')['state'] != 'ready':
        raise RuntimeError('Klipper is not ready')
    objects = set(api('/printer/objects/list')['objects'])
    required = {'toolhead','gcode_move','extruder','heater_bed','beacon','print_stats','configfile','bed_mesh','fan','quad_gantry_level','pause_resume','virtual_sdcard'}
    if required-objects:
        raise RuntimeError('Missing expected EOS objects: '+str(required-objects))
    thermal = sorted(n for n in objects if n=='z_thermal_adjust' or n.startswith('z_thermal_adjust '))
    names = sorted(required-{'configfile'}) + thermal
    settings = query('configfile')['configfile']['settings']
    limit = float(settings['beacon'].get('contact_max_hotend_temperature',180))
    heater_limit = float(settings['extruder']['max_temp'])
    # Leave headroom for temperature overshoot and the contact activation guard.
    if a.max_temp+3 > min(limit,heater_limit):
        raise RuntimeError(f'Maximum target must be at least 3 C below configured contact/heater limit ({min(limit,heater_limit):g} C). Do not raise the contact limit solely to bypass this check.')
    command = 'BEACON_PROBE' if str(settings['beacon'].get('prefixed_probe_commands',False)).lower() in ('true','1') else 'PROBE'
    help_cmds = api('/printer/gcode/help')
    if command not in help_cmds:
        raise RuntimeError('Expected Beacon probe command not listed: '+command)
    initial = query(*names)
    xy = tuple(initial['toolhead']['position'][:2])
    bed_target = float(initial['heater_bed']['target'])
    bed_temp = float(initial['heater_bed']['temperature'])
    if bed_target and abs(bed_temp-bed_target)>2:
        raise RuntimeError('Bed must be thermally stable before calibration')
    initial_target = float(initial['extruder']['target'])
    if abs(initial_target)>0.05 and abs(initial_target-a.min_temp)>0.05:
        raise RuntimeError('Start with hotend target off or at the minimum sweep temperature')
    if not all(k in initial['beacon'] for k in ('last_z_result','last_probe_result','last_probe_position')):
        raise RuntimeError('Installed Beacon does not expose expected contact result fields')

    def guard(s, target=None):
        if s['print_stats']['state'] in ('printing','paused') or s['pause_resume']['is_paused'] or s['virtual_sdcard']['is_active']:
            raise RuntimeError('Print active or paused')
        th=s['toolhead']; gm=s['gcode_move']
        if set(th['homed_axes']) != set('xyz') or not s['quad_gantry_level']['applied']:
            raise RuntimeError('Home XYZ and complete QGL before calibration')
        if (not gm['absolute_coordinates'] or any(abs(float(v))>0.0001 for v in gm['homing_origin'][:3]) or any(abs(float(v)-float(w))>0.02 for v,w in zip(gm['gcode_position'][:3],th['position'][:3]))):
            raise RuntimeError('Require G90 and zero XYZ G-code offsets')
        if has_active_mesh(s['bed_mesh']):
            raise RuntimeError('Clear active mesh before calibration (BED_MESH_CLEAR)')
        for n in thermal:
            if s[n].get('enabled',True) or abs(float(s[n].get('current_z_adjust',math.inf)))>0.0001:
                raise RuntimeError('Disable thermal compensation and ensure zero applied adjustment: '+n)
        if float(s['fan']['speed'])>0.001:
            raise RuntimeError('Part cooling must remain off')
        if max(abs(float(v)-w) for v,w in zip(th['position'][:2],xy))>0.02:
            raise RuntimeError('XY position changed during calibration')
        if abs(float(s['heater_bed']['target'])-bed_target)>0.01 or abs(float(s['heater_bed']['temperature'])-bed_temp)>2:
            raise RuntimeError('Bed temperature/target changed during calibration')
        if target is not None and abs(float(s['extruder']['target'])-target)>0.05:
            raise RuntimeError('Hotend target changed unexpectedly')
        if float(s['extruder']['temperature'])>min(limit,heater_limit):
            raise RuntimeError('Hotend exceeded contact/heater limit')
        return s

    guard(initial)
    if not 2 <= initial['toolhead']['position'][2] <= 15:
        raise RuntimeError('Manually position nozzle at Z2 to Z15 above a clean probing spot')
    if float(initial['toolhead']['axis_maximum'][2]) < 10 or float(initial['toolhead']['axis_minimum'][2]) > 0:
        raise RuntimeError('Unexpected Z travel limits')
    print(f'Preflight passed: XY={xy}, bed={bed_temp:.1f} C, contact limit={limit:g} C, probe={command}.')
    print(f'Planned sweep: {a.min_temp:g} -> {a.max_temp:g} -> {a.min_temp:g} C, {2*a.measurements} points, {a.samples} contacts/point.')
    print(f'Soak: initial/final {a.initial_soak}s; other points {a.soak_time}s, continuously within +/- 1 C.')
    if not a.run:
        print('Read-only preflight. Add --run to perform calibration.'); return
    print('Unload filament; clean nozzle; use a heat-safe metallic probing target; supervise throughout. No other UI or macro movements during this run.')
    if input('Type CALIBRATE to start: ') != 'CALIBRATE':
        print('Canceled before heating.'); return
    guard(query(*names),initial_target)
    a.output_dir.mkdir(parents=True,exist_ok=True)
    output=a.output_dir/('eos-nozzle-thermal-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.csv')
    temps=[round(a.min_temp+(a.max_temp-a.min_temp)*i/(a.measurements-1),2) for i in range(a.measurements)]
    rows=[]
    started=False
    try:
        with output.open('x',newline='') as f:
            writer=csv.writer(f); writer.writerow(['sweep','target_c','actual_c','contact_z_mm','bed_c']); f.flush()
            started=True
            gcode('G90\nG1 Z10 F300\nM400')
            for sweep, targets in [('heating',temps),('cooling',list(reversed(temps)))]:
                for index, target in enumerate(targets):
                    dwell=dwell_seconds(a,sweep,index)
                    guard(query(*names))
                    gcode(f'M104 S{target:.2f}')
                    print(f'{sweep:7s} target={target:g} C: waiting for {dwell}s of continuous stabilization',flush=True)
                    deadline=time.monotonic()+480+dwell; stable=None
                    while True:
                        s=guard(query(*names),target)
                        now=time.monotonic()
                        if now>deadline:
                            raise RuntimeError(f'Temperature stabilization timed out at {target:g} C')
                        if abs(float(s['extruder']['temperature'])-target)<=1:
                            if stable is None: stable=now
                            if now-stable>=dwell: break
                        else: stable=None
                        time.sleep(1)
                    before=float(s['extruder']['temperature'])
                    gcode(f'{command} PROBE_METHOD=CONTACT SAMPLES={a.samples} SAMPLES_TOLERANCE=0.008 SAMPLES_TOLERANCE_RETRIES=2',timeout=120)
                    s=guard(query(*names),target); b=s['beacon']; after=float(s['extruder']['temperature'])
                    if b['last_probe_result']!='ok' or max(abs(float(v)-w) for v,w in zip(b['last_probe_position'][:2],xy))>0.05:
                        raise RuntimeError('No valid contact result at the selected XY')
                    z=float(b['last_z_result'])
                    if not math.isfinite(z) or abs(z)>1 or abs(after-target)>2 or abs(after-before)>2:
                        raise RuntimeError('Implausible contact Z or temperature drift; inspect nozzle/surface and homing')
                    actual=(before+after)/2
                    row=(sweep,target,actual,z,float(s['heater_bed']['temperature']))
                    rows.append(row); writer.writerow(row); f.flush()
                    print(f'{sweep:7s} {actual:7.2f} C  Z={z:+.6f} mm',flush=True)
                    gcode('G90\nG1 Z10 F300\nM400')
    finally:
        if started:
            try:
                gcode('M104 S0',timeout=20)
                print('Hotend target set to zero.')
            except BaseException as exc:
                print(f'WARNING: could not confirm heater-off command ({exc}). Use printer UI emergency stop if needed!',file=sys.stderr)
                raise
            print('Raw data:',output)
    points=[(r[2],r[3]) for r in rows]
    slope,intercept,rms,r2=fit(points)
    heat=fit([(r[2],r[3]) for r in rows if r[0]=='heating'])[0]
    cool=fit([(r[2],r[3]) for r in rows if r[0]=='cooling'])[0]
    # Same-target differences are a diagnostic, not an exact hysteresis model.
    paired=max(abs(rows[i][3]-rows[-1-i][3]) for i in range(a.measurements))
    # Raw Beacon contact Z rises with nozzle length; Kalico applies -temp_coeff * delta_T.
    coeff=-slope
    print(f'Raw contact-Z slope: {slope:+.9f} mm/C; intercept {intercept:+.6f} mm')
    print(f'Kalico candidate temp_coeff: {coeff:+.9f} mm/C')
    print(f'Heating: {heat:+.9f}; cooling: {cool:+.9f} mm/C; R^2={r2:.4f}; RMS={rms*1000:.2f} um; max paired difference={paired*1000:.2f} um')
    print(f'Predicted upward compensation, 150 -> 250 C: {100*slope:+.5f} mm (extrapolation if outside measured range).')
    if slope<=0 or r2<0.9 or rms>0.008 or paired>0.015 or abs(heat-cool)>max(abs(slope)*0.25,0.00005):
        print('REVIEW REQUIRED: fit sign, repeatability or drift is questionable; do not enable compensation from this run.')
    else:
        print(f'Candidate config value: temp_coeff: {coeff:.9f} (review before applying).')
    print('No coefficient saved or applied. Bed target unchanged; nozzle remains at Z10 if the run completed.')


if __name__=='__main__':
    try:
        main()
    except (Exception,KeyboardInterrupt) as exc:
        print(f'Calibration stopped: {exc}',file=sys.stderr)
        sys.exit(1)
