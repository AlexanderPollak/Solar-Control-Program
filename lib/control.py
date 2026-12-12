"""Solar polling, verified inverter control, durable telemetry and service health."""

import fcntl
import json
import logging
import os
import socket
import threading
import time
from contextlib import contextmanager

from conext_com import XW, MPPT60, CommunicationError
from mysql_write import Database, Queue, QueueFull, deliver
from pylontech_com import US2000B, BatteryError, log_BMS

LOG = logging.getLogger(__name__)


def notify(message):
    address = os.environ.get('NOTIFY_SOCKET')
    if address:
        if address.startswith('@'):
            address = '\0' + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode(), address)


def save_status(path, status):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(status, allow_nan=False) + '\n')
    temporary.replace(path)


def health(path, max_age=120, now=None):
    now = time.time() if now is None else now
    try:
        status = json.loads(path.read_text())
        problems = list(status.get('errors', []))
        if status.get('state') != 'running':
            problems.append('Controller is not running')
        keys = ['heartbeat', 'last_bms', 'last_xw', 'last_west', 'last_east']
        if status.get('sql_enabled'):
            keys.append('last_delivery')
        for key in keys:
            value = status.get(key)
            if not isinstance(value, (int, float)) or not 0 <= now - value <= max_age:
                problems.append(f'{key} is missing or stale')
        if status.get('pending', 0):
            problems.append(f"{status['pending']} readings pending")
        return (2, '; '.join(problems)) if problems else (0, 'fresh battery, inverter and MPPT readings; database queue empty')
    except (OSError, ValueError, TypeError, AttributeError):
        return 2, 'Health status unavailable'


@contextmanager
def instance_lock(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / 'monitor.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another solar controller or diagnostic holds the instance lock') from None
        yield


class Policy:
    """Use only this cycle's complete battery reply; verify every changed setting."""
    def __init__(self, settings, inverter):
        self.settings, self.inverter = settings, inverter
        self.failures = 0
        self.mode = 'awaiting-data' if settings.control else 'disabled'
        self.fallback_pending = False

    def fallback(self):
        if not self.settings.control:
            return
        self.fallback_pending = True
        self.mode = 'fallback-pending'
        errors = []
        # Attempt every setting even if an earlier operation fails. Disabling
        # Load Shave first limits further battery discharge during recovery.
        for name, operation, value in (
            ('Load Shave', self.inverter.write_Load_Shave_Status, 'Disable'),
            ('cut-out', self.inverter.write_Low_Battery_Cut_Out, self.settings.default_low),
            ('hysteresis', self.inverter.write_Hysteresis, self.settings.default_hysteresis),
        ):
            try:
                operation(value)
            except Exception as exc:
                errors.append(f'{name} ({type(exc).__name__})')
        if errors:
            raise CommunicationError('Fallback not fully verified: ' + ', '.join(errors))
        self.fallback_pending = False
        self.mode = 'fallback'
        LOG.warning('Fallback verified: Load Shave disabled, cut-out %.3f V, hysteresis %.3f V',
                    self.settings.default_low, self.settings.default_hysteresis)

    def update(self, batteries, snapshot):
        self.failures = self.failures + 1 if batteries is None else 0
        if not self.settings.control:
            return
        if self.fallback_pending or self.failures >= self.settings.failure_limit:
            # Retry failed fallback even when the general inverter snapshot
            # failed. It may have recovered by the time these writes run.
            self.fallback()
            if snapshot is not None:
                snapshot[14] = self.settings.default_low
                snapshot[16] = self.settings.default_hysteresis
                snapshot[21] = 'Disable'
            return
        if batteries is None or snapshot is None:
            return
        s = self.settings
        average = round(sum(b[0] for b in batteries) / s.modules)
        target = 'Enable' if average >= s.soc_high else 'Disable' if average <= s.soc_low else snapshot[21]
        if target not in ('Enable', 'Disable'):
            raise CommunicationError('Invalid Load Shave readback')
        # At low SoC disable before changing any voltage thresholds.
        if target == 'Disable' and snapshot[21] != target:
            snapshot[21] = self.inverter.write_Load_Shave_Status(target)
            LOG.info('Load Shave disabled at %d%% average charge', average)
        if snapshot[14] != s.battery_low:
            snapshot[14] = self.inverter.write_Low_Battery_Cut_Out(s.battery_low)
        if snapshot[16] != s.battery_hysteresis:
            snapshot[16] = self.inverter.write_Hysteresis(s.battery_hysteresis)
        if target == 'Enable' and snapshot[21] != target:
            snapshot[21] = self.inverter.write_Load_Shave_Status(target)
            LOG.info('Load Shave enabled at %d%% average charge', average)
        self.mode = 'active'


