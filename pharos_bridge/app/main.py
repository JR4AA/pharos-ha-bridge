import http.client, json, logging, os, queue, signal, socket, socketserver, threading, time, urllib.request
import paho.mqtt.client as mqtt
from bridge import BASE, DISC, Bridge, direct
import settings

DATA = os.environ.get('DATA_DIR', '/data')
O = json.load(open(f'{DATA}/options.json')); SAVED = f'{DATA}/state.json'
logging.basicConfig(level=O['log_level'].upper(), format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('pharos'); lock = threading.RLock(); cmds = queue.Queue(maxsize=50); stop = threading.Event()

def api(path, body=None):
    r = urllib.request.Request(f"http://{O['pharos_host']}{path}", data=json.dumps(body).encode() if body else None,
                               headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(r, timeout=10) as f: raw = f.read()
    except http.client.BadStatusLine as e:
        if body and e.line.strip() in ('{}', "'{}'"): return b'{}'      # the TPC answers an accepted command with a bare {}
        raise
    return raw if body else json.loads(raw)

def broker():
    if O.get('mqtt_host'): return dict(host=O['mqtt_host'], port=O.get('mqtt_port', 1883), username=O.get('mqtt_username'), password=O.get('mqtt_password'))
    r = urllib.request.Request('http://supervisor/services/mqtt', headers={'Authorization': 'Bearer ' + os.environ['SUPERVISOR_TOKEN']})
    while True:
        try: return json.load(urllib.request.urlopen(r, timeout=10))['data']
        except OSError as e:
            log.error('Home Assistant has no MQTT login to give (%s). Restart the Mosquitto add-on, or set mqtt_host etc. Retrying in 60 s', e)
            time.sleep(60)

conf = settings.load(os.environ.get('CONFIG_DIR', '/config'), log); saved = None
try: saved = json.load(open(SAVED))
except (OSError, ValueError): pass
b = broker(); client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='pharos-bridge')
client.username_pw_set(b.get('username'), b.get('password')) if b.get('username') else None; client.will_set(f'{BASE}/bridge', 'offline', 1, True)
if b.get('ssl'): client.tls_set()
bridge = Bridge(lambda t, p, r: client.publish(t, p, qos=1, retain=r),
                conf, O['allow_commands'], O['allow_dimming'], saved)

def on_connect(c, u, f, rc, p):
    if rc.is_failure: return log.error('MQTT refused: %s', rc)
    log.info('MQTT connected'); c.subscribe([(f'{BASE}/cmd/#', 1), (f'{DISC}/status', 1)])
    with lock: bridge.resend()
    c.publish(f'{BASE}/bridge', 'online', 1, True)

def on_message(c, u, m):
    if m.topic == f'{DISC}/status':
        if m.payload == b'online':
            with lock: bridge.resend()
        return
    if m.topic.endswith('/result'): return
    if m.retain: return log.warning('Ignored a retained command on %s', m.topic)   # would re-run at every restart
    try: cmds.put_nowait((m.topic[len(BASE) + 5:], m.payload.decode()))
    except queue.Full: log.error('Command queue full, dropped %s', m.topic)

def commander():
    while True:
        topic, payload = cmds.get(); path = body = None
        try:
            with lock: path, body = bridge.command(topic, payload)
            api(path, body); res = 'sent'
        except Exception as e: res = f'failed: {e}'
        log.info('Command %s %s -> %s %s: %s', topic, payload, path, body, res)
        client.publish(f'{BASE}/cmd/result', json.dumps(dict(command=topic, payload=payload, result=res, at=time.time())), 1, False)

RELAY = (O.get('syslog_server') or '').strip()       # blank: the controller sends straight to us
refused = set()

def refuse(ip, why):
    if ip not in refused: refused.add(ip); log.warning('Ignoring log lines from %s: %s', ip, why)

def feed(line):
    log.debug('%s', line.strip())
    try:
        with lock: bridge.line(line)
    except Exception: log.exception('Failed on line %r', line)

class Packets(socketserver.BaseRequestHandler):
    """Straight from the controller, UDP. Only used when no syslog server is set, or every press would count twice."""
    def handle(self):
        ip = self.client_address[0]
        if RELAY: return refuse(ip, 'syslog_server is set, so only that is listened to')
        try: known = socket.gethostbyname(O['pharos_host'].split(':')[0])
        except OSError as e: return log.warning('Cannot look up pharos_host: %s', e)
        if ip != known: return refuse(ip, 'not the pharos_host in the settings')
        feed(direct(self.request[0], ip, time.time()))

class Lines(socketserver.StreamRequestHandler):
    """From a syslog server, TCP."""
    def handle(self):
        if self.client_address[0] != RELAY:        # Home Assistant's watchdog also connects, but sends nothing
            self.connection.settimeout(5)
            try: said = self.rfile.readline(8192)
            except OSError: said = b''
            return refuse(self.client_address[0], 'not the syslog_server in the settings') if said else None
        log.info('Syslog server connected')
        for raw in iter(lambda: self.rfile.readline(8192), b''):
            feed(raw.decode('utf-8', 'replace'))
        log.info('Syslog server disconnected')

class Server(socketserver.ThreadingTCPServer): allow_reuse_address = daemon_threads = True
UDP_PORT = int(os.environ.get('UDP_PORT', 514))

def poll(full):
    try:
        got = {'timeline': api('/api/timeline')['timelines']}
        if full:
            got |= dict(trigger=api('/api/trigger')['triggers'], remote=api('/api/remote_device')['remote_devices'], project=api('/api/project'),
                        dali=[(i['name'], api(f"/api/dali?interface={i['id']}")) for i in api('/api/dali_interface')['dali_interfaces']])
    except Exception as e:
        with lock: bridge.api_ok = False
        return log.warning('Controller API: %s', e)
    with lock:
        bridge.api_ok = True
        if full:
            bridge.set_remotes(got['remote']); bridge.set_triggers(got['trigger']); bridge.set_project(got['project'])
            for bus, d in got['dali']: bridge.set_dali(bus, d)
        bridge.set_timelines(got['timeline'])

def poll_dmx():
    for n in sorted({r['universe'] for r in conf['dmx'].values()}):
        try: d = api(f'/api/output?universe=dmx:{n}')
        except Exception as e: log.debug('DMX output: %s', e); continue
        with lock: bridge.set_dmx(d, n)

def save():
    with lock: s = json.dumps(bridge.save())
    with open(SAVED + '.tmp', 'w') as f: f.write(s)
    os.replace(SAVED + '.tmp', SAVED)

for sig in (signal.SIGTERM, signal.SIGINT): signal.signal(sig, lambda *_: stop.set())
client.on_connect, client.on_message = on_connect, on_message
client.connect_async(b['host'], int(b['port'])); client.loop_start()
poll(True)                       # know the triggers and fittings before reading any lines
srv = Server(('0.0.0.0', 5514), Lines); threading.Thread(target=srv.serve_forever, daemon=True).start()
udp = socketserver.UDPServer(('0.0.0.0', UDP_PORT), Packets); threading.Thread(target=udp.serve_forever, daemon=True).start()      # one at a time, to keep the order
threading.Thread(target=commander, daemon=True).start()
with lock: bridge.health()
log.info('Taking the log from %s; commands %s', f'the syslog server {RELAY}' if RELAY else 'the controller itself', 'on' if O['allow_commands'] else 'off')
fast_until = dmx_at = 0; full = minute = time.time(); soon = None; start = time.time()
while not stop.wait(0.5):
    t = time.time()
    with lock:
        bridge.flush()
        if bridge.poll_soon: bridge.poll_soon = False; soon = t + 3     # timelines changed: re-read once they settle
    if t - full >= 300 or (bridge.api_ok is False and t - full >= 60): full = t; soon = None; poll(True)
    elif soon and t >= soon: soon = None; poll(False)
    with lock:
        if bridge.dmx_soon: bridge.dmx_soon = False; fast_until = t + 15; dmx_at = 0       # follow the fade
    if t - dmx_at >= (2 if t < fast_until else 30): dmx_at = t; poll_dmx()
    if t - minute >= 60:
        minute = t
        with lock: bridge.health()
        save()
save(); client.publish(f'{BASE}/bridge', 'offline', 1, True).wait_for_publish(3); client.loop_stop()
