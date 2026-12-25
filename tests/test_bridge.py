"""python3 tests/test_bridge.py   (needs pyyaml). An invented building: two floors, one meeting room, one relay, eight DMX lights."""
import json, pathlib, sys
from datetime import datetime
ROOT = pathlib.Path(__file__).parents[1]; sys.path.insert(0, str(ROOT / 'pharos_bridge/app'))
import yaml, settings
from bridge import Bridge, direct

SITE = dict(room_flag='ROOM ', show_timelines=['Evening *'], syslog_reports=True,
            areas={'Meeting Room': dict(bus='Ground Floor', group=1, fittings=[1, 2], label='Boardroom'),
                   'Studio': dict(bus='First Floor', group=1, fittings=[1, 2]),
                   'Yard': dict(bus='Ground Floor', group=2, fittings=[9], on=30, off=31)},
            timelines={'Evening Scene': dict(bus='First Floor', fittings=[1, 2], level=128)},
            groups={'Ground Floor/5': [1, 2, 3]}, dmx={'Stage': dict(first=1, last=8)})
act = lambda *a: [{'text': x} for x in a]
trig = lambda n, name, kind, text, *a: dict(num=n, name=name, type=kind, trigger_text=text, conditions=[], actions=act(*a))
TRIGGERS = [
    trig(1, '', 'Startup', 'At startup'),
    trig(21, 'Meeting Room ON', 'Digital Input', 'Input 1 on any controller goes low', 'Start ROOM Meeting Room', 'Start Meeting Room ON'),
    trig(22, 'Meeting Room OFF', 'Digital Input', 'Input 1 on any controller goes low', 'Release ROOM Meeting Room in 0s', 'Start Meeting Room OFF'),
    trig(30, 'Yard on', 'At Time', 'At sunset', 'Set level of group 2 on Ground Floor to 254 in 0.0s'),
    trig(31, 'Yard off', 'At Time', '22:00:00 every day', 'Set level of group 2 on Ground Floor to 0 using last fade time'),
    trig(40, 'Meeting Room fader', 'Touch Slider Move', 'Slider "Meeting" is moved', 'Set level of group 1 on Ground Floor from variable 1 in 0s'),
    trig(41, 'All off', 'BPS Button Event', 'Button 8 on Entrance is pressed', 'Set level of all ballasts on Ground Floor to 0 using last fade time'),
    trig(42, 'Wide', 'Touch Button Event', 'Button "Wide" is clicked on any device', 'Set level of group 5 on Ground Floor to 254 in 0.0s')]
ballast = lambda n, name, ok='OK': dict(address=n, user_name=name, status=ok)
DALI = {'Ground Floor': dict(online=True, errors=[], ballast_status=[ballast(1, 'Meeting'), ballast(2, 'Meeting'), ballast(3, 'Lobby'), ballast(9, 'Yard (Relay)')]),
        'First Floor': dict(online=True, errors=[], ballast_status=[ballast(1, 'Studio'), ballast(2, 'Studio')])}
TIMELINES = [dict(num=1, name='Meeting Room ON', state='none'), dict(num=2, name='Meeting Room OFF', state='none'),
             dict(num=3, name='ROOM Meeting Room', state='running'), dict(num=4, name='Evening Scene', state='released')]
T = 1750000000.0; clock = [T]; out = []

def make(site=SITE, **k):
    out.clear(); clock[0] = T; b = Bridge(lambda *a: out.append(a), settings.check(site), now=lambda: clock[0], **k)
    b.set_remotes([dict(name='Entrance', name_with_type='Entrance (BPS)', type='BPS', num=1, online=True)]); b.set_triggers(TRIGGERS)
    for bus, d in DALI.items(): b.set_dali(bus, d)
    b.set_timelines(TIMELINES); b.flush(); return b
def say(b, *lines, at=0):
    for x in lines: b.line(f'{datetime.fromtimestamp(T + at).astimezone().isoformat()} 192.0.2.30 TPC {x}')
    b.flush()
events = lambda: [p for p in out if p[0].startswith('pharos/event/')]
def refused(b, *a):
    try: b.command(*a)
    except (ValueError, KeyError): return True
found = lambda b: {k.split('/')[2]: json.loads(v) for k, v in b.discovered.items() if v}

def test_rooms_are_found():
    b = make(); a = b.areas['Meeting Room']
    assert (a['on'], a['off'], a['timeline'], a['dim']) == (21, 22, 'Meeting Room', 40)
    assert b.sent['area/meeting_room/state'] == 'ON', 'marker timeline is used until a level is seen'
    d = found(b); assert d['pharos_meeting_room_lights']['device']['name'] == 'Pharos Boardroom'
    assert 'pharos_yard_level' not in d and 'unit_of_measurement' not in d['pharos_fitting_ground_floor_9'], 'relays have no level'
    assert d['pharos_timeline_4']['enabled_by_default'] and not d['pharos_timeline_1']['enabled_by_default'] and 'pharos_timeline_3' not in d

def test_the_floor_comes_from_the_trigger():
    b = make(); say(b, 'Trigger 40 (Touch Slider Move): Meeting', 'ACTION Set DALI Level: Group 1 at 100')
    assert b.area_level['Meeting Room'] == 100 and 'Studio' not in b.area_level and b.sent['area/meeting_room/info'] == '{"level_sent": "39%"}'
    say(b, 'ACTION Set DALI Level: Group 1 at 100'); assert b.receipts['area/meeting_room/level'][1] == 1, 'repeats are counted'
    b = make(); say(b, 'ACTION Set DALI Level: Group 1 at 100'); assert b.unresolved == {'Group 1': 1}, 'ambiguous levels are never guessed'