class Monitor:
    def __init__(self, settings, battery, inverter, west, east, queue, database):
        self.settings, self.battery, self.inverter = settings, battery, inverter
        self.west, self.east, self.queue, self.database = west, east, queue, database
        self.policy = Policy(settings, inverter)
        self.status = dict(state='starting', sql_enabled=settings.sql_log, errors=['Awaiting fresh readings'])

    def poll(self):
        timestamp = int(time.time())
        payload, errors = {}, []
        for name, read in (('bms', self.battery.read), ('xw', self.inverter.snapshot)):
            try:
                payload[name] = read()
                self.status['last_' + name] = timestamp
            except (BatteryError, CommunicationError, OSError) as exc:
                errors.append(f'{name}: {exc}')
        try:
            self.policy.update(payload.get('bms'), payload.get('xw'))
        except CommunicationError as exc:
            errors.append(str(exc))
            # A failed write/readback makes the pre-write snapshot ambiguous.
            payload.pop('xw', None)
        for name, device in (('west', self.west), ('east', self.east)):
            try:
                payload[name] = device.snapshot()
                self.status['last_' + name] = timestamp
            except (CommunicationError, OSError) as exc:
                errors.append(f'{name}: {exc}')
        if self.settings.display and 'bms' in payload:
            LOG.info('Battery SoC=%s%%; average=%d%%; control=%s; inverter=%s; Load Shave=%s',
                     '/'.join(str(b[0]) for b in payload['bms']),
                     round(sum(b[0] for b in payload['bms']) / self.settings.modules),
                     self.policy.mode, payload.get('xw', ['Unavailable'] * 22)[17],
                     payload.get('xw', ['Unavailable'] * 22)[21])
        if self.settings.csv_log and 'bms' in payload:
            try:
                log_BMS(self.settings.csv_dir, timestamp, payload['bms'])
            except OSError as exc:
                errors.append(f'CSV logging failed ({type(exc).__name__})')
        if self.settings.sql_log:
            if payload:
                try:
                    self.queue.add(timestamp, payload)
                except QueueFull as exc:
                    errors.append(str(exc))
            try:
                delivered = deliver(self.queue, self.database)
                if delivered is not None:
                    self.status['last_delivery'] = delivered
            except Exception as exc:
                errors.append(f'Database delivery failed ({type(exc).__name__}); readings remain queued')
        for error in errors:
            LOG.warning('%s', error)
        self.status.update(state='running', heartbeat=time.time(), errors=errors,
                           pending=self.queue.count(), control_mode=self.policy.mode,
                           battery_failures=self.policy.failures)
        save_status(self.settings.state_dir / 'status.json', self.status)
        notify('WATCHDOG=1')


def devices(settings):
    inverter = XW().open(settings.modbus_host, SERVER_UNIT=settings.xw_unit, timeout=settings.timeout)
    west = MPPT60().open(settings.modbus_host, SERVER_UNIT=settings.west_unit, timeout=settings.timeout)
    east = MPPT60().open(settings.modbus_host, SERVER_UNIT=settings.east_unit, timeout=settings.timeout)
    return US2000B(settings), inverter, west, east


def sample(settings):
    """Read hardware without inverter writes, database writes or control startup."""
    with instance_lock(settings.state_dir):
        battery, inverter, west, east = devices(settings)
        try:
            return dict(bms=battery.read(), xw=inverter.snapshot(), west=west.snapshot(), east=east.snapshot())
        finally:
            for device in (battery, inverter, west, east):
                device.close()


def run(settings, stop=None):
    stop = stop or threading.Event()
    with instance_lock(settings.state_dir):
        queue = Queue(settings.state_dir / 'queue.sqlite3', settings.max_pending)
        database = Database(settings)
        battery, inverter, west, east = devices(settings)
        monitor = Monitor(settings, battery, inverter, west, east, queue, database)
        try:
            save_status(settings.state_dir / 'status.json', monitor.status)
            notify('READY=1')
            LOG.info('Solar controller started; cadence %.1fs, control=%s, thresholds %.0f%%/%.0f%%',
                     settings.interval, settings.control, settings.soc_low, settings.soc_high)
            while not stop.is_set():
                started = time.monotonic()
                monitor.poll()
                deadline = started + settings.interval
                while not stop.is_set() and time.monotonic() < deadline:
                    stop.wait(min(10, max(0, deadline - time.monotonic())))
                    notify('WATCHDOG=1')
        finally:
            errors = []
            try:
                monitor.policy.fallback()
            except Exception as exc:
                errors.append(f'Shutdown fallback failed ({type(exc).__name__})')
                LOG.error('%s', errors[-1])
            finally:
                for device in (battery, inverter, west, east):
                    device.close()
                database.close()
                queue.close()
                monitor.status.update(state='stopped', heartbeat=time.time(), errors=errors or ['Controller stopped'])
                save_status(settings.state_dir / 'status.json', monitor.status)
                LOG.info('Solar controller stopped')
            if errors:
                raise CommunicationError(errors[0])
