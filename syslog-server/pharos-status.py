#!/usr/bin/env python3
"""Optional. Every 5 minutes, tell the Pharos Bridge add-on how this syslog server is doing (needs syslog_reports: true)."""
import datetime, glob, json, os, shutil, socket, subprocess, time

HOME_ASSISTANT = ('192.0.2.8', 5514)            # change this
LOGS = '/var/log/pharos/192.0.2.30/*.log'       # and this: the controller's address

disk = shutil.disk_usage('/var/log'); logs = glob.glob(LOGS)
status = dict(disk_free_pct=round(disk.free * 100 / disk.total),
              log_age_s=round(time.time() - max(map(os.path.getmtime, logs))) if logs else 999999,
              rsyslog=subprocess.run(['systemctl', 'is-active', 'rsyslog'], capture_output=True, text=True).stdout.strip())
with socket.create_connection(HOME_ASSISTANT, 10) as c:
    c.sendall(f"{datetime.datetime.now().astimezone().isoformat()} {c.getsockname()[0]} STATUS {json.dumps(status)}\n".encode())
