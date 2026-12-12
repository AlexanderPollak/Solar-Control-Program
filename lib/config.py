"""Read and validate the single, commented etc/scp.cfg configuration file."""

import configparser
from dataclasses import dataclass, field
import math
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / 'etc/scp.cfg'
DEFAULT_STATE = Path('/var/lib/solar-control-program')


@dataclass(frozen=True)
class Settings:
    serial_url: str
    modbus_host: str
    xw_unit: int
    west_unit: int
    east_unit: int
    modules: int
    timeout: int
    interval: float
    display: bool
    csv_log: bool
    csv_dir: Path
    sql_log: bool
    control: bool
    state_dir: Path
    max_pending: int
    soc_high: float
    soc_low: float
    battery_low: float
    battery_hysteresis: float
    default_low: float
    default_hysteresis: float
    failure_limit: int
    sql_host: str
    sql_user: str
    sql_password: str = field(repr=False)
    sql_database: str


def load(path=DEFAULT_CONFIG):
    c = configparser.ConfigParser(interpolation=None)
    if not c.read(path):
        raise ValueError('Configuration file is unreadable')
    try:
        comm = c['COMMUNICATION SETTINGS']
        bms = c['PYLONTECH BATTERY SPECIFIC SETTINGS']
        general = c['GENERAL CONTROL SETTINGS']
        control = c['CONTROL LOOP SPECIFIC SETTINGS']
        sql = c['MySQL SPECIFIC SETTINGS']
        s = Settings(
            comm['Serial_Port'], comm['Modbus_Host'], comm.getint('Modbus_Address_XW'),
            comm.getint('Modbus_Address_MPPT_West'), comm.getint('Modbus_Address_MPPT_East'),
            bms.getint('Battery_Modules'), comm.getint('Communication_Timeout'),
            general.getfloat('Cadance'), general.getboolean('Display'), general.getboolean('CSV_Log'),
            Path(bms['CSV_Log_File_Path']), general.getboolean('SQL_Log'), general.getboolean('Control'),
            Path(general['State_Directory']), general.getint('Max_Pending'),
            control.getfloat('SoC_high'), control.getfloat('SoC_low'), control.getfloat('Battery_low'),
            control.getfloat('Battery_hysteresis'), control.getfloat('Default_battery_low'),
            control.getfloat('Default_battery_hysteresis'), control.getint('Battery_Failure_Limit'),
            sql['SQL_Host'], sql['SQL_User'], sql['SQL_Password'], sql['SQL_Database'],
        )
        url = urlparse(s.serial_url)
        valid = (
            url.scheme == 'rfc2217' and url.hostname and url.port and not url.username
            and 1 <= s.modules <= 8 and 1 <= s.timeout <= 5 and 10 <= s.interval <= 300
            and 0 <= s.soc_low < s.soc_high <= 100
            and all(math.isfinite(v) for v in (s.interval, s.soc_low, s.soc_high,
                s.battery_low, s.battery_hysteresis, s.default_low, s.default_hysteresis))
            and 45 <= s.battery_low < 49 and 45 <= s.default_low < 49
            and 1 <= s.battery_hysteresis < 5 and 1 <= s.default_hysteresis < 5
            and 1 <= s.failure_limit <= 10 and 1 <= s.max_pending <= 1000000
            and all(1 <= u <= 247 for u in (s.xw_unit, s.west_unit, s.east_unit))
            and len({s.xw_unit, s.west_unit, s.east_unit}) == 3
            and s.state_dir.is_absolute() and s.csv_dir.is_absolute()
            and sql.get('SQL_Auth') == 'auto'
            and s.modbus_host and (not s.sql_log or all((s.sql_host, s.sql_user, s.sql_password, s.sql_database)))
        )
        if not valid:
            raise ValueError('Invalid setting')
        return s
    except (KeyError, ValueError, TypeError, configparser.Error):
        # Never include config values (in particular credentials) in diagnostics.
        raise ValueError('Invalid or missing setting in scp.cfg; see the documented ranges') from None
