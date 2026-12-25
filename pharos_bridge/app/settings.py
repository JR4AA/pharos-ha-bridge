"""The site's own settings: what the controller's API does not say. Every part is optional."""
import os
import yaml

DEFAULTS = dict(areas={}, timelines={}, groups={}, dmx={}, room_flag='', show_timelines=[], relay_marker='(relay)', silent_minutes=10, syslog_reports=False)
AREA = dict(bus=None, group=None, fittings=[])


def check(raw):
    """Fill in defaults and refuse anything misspelt, so a typo is an error instead of a silent gap."""
    raw = raw or {}
    if not isinstance(raw, dict): raise ValueError('the file must be a list of "name: value" settings')
    if bad := set(raw) - set(DEFAULTS): raise ValueError(f'unknown settings: {", ".join(sorted(map(str, bad)))}')
    c = {k: raw[k] if raw.get(k) is not None else v for k, v in DEFAULTS.items()}

    def each(part, allowed, needed=()):
        for name, v in c[part].items():
            if not isinstance(v, dict): raise ValueError(f'{part}: "{name}" must have settings of its own')
            if bad := set(v) - set(allowed): raise ValueError(f'{part}: "{name}" has unknown settings: {", ".join(sorted(map(str, bad)))}')
            if gone := [k for k in needed if k not in v]: raise ValueError(f'{part}: "{name}" needs {", ".join(gone)}')
    if isinstance(c['areas'], dict):       # YAML reads the bare words on and off as true and false
        c['areas'] = {n: {{True: 'on', False: 'off'}.get(k, k) if isinstance(k, bool) else k: x for k, x in v.items()} if isinstance(v, dict) else v for n, v in c['areas'].items()}
    each('areas', ('bus', 'group', 'fittings', 'on', 'off', 'label'))
    each('timelines', ('bus', 'fittings', 'level'), ('bus', 'fittings', 'level'))
    each('dmx', ('first', 'last', 'universe', 'label'), ('first', 'last'))
    c['areas'] = {str(k): AREA | v for k, v in c['areas'].items()}
    c['dmx'] = {str(k): {'universe': 1} | v for k, v in c['dmx'].items()}
    for name, r in c['dmx'].items():
        if not 1 <= r['first'] <= r['last'] <= 512: raise ValueError(f'dmx: "{name}" must use channels 1 to 512')
    return c


def load(folder, log):
    path = os.path.join(folder, 'areas.yaml')
    try:
        with open(path) as f: raw = yaml.safe_load(f)
    except yaml.YAMLError as e: raise SystemExit(f"areas.yaml is not valid YAML: {e}")
    except FileNotFoundError:
        log.warning('No areas.yaml yet: switches, fittings and triggers will appear, but not rooms. See the Documentation tab'); return check({})
    try: return check(raw)
    except (ValueError, TypeError, AttributeError) as e: raise SystemExit(f'areas.yaml: {e}')
