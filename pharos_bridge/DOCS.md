# Setting up Pharos Bridge

## 1. Get the Pharos log to the add-on
Turn on syslog in the controller's settings, and point it at one of these. **Changing the controller's settings can restart it and turn lights off**, so choose a quiet moment.

**Directly:** use Home Assistant's own address, and leave `syslog_server` empty. If something else on that machine already uses UDP port 514, the add-on won't start.

**Through a syslog server:** use the address of a Linux machine running rsyslog, and put that address in `syslog_server`. This keeps a permanent log, and lines missed while Home Assistant restarts are sent on afterwards. You can clear the add-on's 514 port under **Network**, as it isn't used.

For rsyslog, copy [`10-pharos.conf`](https://github.com/JR4AA/pharos-ha-bridge/blob/main/syslog-server/10-pharos.conf) to `/etc/rsyslog.d/`, change the two addresses in it, check it with `rsyslogd -N1`, then restart rsyslog.

## 2. Add-on settings
| Setting | Meaning |
|---|---|
| `pharos_host` | The controller's address |
| `syslog_server` | Leave empty if the Pharos sends its log directly. Otherwise the syslog server's address. Log lines from anywhere else are ignored |
| `allow_commands` | Lets Home Assistant switch lights. Off to begin with |
| `allow_dimming` | Lets Home Assistant set levels, in rooms with a touchscreen slider. Untested on real lights |
| `mqtt_*` | Only needed if Home Assistant can't supply the MQTT login itself |

Start the add-on. Switches, fittings, timelines and faults should appear under the MQTT integration.

## 3. Describe your rooms
The controller's API doesn't say which fittings are in which room, so you list them in `areas.yaml`, in the add-on's own folder (`/addon_configs/`, in the folder ending `_pharos_bridge`). Start from [`areas.example.yaml`](https://github.com/JR4AA/pharos-ha-bridge/blob/main/areas.example.yaml), which explains each part. The names and numbers are in your Pharos Designer project. Restart the add-on after a change; a mistake in the file is explained in the add-on's log.

If **Levels not matched to a floor** (off to begin with) keeps rising, a timeline or group is missing from the file.

## 4. Optional: watch the syslog server
Install the three `pharos-status` files from [`syslog-server/`](https://github.com/JR4AA/pharos-ha-bridge/tree/main/syslog-server), change the addresses in the script, and set `syslog_reports: true` in `areas.yaml`. The health line then covers the syslog server too.

## Commands over MQTT
With `allow_commands` on:

| Topic | Payload |
|---|---|
| `pharos/cmd/trigger` | `{"num": 12}`, and optionally `"var": "128"` or `"conditions": false` |
| `pharos/cmd/timeline` | `{"num": 18, "action": "start"}` (or `release`, `toggle`, `pause`, `resume`) |
| `pharos/cmd/area/<area>/set` | `ON` or `OFF` |
| `pharos/cmd/area/<area>/level` | 0 to 254, needs `allow_dimming` |

Each result goes to `pharos/cmd/result`. Retained commands are ignored, so nothing runs again at a restart. Room commands ignore the trigger's conditions, so "off" always works. Every trigger is also added as a button, switched off until you enable it.

## Good to know
- Repeated levels are counted but not passed on. Presses are never filtered.
- Use one route, not both. With `syslog_server` set, anything sent directly is ignored, so presses aren't counted twice.
- After an outage a syslog server sends what was missed. Levels are applied, but presses more than 60 seconds old don't fire events.
