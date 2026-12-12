"""Pylontech US2000B console through the Moxa NPort 5150A RFC2217 port.

The console requires an activation command at 1200 baud following battery
power-up, then communicates at 115200 baud. All values use the original SQL
order: SoC %, volts, signed amperes, degrees C, battery/voltage/current/temp status.
"""

import csv
from datetime import datetime, timezone
import logging
import time

LOG = logging.getLogger(__name__)
ACTIVATE = b'~20014682C0048520FCC3\r'


class BatteryError(Exception):
    pass


def parse_bms(response, modules):
    """Reject truncated/ambiguous replies; never substitute zero for missing data."""
    if 'Command completed successfully' not in response or not response.rstrip().endswith('pylon>'):
        raise BatteryError('Incomplete Pylontech response')
    rows = {}
    for line in response.splitlines():
        fields = line.split()
        if not fields or not fields[0].isdigit():
            continue
        module = int(fields[0])
        if len(fields) > 8 and fields[8] == 'Absent':
            continue
        try:
            if not 1 <= module <= modules or module in rows or len(fields) < 17:
                raise ValueError()
            voltage, current, temperature = (int(fields[n]) / 1000 for n in (1, 2, 3))
            if not fields[12].endswith('%'):
                raise ValueError()
            soc = int(fields[12][:-1])
            if not 0 <= soc <= 100 or not 0 < voltage < 100 or any(v == '-' for v in fields[8:12]):
                raise ValueError()
            rows[module] = [soc, voltage, current, temperature, *fields[8:12]]
        except (ValueError, IndexError):
            raise BatteryError(f'Invalid or duplicate Pylontech module {module}') from None
    if set(rows) != set(range(1, modules + 1)):
        raise BatteryError('Missing configured Pylontech module(s)')
    return [rows[n] for n in range(1, modules + 1)]


class US2000B:
    def __init__(self, settings, factory=None, sleep=time.sleep):
        self.settings = settings
        self.factory = factory
        self.sleep = sleep
        self.port = None

    def close(self):
        port, self.port = self.port, None
        if port is not None:
            try:
                port.close()
            except OSError:
                pass

    def _response(self, complete=False):
        deadline = time.monotonic() + self.settings.timeout
        data = bytearray()
        while time.monotonic() < deadline:
            chunk = self.port.read(max(1, min(self.port.in_waiting, 4096)))
            data.extend(chunk)
            if len(data) > 16384:
                raise BatteryError('Pylontech response exceeded 16 KiB')
            if data.rstrip().endswith(b'pylon>') and (not complete or b'Command completed successfully' in data):
                try:
                    return data.decode('ascii')
                except UnicodeError:
                    raise BatteryError('Invalid Pylontech console encoding') from None
        raise BatteryError('Pylontech console response timed out')

    def initialise(self):
        import serial
        factory = self.factory or serial.serial_for_url
        # pySerial RFC2217 waits for remote baud-rate acknowledgement. Its
        # transport does not support write_timeout; negotiation is bounded by
        # the URL timeout and stalled operations by the systemd watchdog.
        self.port = factory(self.settings.serial_url, baudrate=1200, timeout=0.2,
                            bytesize=8, parity='N', stopbits=1,
                            xonxoff=False, rtscts=False, dsrdtr=False)
        LOG.info('Moxa acknowledged 1200 baud; sending Pylontech activation command')
        self.port.write(ACTIVATE)
        self.sleep(5)
        self.port.baudrate = 115200
        LOG.info('Moxa acknowledged 115200 baud')
        self.port.reset_input_buffer()
        self.port.write(b'\r\n')
        self._response()

    def read(self):
        try:
            if self.port is None:
                self.initialise()
            self.port.reset_input_buffer()
            self.port.write(b'pwr\r')
            return parse_bms(self._response(complete=True), self.settings.modules)
        except Exception as exc:
            self.close()
            if isinstance(exc, BatteryError):
                raise
            raise BatteryError(f'Pylontech communication failed ({type(exc).__name__})') from None


def log_BMS(directory, timestamp, rows):
    """Optional daily CSV, using the original eight-module column layout."""
    directory.mkdir(parents=True, exist_ok=True)
    moment = datetime.fromtimestamp(timestamp, timezone.utc)
    path = directory / (moment.strftime('%Y-%m-%d') + '.csv')
    new = not path.exists()
    with path.open('a', newline='') as stream:
        writer = csv.writer(stream)
        if new:
            writer.writerow(['Time'] + [f'{label}_{n}' for n in range(1, 9)
                for label in ('SoC', 'Voltage', 'Current', 'Temperature', 'B_Status', 'V_Status', 'C_Status', 'T_Status')])
        writer.writerow([moment.isoformat()] + [v for row in rows for v in row] + [''] * (8 * (8 - len(rows))))
