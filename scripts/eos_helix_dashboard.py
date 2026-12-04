#!/usr/bin/env python3
"""EOS V2.8798 HelixScreen 1.1.2 dashboard patch. Dry-run by default."""
import argparse
import copy
import json
import os
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.request import urlopen

SETTINGS = Path.home() / 'helixscreen/config/settings.json'


def widget(name, x, y, w, h, config=None):
    result = dict(id=name, enabled=True, col=x, row=y, colspan=w, rowspan=h)
    if config is not None:
        result['config'] = config
    return result


def build_layout(old):
    home = copy.deepcopy(old)
    if home.get('grid') != '10x6':
        raise ValueError('Expected EOS 10x6 grid; no changes made')
    pages = home['pages']
    if not pages or pages[0]['id'] != 'main':
        raise ValueError('Unexpected main page')
    if len(pages) != 1:
        raise ValueError('Expected original single-page layout')
    # Allocate standard page IDs from the app counter, keeping it consistent.
    start = int(home['next_page_id'])
    if start < 1:
        raise ValueError('Invalid next_page_id')
    ids = ['main'] + [f'page_{n}' for n in range(start, start + 4)]
    home['next_page_id'] = start + 4
    previous = {w['id']: w for p in pages for w in p['widgets']}
    n = 0
    def macro(name, x, y, w, h=2):
        nonlocal n
        n += 1
        return widget(f'favorite_macro:{n}', x, y, w, h,
                      {'macro': name, 'icon': 'wrench', 'color': 16777215,
                       'require_confirmation': True})
    def tile(name, x, y, w, h, config=None):
        result = copy.deepcopy(previous.get(name, {}))
        result.update(widget(name, x, y, w, h, config))
        return result
    def macro_grid(names):
        return [macro(name, (0, 4, 7)[i % 3], 2 * (i // 3), (4, 3, 3)[i % 3])
                for i, name in enumerate(names)]
    main = [tile('printer_image',0,0,4,4), tile('temperature',4,0,2,2),
            tile('bed_temperature',6,0,2,2), tile('fan_stack',8,0,2,2),
            tile('led',4,2,2,2,{'led':'output_pin caselight'}),
            tile('filament',6,2,2,2), tile('active_spool',8,2,2,2),
            tile('print_status',0,4,6,2,{}), tile('notifications',6,4,2,2),
            tile('macros',8,4,2,2)]
    ops = macro_grid(['PREHEAT','HEAT_SOAK','CANCEL_HEAT_SOAK',
                      'PARK_WIPE_PARK','PARK','PARK_FOR_SERVICE',
                      'LOAD_FILAMENT','UNLOAD_FILAMENT','CHANGE_FILAMENT'])
    profiles = macro_grid(['UI_SELECT_FILAMENT','FILAMENT_STATUS','SETUP_FILAMENT',
                           'INSTALL_SMOOTH_SHEET','INSTALL_TEXTURED_SHEET','SHOW_BUILD_SHEET',
                           'INSTALL_NOZZLE','SHOW_NOZZLE','SHOW_NOZZLES'])
    calibration = [tile('bed_mesh_tile',0,0,6,4),
                   macro('QUAD_GANTRY_LEVEL',6,0,4), macro('MESH_CALIBRATE',6,2,4),
                   tile('gcode_console',0,4,6,2),tile('motion',6,4,4,2)]
    system = [tile('temp_graph',0,0,6,4),
              tile('thermistor',6,0,4,4,{'display_mode':'carousel'}),
              tile('host_health',0,4,4,2),
              macro('_HEADLIGHT_ON',4,4,3),macro('_HEADLIGHT_OFF',7,4,3)]
    # Keep existing disabled catalog entries that do not conflict with new widgets.
    used = {w['id'] for group in (main, ops, profiles, calibration, system) for w in group}
    main += [copy.deepcopy(w) for w in pages[0]['widgets']
             if not w.get('enabled', True) and w['id'] not in used]
    home['pages'] = [dict(id=i, widgets=ws) for i, ws in zip(ids, (main,ops,profiles,calibration,system))]
    home['main_page_index'] = 0
    return home


def validate(home, commands):
    seen = set()
    for page in home['pages']:
        occupied = set()
        for w in page['widgets']:
            if w['id'] in seen:
                raise ValueError(f'Duplicate widget {w["id"]}')
            seen.add(w['id'])
            if not w['enabled']:
                continue
            x,y,a,b = (w[k] for k in ('col','row','colspan','rowspan'))
            if min(x,y) < 0 or min(a,b) < 1 or x+a > 10 or y+b > 6:
                raise ValueError(f'Out of bounds: {w["id"]}')
            cells = {(i,j) for i in range(x,x+a) for j in range(y,y+b)}
            if cells & occupied:
                raise ValueError(f'Overlap: {w["id"]}')
            occupied.update(cells)
            name = w.get('config',{}).get('macro')
            if name and name not in commands:
                raise ValueError(f'Missing macro: {name}')


def get(endpoint):
    with urlopen('http://127.0.0.1:7125' + endpoint, timeout=10) as response:
        return json.load(response)['result']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Write settings; stop HelixScreen first')
    args = parser.parse_args()
    path = SETTINGS.resolve(strict=True)
    original = path.read_bytes()
    cfg = json.loads(original)
    pid = cfg['active_printer_id']
    p = cfg['printers'][pid]
    if (pid != 'default' or cfg.get('config_version') != 36 or
        p.get('printer_name') != 'EOS V2.8798' or p.get('wizard_completed') is not True or
        p.get('moonraker_host') != '192.168.1.51' or int(p.get('moonraker_port',0)) != 80):
        raise SystemExit('Unexpected EOS profile or settings version; no changes made')
    status = get('/printer/objects/query?print_stats&idle_timeout&pause_resume')['status']
    if (status['print_stats']['state'] not in ('standby','complete','cancelled','error') or
        status['pause_resume']['is_paused'] or status['idle_timeout']['state'] == 'Printing'):
        raise SystemExit('Printer is not idle; no changes made')
    commands = {n.split(' ',1)[1].upper() for n in get('/printer/objects/list')['objects']
                if n.startswith('gcode_macro ')}
    old = p['panel_widgets']['home']
    if len(old['pages']) != 1:
        raise SystemExit('Expected the original single-page layout; restore backup or edit manually')
    new = build_layout(old)
    validate(new, commands)
    for label, page in zip(('Home','Operations','Profiles','Calibration','System'),new['pages']):
        print(f'{label} ({page["id"]}): ' + ', '.join(w.get('config',{}).get('macro', w['id'])
              for w in page['widgets'] if w['enabled']))
    print('Validated grid bounds, overlaps, unique IDs and live macro inventory.')
    if not args.apply:
        print('DRY RUN: no files changed.')
        return
    result = subprocess.run(['systemctl','is-active','helixscreen'],capture_output=True,text=True)
    if result.stdout.strip() != 'inactive':
        raise SystemExit('Stop helixscreen.service before --apply')
    if path.read_bytes() != original:
        raise SystemExit('Settings changed during validation; no changes made')
    backup_dir = Path.home() / 'backups'
    backup_dir.mkdir(mode=0o700, exist_ok=True)
    backup = backup_dir / ('helixscreen-pre-dashboard-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.json')
    fd = os.open(backup, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
    with os.fdopen(fd,'wb') as f:
        f.write(original)
        f.flush()
        os.fsync(f.fileno())
    p['panel_widgets']['home'] = new
    fd,tmp = tempfile.mkstemp(prefix='.settings-eos-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as f:
            json.dump(cfg,f,indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp,0o600)
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    print('Applied EOS dashboard. Backup:', backup)
    print('No printer commands sent; no Klipper/Moonraker settings modified.')

if __name__ == '__main__':
    main()