def test_timelines_and_shared_groups():
    b = make(); say(b, 'ACTION Start Timeline Evening Scene', 'ACTION Set DALI Level: Fixture 1 at 128', 'ACTION Set DALI Level: Fixture 2 at 128')
    assert b.area_level['Studio'] == 128 and b.sent['timeline_4/state'] == 'ON' and 'Ground Floor/1' not in b.levels
    say(b, 'Trigger 42 (Touch Button): Wide', 'ACTION Set DALI Level: Group 5 at 254'); assert b.area_level['Meeting Room'] == 254 and b.levels['Ground Floor/3'] == 254
    say(b, 'Trigger 41 (BPS): Entrance', 'ACTION Set DALI Level: All at 0'); assert b.area_level['Meeting Room'] == b.area_level['Yard'] == 0 and b.area_level['Studio'] == 128

def test_presses():
    b = make(); say(b, 'BPS 1 button 8 pressed', 'BPS 1 button 8 pressed', 'EXT Digital input 1 is low'); assert len(events()) == 3, 'identical presses all count'
    clock[0] = T + 600; n = len(events()); say(b, 'BPS 1 button 8 pressed', at=5); assert len(events()) == n, 'a late line fires nothing'
    assert datetime.fromisoformat(b.sent['pressed/bps_1_button_8']).timestamp() == T + 5, 'but it updates the time of the last press'
    say(b, 'BPS 1 button 8 pressed', at=-50); assert b.pressed['bps_1_button_8'] == T + 5; assert make(saved=b.save()).pressed == b.pressed

def test_commands():
    assert refused(make(), 'trigger', '{"num": 30}'), 'off by default'
    b = make(commands=True)
    assert b.command('trigger', '{"num": 30}') == ('/api/trigger', {'num': 30}) and b.command('area/yard/set', 'OFF') == ('/api/trigger', {'num': 31, 'conditions': False})
    assert b.command('timeline', '{"num": 4, "action": "start"}') == ('/api/timeline', {'num': 4, 'action': 'start'})
    for bad in (('trigger', '{"num": 999}'), ('area/yard/set', 'x'), ('area/meeting_room/level', '100'), ('area/nowhere/set', 'ON'), ('output', '{}')): assert refused(b, *bad), bad
    assert make(commands=True, dimming=True).command('area/meeting_room/level', '100') == ('/api/trigger', {'num': 40, 'var': '100'})

def test_dmx():
    b = make(); say(b, 'Trigger 2 (Activity): Inactive'); assert not b.dmx_soon
    say(b, 'Trigger 42 (Touch Button): Wide'); assert b.dmx_soon
    d = {'disabled': False, 'channels': ['0'] * 6 + ['128', '255'] + [' '] * 504}; b.set_dmx(d, 2); b.flush(); assert 'dmx_stage/state' not in b.sent, 'another universe'
    b.set_dmx(d); b.flush(); assert (b.sent['dmx_stage/state'], b.sent['dmx_stage/level'], json.loads(b.sent['dmx_stage/info'])['lights_on']) == ('ON', '100', 2)

def test_health():
    b = make(); b.api_ok = True; b.health(); b.flush(); assert b.problems() == [], 'no false alarm at start'
    b = make(); say(b, 'Trigger 2 (Activity): Inactive'); b.api_ok = True; b.health(); b.flush(); assert b.sent['controller/health'] == 'All OK'
    clock[0] = T + 700; b.health(); b.flush(); assert b.problems() == ['no messages from the Pharos', 'syslog server not reporting']
    b = make(SITE | {'syslog_reports': False}); say(b, 'Trigger 2 (Activity): Inactive'); clock[0] = T + 3600; b.health(); assert b.problems() == ['no messages from the Pharos'], 'reports are optional'
    b.set_dali('First Floor', DALI['First Floor'] | {'ballast_status': [ballast(1, 'Studio')]}); assert 'First Floor fitting fault' in b.problems(), 'a fitting that disappears is a fault'

def test_no_settings():
    b = make({}); say(b, 'EXT Digital input 1 is low', 'ACTION Set DALI Level: Fixture 3 at 254', 'ACTION Set DALI Level: Fixture 1 at 254')
    assert len(events()) == 1 and b.levels == {'Ground Floor/3': 254} and not b.areas, 'only the address found on one floor is matched'

def test_direct_syslog():
    want = f'{datetime.fromtimestamp(T).astimezone().isoformat()} 192.0.2.30 TPC BPS 1 button 8 pressed'
    for raw in (b'<14>TPC BPS 1 button 8 pressed', b'<14>TPC BPS 1 button 8 pressed\n\x00', b'<14>Jun  5 16:26:40 192.0.2.30 TPC BPS 1 button 8 pressed', b'<172>Dec 25 16:26:40 192.0.2.30 TPC BPS 1 button 8 pressed\n\x00', b'TPC BPS 1 button 8 pressed'):
        assert direct(raw, '192.0.2.30', T) == want, raw
    b = make(); b.line(want); assert len(events()) == 1

def test_settings():
    c = settings.check(yaml.safe_load(open(ROOT / 'areas.example.yaml'))); assert (c['areas']['Meeting Room']['on'], c['areas']['Meeting Room']['off']) == (21, 22), 'bare on/off'
    for bad in ({'area': {}}, {'areas': {'X': {'fitings': [1]}}}, {'dmx': {'X': {'first': 1}}}, {'dmx': {'X': {'first': 9, 'last': 1}}}, ['x']):
        try: settings.check(bad)
        except ValueError: continue
        raise AssertionError(bad)

for name, f in list(globals().items()):
    if name.startswith('test_'): f(); print('ok', name[5:].replace('_', ' '))
