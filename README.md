# Solar-Control-Program

Solar and storage controller for `solar-ctl.leineck.com` (VM 102). Reads six
Pylontech US2000B modules, the Schneider XW+ inverter and the east/west MPPT
controllers. Code lives in `lib/`; the single configuration is `etc/scp.cfg`.
The configuration retains the installation settings, comments and database
credentials. There is no separate credentials file or generated example config.

## Operation

The Moxa NPort 5150A at `192.168.0.211:4001` uses RFC2217. On each new connection
the program requests 1200 baud, sends the existing Pylontech activation command,
waits five seconds, requests 115200 baud and verifies the console prompt. Remote
baud changes must be acknowledged. Failed reads close the connection; the next
poll repeats this startup sequence. No Moxa kernel driver or `/dev/ttyr00` is used.

Each polling cycle reads all configured batteries once. Incomplete replies are
rejected, negative current is preserved, and failed reads never become zero or
stale charge readings. Modbus reconnects retain the configured host and unit.
Every inverter write is checked against a register readback. The existing
register addresses, units and database table/column names are retained.

With `Control = True`, the rounded average module SoC controls Load Shave:

- At or above `SoC_high = 80`, enable it.
- At or below `SoC_low = 40`, disable it (winter reserve).
- Between those thresholds, keep the current setting.
- Use `Battery_low = 45.5` V and `Battery_hysteresis = 2.0` V while controlling.
- After three consecutive failed battery polls, or on graceful shutdown, disable
  Load Shave and restore `Default_battery_low = 46.5` V and
  `Default_battery_hysteresis = 2.5` V. Failed fallback writes are reported and
  retried on subsequent polls. Complete fresh battery and inverter readings
  allow normal control to resume. MPPT or database outages do not block control.

`Control = False` suppresses **all** inverter writes, including shutdown writes.
The controller does not change Grid Support, charge limits, or other settings.
A hard power loss/SIGKILL cannot run shutdown code; the inverter retains its last
settings until communication returns. A physical battery power-cycle test is
separate from testing the baud-switch sequence on running batteries.

## Deployment and updates

Ansible is maintained in
[leineck-util](https://github.com/AlexanderPollak/leineck-util), following the
same deployment pattern as Pump-Monitor:

```sh
cd /path/to/leineck-util/server-admin/ansible
ansible-playbook -i inventories/proxmox_vm.yml playbooks/solar_ctl/solar_ctl_setup.yml -e target=solar-ctl.leineck.com
```

The VM pulls the latest `main` into one Git checkout at
`/opt/Solar-Control-Program`. Ansible installs dependencies, creates the
unprivileged service account, validates configuration, installs/enables the
systemd service and requires fresh readings and database delivery. It refuses to
overwrite local tracked or untracked changes. Commit and push code/config changes
to `main`, then run the same playbook to deploy. No commit SHA is configured.

Ubuntu packages supply pySerial, PyMySQL and cryptography. A generated, ignored
`.venv/` uses those system packages plus the pinned Modbus dependency in
`etc/scp-pip-req.txt`; no virtual environment is committed to Git.

## Logs, health and diagnostics

```sh
journalctl -u solar-control-program -f
systemctl status solar-control-program
/opt/Solar-Control-Program/.venv/bin/python /opt/Solar-Control-Program/lib/main.py --health
/opt/Solar-Control-Program/.venv/bin/python /opt/Solar-Control-Program/lib/main.py --check-config
```

`--health` returns 0 for fresh battery/inverter/MPPT readings with an empty
MySQL queue; otherwise 2. It also checks database delivery when SQL logging is
on. It reads only `status.json`. For NRPE, allow this exact health command to run
as the service account through a restricted sudo rule. NRPE installation is
managed separately. The service runs in the foreground, restarts on failure and uses a
120-second watchdog. A watchdog timeout requests graceful shutdown first.

For a manual hardware sample, stop the service and run `lib/main.py --sample`
using the virtual environment. This performs RFC2217 startup and reads all
devices, without inverter or database writes. Restart the service afterward.
`lib/Initialise_console.py` tests just the battery startup/read. Both take the
same instance lock as the service and refuse concurrent access.

Persistent runtime files live in `/var/lib/solar-control-program`: SQLite queue,
health status and process lock. Failed MySQL delivery leaves readings in the
queue across service/VM restarts. Replay uses the existing `(ts, device_name)`
keys, commits before removing local rows, and safely tolerates a lost commit
reply. Timestamps are UTC. A full queue raises a visible error and preserves
existing pending data. Optional CSV logging is disabled in this installation.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Tests use simulated devices and temporary databases: no physical inverter writes
or access to production credentials. Live deployment validation is described in
`leineck-util/server-admin/documentation/SOLAR-CTL.md`.
