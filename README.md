# Pharos HA Bridge

A Home Assistant add-on that shows a [Pharos](https://www.pharoscontrols.com/) lighting controller in Home Assistant, and can run the controller's triggers.

**Unofficial.** Not made, supported or endorsed by Pharos Architectural Controls. It has been used with one controller: a TPC on firmware 2.12, with DALI, a BPS button station, a RIO 80 and DMX. Other setups may need changes.

## What you get
- **Rooms** as lights, on or off, with the level last sent
- **Wall switches, button stations and touchscreen buttons** as events you can use in automations, each with its last-pressed time
- **DMX lights**, read back from the controller's live output
- **DALI fittings** and their faults, **timelines**, and one **health** line that says what is wrong
- Optionally, **commands**: turn rooms on and off, or run any trigger or timeline in the project

Schedules and scenes stay in the Pharos. If the add-on or Home Assistant stops, the lighting carries on as normal.

## How it works
The controller logs everything it does. The add-on reads that log, and it can arrive either way:

- **Directly:** the Pharos sends its syslog straight to Home Assistant (UDP 514). Nothing else is needed.
- **Relayed:** the Pharos sends to your own syslog server, which keeps the log and forwards a copy to the add-on (TCP 5514). An rsyslog example is included.

```
Direct:    Pharos --syslog, UDP 514--> add-on
Relayed:   Pharos --syslog--> syslog server --copy, TCP 5514--> add-on

Then:      add-on <--MQTT--> Home Assistant
Commands:  add-on --HTTP API--> Pharos
```

Direct is simpler. Relayed keeps a permanent log, and the server can send on anything missed while Home Assistant was restarting; sent directly, those lines are lost.

You also need an MQTT broker, such as the Mosquitto add-on.

## Install
1. In Home Assistant's add-on store, open the menu, choose **Repositories** and add `https://github.com/JR4AA/pharos-ha-bridge`.
2. Install **Pharos Bridge**, then follow its **Documentation** tab ([also here](pharos_bridge/DOCS.md)).

## Limits
- **It shows what the Pharos sent**, not proof that a light came on.
- The controller's log doesn't say which DALI bus a fitting is on. The add-on works it out from the trigger or timeline just before. If that isn't certain it counts the line as unmatched; it doesn't guess.
- With more than one button station or RIO 80, the switches are only listed in advance for the first. The others appear when first used.
- Dimming is included but hasn't been tested on real lights.
- The relayed route is the one in daily use. The direct route has been tested with the controller's real message format, but not yet left running on a live system.

## Security
The controller's web API may not ask for a password, and turning on `allow_commands` lets anyone who can publish to your MQTT broker switch your lights. Keep the controller, the broker and ports 514 and 5514 on a private network.

## Tests
`pip install pyyaml && python3 tests/test_bridge.py`

## Licence
Apache 2.0
