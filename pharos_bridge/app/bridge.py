"""Pharos log lines and API lists -> MQTT (Home Assistant discovery) states. No I/O here except via publish()."""
import fnmatch, json, re, time
from collections import Counter
from datetime import datetime, timezone

BASE, DISC = 'pharos', 'homeassistant'
STALE_EVENT = 60       # s: a press older than this (queue replay after an outage) updates counts, not automations
ROOM_WINDOW = 15       # s: how long after a room timeline starts its fitting levels may be logged
TRIGGER_WINDOW = 5     # s: same, for a trigger's own actions
STATUS_SILENT = 660    # s without a status line from the syslog server (sent every 5 min)
RUNNING = {'running', 'paused', 'holding_at_end'}
PRESS = {'pressed': 'pressed', 'low': 'pressed', 'released': 'released', 'high': 'released',
         'clicked': 'clicked', 'held': 'held', 'low held': 'held'}

slug = lambda s: re.sub(r'[^a-z0-9]+', '_', s.lower()).strip('_')
pct = lambda v: round(v * 100 / 254) if v < 254 else 100
iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat(timespec='seconds')


def direct(raw, ip, now):
    """A syslog packet straight from the controller -> the same line a syslog server would forward. Stamped on arrival."""
    s = re.sub(r'^<\d+>(1 )?', '', raw.decode('utf-8', 'replace')).strip('\x00\r\n ')
    s = re.sub(rf'^[A-Z][a-z]{{2}} [ \d]\d \d\d:\d\d:\d\d (?:{re.escape(ip)} )?', '', s)      # its own clock and address, if it sends them
    return f'{datetime.fromtimestamp(now).astimezone().isoformat()} {ip} {s}'


class Bridge:
    def __init__(self, publish, conf, commands=False, dimming=False, saved=None, now=time.time):
        self.pub, self.now = publish, now
        self.conf = conf                               # see settings.py
        self.areas = {k: dict(v) for k, v in conf['areas'].items()}
        self.dmx = conf['dmx']; self.dmx_soon = False  # DMX lights: read back from the controller's own output
        self.groups = conf['groups']                   # DALI groups that span several areas
        self.drives = conf['timelines']                # timelines that light fittings but are not a room's ON/OFF pair
        self.flag = conf['room_flag']                  # e.g. "ROOM ": prefix of timelines that only record "this room is on"
        self.silent = conf['silent_minutes'] * 60      # without a line for this long, the controller counts as silent
        self.commands, self.dimming = commands, dimming
        self.remotes = {}
        s = saved or {}
        self.levels = dict(s.get('levels', {}))        # "Downstairs/39" -> 0..254
        self.area_level = {k: v for k, v in s.get('area_level', {}).items() if k in self.areas or self.flag}
        self.count = Counter(s.get('count', {}))
        self.pressed = dict(s.get('pressed', {}))      # switch -> time of its last press
        self.receipts = {}                             # state key -> [last received, repeats since it changed]
        self.triggers, self.timelines, self.names, self.fault = {}, {}, {}, {}
        self.recent_rooms, self.recent_triggers = [], []
        self.last_line = s.get('last_line', 0); self.last_status = 0; self.status = {}
        self.sent, self.dirty, self.discovered = {}, {}, {}
        self.poll_soon = False; self.api_ok = None; self.reject = ''
        self.unresolved = Counter(); self.started = now()

    def save(self):
        return dict(pressed=self.pressed, levels=self.levels, area_level=self.area_level, count=dict(self.count), last_line=self.last_line)

    # ---- publishing: states are held as "dirty" and flushed twice a second, so a moving slider cannot flood HA
    def state(self, key, value):
        """Record a received value. Unchanged values are counted as repeats and not published."""
        t = self.now(); value = value if isinstance(value, str) else json.dumps(value)
        r = self.receipts.setdefault(key, [t, 0]); r[0] = t
        if self.dirty.get(key, self.sent.get(key)) == value:
            r[1] += 1; self.count['repeats'] += 1; return False
        r[1] = 0; self.dirty[key] = value; return True

    def flush(self):
        for k, v in self.dirty.items():
            if self.sent.get(k) != v: self.pub(f'{BASE}/{k}', v, True); self.sent[k] = v
        self.dirty = {}

    def resend(self):
        """After a (re)connect or a Home Assistant restart."""
        for t, v in self.discovered.items(): self.pub(t, v, True)
        for k, v in self.sent.items(): self.pub(f'{BASE}/{k}', v, True)

    def entity(self, kind, uid, name, device, **cfg):
        did, dname, model = device
        cfg |= dict(name=name, unique_id=f'pharos_{uid}', default_entity_id=f'{kind}.pharos_{uid}',
                    availability_topic=f'{BASE}/bridge',
                    device=dict(identifiers=[f'pharos_{did}'], name=dname, model=model, manufacturer='Pharos')
                    | ({'via_device': 'pharos_controller'} if did != 'controller' else {}))
        topic, body = f'{DISC}/{kind}/pharos_{uid}/config', json.dumps(cfg)
        if self.discovered.get(topic) != body: self.discovered[topic] = body; self.pub(topic, body, True)

    def drop(self, kind, uid):
        topic = f'{DISC}/{kind}/pharos_{uid}/config'
        if self.discovered.get(topic) != '': self.discovered[topic] = ''; self.pub(topic, '', True)

    CTRL = ('controller', 'Pharos controller', 'TPC')

    def declare_event(self, uid, name, device):
        self.entity('event', uid, name, device, state_topic=f'{BASE}/event/{uid}', device_class='button',
                    event_types=['pressed', 'held', 'clicked', 'released'])
        self.entity('sensor', f'{uid}_last', f'{name} last pressed', device, state_topic=f'{BASE}/pressed/{uid}', device_class='timestamp', icon='mdi:light-switch')
        if uid in self.pressed: self.state(f'pressed/{uid}', iso(self.pressed[uid]))

    def event(self, uid, name, device, what, t):
        if what == 'pressed': self.pressed[uid] = max(t, self.pressed.get(uid, 0))      # late lines count here: it is a time, not a trigger
        self.declare_event(uid, name, device); self.receipts[f'event/{uid}'] = [t, 0]
        if self.now() - t > STALE_EVENT: self.count['late'] += 1; return
        self.count['events'] += 1
        self.pub(f'{BASE}/event/{uid}', json.dumps({'event_type': what}), False)   # never filtered, never retained

    def remote(self, src):
        """'BPS 1' or 'RIO 80 1' as logged -> HA device."""
        name = self.remotes.get(src, src); return (f'remote_{slug(name)}', f'Pharos {name}', src.rsplit(' ', 1)[0])

    def switch(self, src, n):
        """Entity id, name and device of a wall-switch input or a BPS button, named after what it triggers."""
        kind, text = {'EXT': ('Digital Input', f'Input {n} on any controller goes low')}.get(src, ('Digital Input', f'Input {n} on  goes low'))
        if src.startswith('BPS'): kind, text = 'BPS Button Event', f"Button {n} on {self.remotes.get(src, '').removesuffix(' (BPS)')} is pressed"
        name = next((x['name'] for _, x in sorted(self.triggers.items()) if x['type'] == kind and x['name'] and x['trigger_text'] == text), '')
        word = 'Button' if src.startswith('BPS') else 'Switch'
        if word == 'Switch': name = re.sub(r'\s+(ON|OFF)$', '', name)
        return (f"{slug(src)}_{'button' if word == 'Button' else 'input'}_{n}", f'{word} {n} {name}'.strip(), self.CTRL if src == 'EXT' else self.remote(src))

    # ---- what exists on the controller (polled)
    def set_triggers(self, lst):
        self.triggers = {t['num']: dict(t, acts=[a['text'] for a in t['actions']],
                                        conds=[c['text'] for c in t['conditions']]) for t in lst}
        found = {}; F = re.escape(self.flag)
        for n, t in sorted(self.triggers.items()):
            if t['type'] != 'Digital Input' or not self.flag: continue
            for a in t['acts']:
                if m := re.match(rf'(Start|Release) {F}(.+?)( in .*)?$', a):
                    found.setdefault(m[2].strip(), {}).setdefault('on' if m[1] == 'Start' else 'off', n)
                    if m[1] == 'Start':
                        for b in t['acts']:
                            if (k := re.match(rf'Start (?!{F})(.+) ON$', b)): found[m[2].strip()]['timeline'] = k[1]
        for room, f in found.items(): self.areas.setdefault(room, {'bus': None, 'group': None, 'fittings': []}).update(f)
        for a in self.areas.values():
            a.pop('dim', None)
            for n, t in self.triggers.items():
                if t['type'] == 'Touch Slider Move' and a['group'] is not None and not t['conds'] and any(
                        x.startswith(f"Set level of group {a['group']} on {a['bus']} from variable 1") for x in t['acts']):
                    a['dim'] = n
        self.discover_areas()
        rio = next((k for k in self.remotes if k.startswith('RIO 80')), None); bps = next((k for k in self.remotes if k.startswith('BPS')), None)
        for t in self.triggers.values():
            if m := re.match(r'(Input|Button) (\d+) on (any controller|.*?) (goes low|is pressed)$', t['trigger_text']):
                src = {'Digital Input': 'EXT' if m[3] == 'any controller' else rio, 'BPS Button Event': bps}.get(t['type'])
                if src: self.declare_event(*self.switch(src, m[2]))
        for n, t in self.triggers.items():
            if self.commands and t['type'] not in ('Touch Slider Move', 'Startup', 'Touch Activity', 'Touch Keypad Code'):
                self.entity('button', f'trigger_{n}', f"{n} {t['name'] or t['trigger_text']}"[:90],
                            ('triggers', 'Pharos triggers', 'Project triggers'), command_topic=f'{BASE}/cmd/trigger',
                            payload_press=json.dumps({'num': n}), enabled_by_default=False)
            else: self.drop('button', f'trigger_{n}')

    def relay(self, bus, n):
        return self.conf['relay_marker'].lower() in self.names.get(f'{bus}/{n}', '').lower()       # on/off only, told apart by name

    def discover_areas(self):
        for name, a in self.areas.items():
            u = slug(name); dev = (f'area_{u}', f"Pharos {a.get('label', name)}", 'Lighting area')
            if self.commands and a.get('on') and a.get('off'):
                self.drop('binary_sensor', f'{u}_lights')
                dim = dict(brightness_state_topic=f'{BASE}/area/{u}/level', brightness_scale=254,
                           brightness_command_topic=f'{BASE}/cmd/area/{u}/level',
                           on_command_type='brightness') if self.dimming and a.get('dim') else {}
                self.entity('light', f'{u}_lights', 'Lights', dev, state_topic=f'{BASE}/area/{u}/state',
                            command_topic=f'{BASE}/cmd/area/{u}/set', json_attributes_topic=f'{BASE}/area/{u}/info', **dim)
            else:
                self.drop('light', f'{u}_lights')
                self.entity('binary_sensor', f'{u}_lights', 'Lights', dev, state_topic=f'{BASE}/area/{u}/state', json_attributes_topic=f'{BASE}/area/{u}/info')
            if a['fittings'] and all(self.relay(a['bus'], n) for n in a['fittings']): self.drop('sensor', f'{u}_level')
            else: self.entity('sensor', f'{u}_level', 'Level sent', dev, state_topic=f'{BASE}/area/{u}/level',
                        value_template='{{ (value|int * 100 / 254)|round|int }}', unit_of_measurement='%')
            if name in self.area_level: self.show_area(name)

    def set_dali(self, bus, d):
        seen = set()
        for b in d.get('ballast_status', []):
            n = b['address']; seen.add(n); key = f'{bus}/{n}'; self.names[key] = b['user_name'].strip()
            self.fault[key] = b['status'] != 'OK'
            self.fitting(key)
        for k in [k for k in self.names if k.startswith(bus + '/') and int(k.split('/')[1]) not in seen]:
            self.fault[k] = True    # was listed, now gone from the controller
        self.discover_areas()       # names are known now, so relays can be told apart
        bad = [f"{k.split('/')[1]} {self.names[k]}" for k, f in sorted(self.fault.items()) if f and k.startswith(bus + '/')]
        u = slug(bus); dev = (f'dali_{u}', f'Pharos DALI {bus}', 'DALI bus')
        self.entity('binary_sensor', f'dali_{u}_fault', 'Fitting fault', dev, state_topic=f'{BASE}/dali/{u}/fault', device_class='problem',
                    json_attributes_topic=f'{BASE}/dali/{u}/faults', entity_category='diagnostic')
        self.entity('binary_sensor', f'dali_{u}_online', 'Bus online', dev, state_topic=f'{BASE}/dali/{u}/online',
                    device_class='connectivity', entity_category='diagnostic')
        self.state(f'dali/{u}/fault', 'ON' if bad or d.get('errors') else 'OFF')
        self.state(f'dali/{u}/faults', {'fittings': bad, 'errors': [str(e) for e in d.get('errors', [])], 'fittings_known': len(seen)})
        self.state(f'dali/{u}/online', 'ON' if d.get('online') else 'OFF')

    def fitting(self, key):
        """One sensor per DALI fitting, on its area's device (or the bus's, if its area is unknown)."""
        bus, n = key.split('/'); u = f'{slug(bus)}_{n}'
        area = next((k for k, a in self.areas.items() if a['bus'] == bus and int(n) in a['fittings']), None)
        dev = (f'area_{slug(area)}', f"Pharos {self.areas[area].get('label', area)}", 'Lighting area') if area else (f'dali_{slug(bus)}', f'Pharos DALI {bus}', 'DALI bus')
        self.entity('sensor', f'fitting_{u}', f"Fitting {n} {self.names.get(key, '')}".strip(), dev, state_topic=f'{BASE}/fitting/{u}/level', entity_category='diagnostic',
                    **(dict(value_template="{{ 'On' if value|int else 'Off' }}") if self.relay(bus, n) else
                       dict(value_template='{{ (value|int * 100 / 254)|round|int }}', unit_of_measurement='%')))
        if key in self.levels: self.state(f'fitting/{u}/level', str(self.levels[key]))

    def set_timelines(self, lst):
        for t in lst:
            name = t['name'].strip(); self.timelines[name] = t['num']
            if self.flag and name.startswith(self.flag):     # used only until a level is seen
                room = name[len(self.flag):]
                if room in self.areas and room not in self.area_level and t['state'] != 'none':
                    self.set_area(room, 254 if t['state'] in RUNNING else 0, fittings=False)
                continue
            u = f"timeline_{t['num']}"
            self.entity('binary_sensor', u, name, ('timelines', 'Pharos timelines', 'Project timelines'), state_topic=f'{BASE}/{u}/state',
                        device_class='running', enabled_by_default=any(fnmatch.fnmatchcase(name, p) for p in self.conf['show_timelines']))
            self.state(f'{u}/state', 'ON' if t['state'] in RUNNING else 'OFF')

    def set_remotes(self, lst):
        for d in lst:
            name = d['name_with_type']; u = slug(name); src = f"{d['type']} {d['num']}"; self.remotes[src] = name
            self.entity('binary_sensor', f'{u}_online', 'Online', self.remote(src),
                        state_topic=f'{BASE}/remote/{u}/online', device_class='connectivity')
            self.state(f'remote/{u}/online', 'ON' if d['online'] else 'OFF')

    def set_project(self, d):
        self.entity('sensor', 'project', 'Project file', self.CTRL, state_topic=f'{BASE}/controller/project', entity_category='diagnostic')
        self.state('controller/project', d.get('filename', '?'))

    def set_dmx(self, d, universe=1):
        """Live channel values (0-255). These are what the controller is really sending, whatever caused it."""
        if d.get('disabled') or not d.get('channels'): return
        for name, r in self.dmx.items():
            if r['universe'] != universe: continue
            v = {n: int(c) for n in range(r['first'], r['last'] + 1) if (c := d['channels'][n - 1].strip())}
            if not v: continue
            u = f'dmx_{slug(name)}'; dev = (u, f"Pharos {r.get('label', name)}", 'DMX lights'); top = round(max(v.values()) * 100 / 255)
            self.entity('binary_sensor', f'{u}_lights', 'Lights', dev, state_topic=f'{BASE}/{u}/state', json_attributes_topic=f'{BASE}/{u}/info')
            self.entity('sensor', f'{u}_level', 'Level', dev, state_topic=f'{BASE}/{u}/level', unit_of_measurement='%')
            self.state(f'{u}/state', 'ON' if max(v.values()) else 'OFF'); self.state(f'{u}/level', str(top))
            self.state(f'{u}/info', ({'level_sent': f'{top}%'} if top else {}) | {'lights_on': sum(x > 0 for x in v.values()), 'lights': len(v), 'channels': v})

    # ---- levels
    def show_area(self, name):
        v = self.area_level[name]; u = slug(name)
        self.state(f'area/{u}/state', 'ON' if v else 'OFF'); self.state(f'area/{u}/level', str(v))
        a = self.areas[name]; dimmable = not (a['fittings'] and all(self.relay(a['bus'], n) for n in a['fittings']))
        self.state(f'area/{u}/info', {'level_sent': f'{pct(v)}%'} if v and dimmable else {})      # shown beside On

    def set_area(self, name, level, fittings=True):
        self.area_level[name] = level; self.show_area(name); a = self.areas[name]
        if fittings:
            for n in a['fittings']: self.set_fitting(f"{a['bus']}/{n}", level)

    def set_fitting(self, key, level):
        self.levels[key] = level; self.fitting(key)

    def on_level(self, kind, num, level, t):
        self.recent_rooms = [r for r in self.recent_rooms if t - r[0] <= ROOM_WINDOW]
        self.recent_triggers = [r for r in self.recent_triggers if t - r[0] <= TRIGGER_WINDOW]
        acts = [x for _, n in self.recent_triggers for x in self.triggers.get(n, {}).get('acts', [])]
        if kind == 'Fixture':
            hits = [bus for _, bus, fittings, lv in self.recent_rooms if num in fittings and level == lv]
            if not hits:                       # only one floor has this address?
                buses = {k.split('/')[0] for k in self.names if k.endswith(f'/{num}')}
                hits = list(buses) if len(buses) == 1 else []
            for b in set(hits):
                self.set_fitting(f'{b}/{num}', level)
                for r, a in self.areas.items():     # some areas are only ever logged per fitting
                    if a['bus'] == b and a['fittings'] and num == a['fittings'][-1] and all(
                            self.levels.get(f'{b}/{n}') == level for n in a['fittings']): self.set_area(r, level, False)
        elif kind == 'Group':
            hits = {m[1] for x in acts if (m := re.match(rf'Set level of group {num} on (.+?) (?:to|from) ', x))}
            if not hits:
                buses = {a['bus'] for a in self.areas.values() if a['group'] == num}
                hits = buses if len(buses) == 1 else set()
            known = [r for r, a in self.areas.items() if a['group'] == num and a['bus'] in hits]
            for r in known: self.set_area(r, level)
            for b in hits:
                if span := self.groups.get(f'{b}/{num}'):
                    known.append(num)
                    for n in span: self.set_fitting(f'{b}/{n}', level)
                    for r, a in self.areas.items():     # an area counts as on if any of its fittings are
                        if a['bus'] == b and set(a['fittings']) & set(span): self.set_area(r, max(self.levels.get(f'{b}/{n}', 0) for n in a['fittings']), False)
            if hits and not known: hits = set()      # a group whose members we do not know
        else:
            hits = {m[1] for x in acts if (m := re.match(r'Set level of all ballasts on (.+?) (?:to|from) ', x))}
            for r, a in self.areas.items():
                if a['bus'] in hits: self.set_area(r, level)
            for k in self.names:
                if k.split('/')[0] in hits: self.set_fitting(k, level)
        if not hits: self.count['unresolved'] += 1; self.unresolved[f'{kind} {num}'] += 1

    # ---- log lines
    LINE = re.compile(r'(\S+) (\d+\.\d+\.\d+\.\d+) (.*)$')

    def line(self, raw):
        m = self.LINE.match(raw.strip())
        if not m: return self.count.update(['unparsed'])
        try: t = datetime.fromisoformat(m[1]).timestamp()
        except ValueError: return self.count.update(['unparsed'])
        if m[3].startswith('STATUS '): return self.on_status(m[3][7:])
        self.count['messages'] += 1; self.last_line = max(self.last_line, t)
        s = m[3].removeprefix('TPC ')
        if m := re.match(r'ACTION Set DALI Level: (Fixture|Group|All) ?(\d*) at (\d+)', s):
            return self.on_level(m[1], int(m[2] or 0), int(m[3]), t)
        if m := re.match(r'ACTION (Start|Release) Timeline (.*)', s):
            name, start = m[2].strip(), m[1] == 'Start'; self.poll_soon = True
            if self.flag and name.startswith(self.flag): return
            if start and (k := re.match(r'(.*) (ON|OFF)$', name)):
                room = next((r for r, a in self.areas.items() if a.get('timeline') == k[1]), None)
                if room:
                    a, lv = self.areas[room], 254 if k[2] == 'ON' else 0
                    self.recent_rooms.append((t, a['bus'], a['fittings'], lv)); self.set_area(room, lv, fittings=False)
            if start and (d := self.drives.get(name)): self.recent_rooms.append((t, d['bus'], d['fittings'], d['level']))
            if name in self.timelines: self.state(f'timeline_{self.timelines[name]}/state', 'ON' if start else 'OFF')
            return
        if s.startswith('ACTION Release All'): self.poll_soon = True; return
        if m := re.match(r'(?:Trigger (\d+) \((?!Activity\))|ACTION Enqueue Trigger: (\d+)|Web API \(.*?\): Enqueue trigger (\d+))', s):
            self.dmx_soon = True; return self.recent_triggers.append((t, int(m[1] or m[2] or m[3])))      # "Activity" is only the idle timer
        if s.startswith('CONDITION '): self.reject = s[10:]; return
        if m := re.match(r'Trigger (\d+) rejected', s):
            n = int(m[1]); self.recent_triggers = [r for r in self.recent_triggers if r[1] != n]
            self.entity('sensor', 'last_rejected', 'Last rejected trigger', self.CTRL, state_topic=f'{BASE}/controller/rejected',
                        json_attributes_topic=f'{BASE}/controller/rejected_why', entity_category='diagnostic')
            self.state('controller/rejected', f"{n} {self.triggers.get(n, {}).get('name', '')}".strip())
            return self.state('controller/rejected_why', {'reason': self.reject, 'at': iso(t)})
        if m := re.match(r'(EXT|RIO [\d ]+?) Digital input (\d+) is (.*)', s):
            if m[3] not in PRESS: self.count['key_repeats'] += 1; return       # "low repeat": auto-repeat while held
            return self.event(*self.switch(m[1], m[2]), PRESS[m[3]], t)
        if m := re.match(r'BPS (\d+) button (\d+) (\w+)', s):
            if m[3] not in PRESS: self.count['key_repeats'] += 1; return
            return self.event(*self.switch(f'BPS {m[1]}', m[2]), PRESS[m[3]], t)
        if m := re.match(r'TPC button (.+) (pressed|released|clicked|held)$', s):
            return self.event(f'touch_{slug(m[1])}', f'Touch {m[1]}', self.CTRL, m[2], t)
        if m := re.match(r'TPC slider (.+) at (\d+)$', s):
            u = slug(m[1])
            self.entity('sensor', f'slider_{u}', f'Slider {m[1]}', self.CTRL, state_topic=f'{BASE}/slider/{u}', entity_category='diagnostic',
                        value_template='{{ (value|int * 100 / 255)|round|int }}', unit_of_measurement='%')
            return self.state(f'slider/{u}', m[2])
        if m := re.match(r'Temperature input: ([\d.]+)', s):
            self.entity('sensor', 'temperature', 'Temperature', self.CTRL, state_topic=f'{BASE}/controller/temperature',
                        device_class='temperature', unit_of_measurement='°C', entity_category='diagnostic')
            return self.state('controller/temperature', m[1])

    def on_status(self, body):
        try: self.status = json.loads(body)
        except ValueError: return self.count.update(['unparsed'])
        self.last_status = self.now(); self.health()

    # ---- health: called once a minute
    def health(self):
        t = self.now(); C, S = self.CTRL, ('syslog', 'Pharos syslog server', 'rsyslog')
        diag = dict(entity_category='diagnostic')
        self.entity('binary_sensor', 'messages_arriving', 'Messages arriving', C, state_topic=f'{BASE}/controller/arriving', device_class='connectivity', **diag)
        self.entity('binary_sensor', 'api_reachable', 'API reachable', C, state_topic=f'{BASE}/controller/api', device_class='connectivity', **diag)
        self.entity('sensor', 'last_message', 'Last message', C, state_topic=f'{BASE}/controller/last_message', device_class='timestamp', **diag)
        for k, n in (('messages', 'Messages received'), ('repeats', 'Repeats filtered'), ('unresolved', 'Levels not matched to a floor')):
            self.entity('sensor', f'count_{k}', n, C, state_topic=f'{BASE}/controller/counts', state_class='total_increasing',
                        value_template='{{ value_json.%s }}' % k, enabled_by_default=k != 'unresolved', **diag)
        self.state('controller/arriving', 'ON' if t - max(self.last_line, self.started) < self.silent else 'OFF')
        if self.api_ok is not None: self.state('controller/api', 'ON' if self.api_ok else 'OFF')
        if self.last_line: self.state('controller/last_message', iso(self.last_line))
        if self.conf['syslog_reports']:
            self.entity('binary_sensor', 'syslog_server', 'Reporting', S, state_topic=f'{BASE}/syslog/reporting', device_class='connectivity')
            if t - max(self.last_status, self.started) < STATUS_SILENT:
                if self.last_status: self.state('syslog/reporting', 'ON')      # just started: leave the previous state until a report is due
            else: self.state('syslog/reporting', 'OFF')
        if self.status:
            self.entity('sensor', 'syslog_disk_free', 'Disk free', S, state_topic=f'{BASE}/syslog/status', unit_of_measurement='%',
                        value_template='{{ value_json.disk_free_pct }}')
            self.entity('sensor', 'syslog_log_age', 'Log last written', S, state_topic=f'{BASE}/syslog/status', unit_of_measurement='min',
                        value_template='{{ (value_json.log_age_s / 60)|round|int }}')
            self.entity('binary_sensor', 'syslog_rsyslog', 'rsyslog running', S, state_topic=f'{BASE}/syslog/status', device_class='running',
                        value_template="{{ 'ON' if value_json.rsyslog == 'active' else 'OFF' }}")
            self.state('syslog/status', self.status)
        self.state('controller/counts', {'messages': self.count['messages'], 'repeats': self.count['repeats'], 'unresolved': self.count['unresolved']})
        self.entity('sensor', 'health', 'Lighting system', C, state_topic=f'{BASE}/controller/health', icon='mdi:heart-pulse')
        p = self.problems(); self.state('controller/health', ('Problem: ' + ', '.join(p))[:250] if p else 'All OK')
        self.pub(f'{BASE}/receipts', json.dumps({k: {'last': iso(r[0]), 'repeats': r[1]} for k, r in sorted(self.receipts.items())}), True)

    def problems(self):
        """Plain list of what is wrong with the lighting system, from the states already worked out."""
        S = lambda k: self.dirty.get(k, self.sent.get(k)); st = self.status; p = []
        if S('controller/api') == 'OFF': p.append('controller not answering')
        if S('controller/arriving') == 'OFF': p.append('no messages from the Pharos')
        p += [f'{n} offline' for n in self.remotes.values() if S(f'remote/{slug(n)}/online') == 'OFF']
        for b in sorted({k.split('/')[0] for k in self.names}):
            if S(f'dali/{slug(b)}/online') == 'OFF': p.append(f'{b} DALI bus offline')
            if S(f'dali/{slug(b)}/fault') == 'ON': p.append(f'{b} fitting fault')
        if S('syslog/reporting') == 'OFF': p.append('syslog server not reporting')
        elif st:
            if st.get('rsyslog') != 'active': p.append('rsyslog stopped')
            if st.get('log_age_s', 0) > self.silent: p.append('log file not being written')
            if st.get('disk_free_pct', 100) < 30: p.append('syslog disk filling up')
        return p

    # ---- commands: topic below pharos/cmd/ -> (HTTP path, JSON body)
    def command(self, topic, payload):
        if not self.commands: raise ValueError('commands are switched off in the add-on settings')
        if topic.startswith('area/'):
            _, u, what = topic.split('/'); a = next((a for n, a in self.areas.items() if slug(n) == u), None)
            if not a: raise ValueError(f'unknown area {u}')
            if what == 'level':
                v = int(payload)
                if not (self.dimming and a.get('dim')): raise ValueError(f'{u} cannot be dimmed')
                if not 0 <= v <= 254: raise ValueError('level must be 0-254')
                return '/api/trigger', {'num': a['dim'], 'var': str(v)}
            n = a.get({'ON': 'on', 'OFF': 'off'}.get(payload, ''))
            if not n: raise ValueError(f'{u}: bad command {payload!r}')
            # conditions off: "off" must work even when a slider, not the wall switch, turned the room on
            return '/api/trigger', {'num': n, 'conditions': False}
        d = json.loads(payload)
        if topic == 'trigger':
            if int(d['num']) not in self.triggers: raise ValueError(f"no trigger {d['num']}")
            return '/api/trigger', {'num': int(d['num'])} | ({'var': str(d['var'])} if 'var' in d else {}) | \
                ({'conditions': bool(d['conditions'])} if 'conditions' in d else {})
        if topic == 'timeline':
            if int(d['num']) not in self.timelines.values(): raise ValueError(f"no timeline {d['num']}")
            if d['action'] not in ('start', 'release', 'toggle', 'pause', 'resume'): raise ValueError(f"bad action {d['action']}")
            return '/api/timeline', {'num': int(d['num']), 'action': d['action']}
        raise ValueError(f'unknown command {topic}')
