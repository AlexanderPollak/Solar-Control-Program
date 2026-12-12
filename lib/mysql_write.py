"""Durable SQLite queue and idempotent writes to the existing solar tables.

Uses the same WAL/FULL, commit-before-acknowledge pattern as Pump-Monitor.
A lost MySQL commit reply is safe to replay because (ts, device_name) is the
existing primary key in all three tables. Times are UTC, as on solar-ctl.
"""

import json
import sqlite3
from datetime import datetime, timezone

class QueueFull(Exception):
    pass


class Queue:
    def __init__(self, path, capacity):
        self.capacity = capacity
        self.db = sqlite3.connect(path, timeout=5)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS pending (ts INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        self.db.commit()

    def add(self, timestamp, reading):
        if self.count() >= self.capacity:
            raise QueueFull("Local queue is full; preserving undelivered readings")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO pending VALUES (?, ?)",
                            (timestamp, json.dumps(reading, allow_nan=False)))

    def batch(self, limit=500):
        return [(ts, json.loads(payload)) for ts, payload in
                self.db.execute("SELECT ts, payload FROM pending ORDER BY ts LIMIT ?", (limit,))]

    def acknowledge(self, rows):
        with self.db:
            self.db.executemany("DELETE FROM pending WHERE ts = ?", ((ts,) for ts, _ in rows))

    def count(self):
        return self.db.execute("SELECT COUNT(*) FROM pending").fetchone()[0]

    def close(self):
        self.db.close()


COLUMNS = {'pylontech_bms': ['ts', 'device_name', 'soc', 'voltage', 'current', 'temperature', 'b_status', 'v_status', 'c_status', 't_status'], 'conext_xw': ['ts', 'device_name', 'grid_voltage', 'grid_current', 'grid_power', 'grid_frequency', 'load_voltage', 'load_current', 'load_power', 'load_frequency', 'inverter_dc_current', 'inverter_dc_power', 'energy_grid_month', 'energy_load_month', 'energy_battery_month', 'battery_low_voltage', 'battery_low_voltage_delay', 'battery_hysteresis', 'inverter_status', 'inverter_active_warnings_status', 'inverter_active_faults_status', 'inverter_grid_support_status', 'inverter_load_shave_status'], 'conext_mppt': ['ts', 'device_name', 'dc_input_voltage', 'dc_input_current', 'dc_input_power', 'dc_output_voltage', 'dc_output_current', 'dc_output_power', 'dc_output_power_percentage', 'energy_pv_day', 'energy_pv_week', 'energy_pv_month', 'energy_pv_year', 'mppt_status', 'mppt_charger_status', 'mppt_active_warnings_status', 'mppt_active_faults_status']}


class Database:
    def __init__(self, settings):
        self.settings = settings
        self.connection = None

    def close(self):
        if self.connection is not None:
            try:
                self.connection.close()
            except Exception:
                pass
            finally:
                self.connection = None

    def write(self, rows):
        import pymysql
        s = self.settings
        try:
            if self.connection is None:
                self.connection = pymysql.connect(
                    host=s.sql_host, user=s.sql_user, password=s.sql_password,
                    database=s.sql_database, connect_timeout=s.timeout,
                    read_timeout=s.timeout, write_timeout=s.timeout,
                    charset='utf8mb4', autocommit=False,
                )
            batches = {table: [] for table in COLUMNS}
            for ts, payload in rows:
                moment = datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)
                for n, battery in enumerate(payload.get('bms', []), 1):
                    batches['pylontech_bms'].append((moment, f'Battery: {n}', *battery))
                if 'xw' in payload:
                    batches['conext_xw'].append((moment, *payload['xw']))
                for roof in ('west', 'east'):
                    if roof in payload:
                        batches['conext_mppt'].append((moment, *payload[roof]))
            with self.connection.cursor() as cursor:
                for table, values in batches.items():
                    if values:
                        columns = COLUMNS[table]
                        query = ('INSERT INTO ' + table + ' (' + ','.join(columns) + ') VALUES ('
                                 + ','.join(['%s'] * len(columns)) + ') ON DUPLICATE KEY UPDATE ts=ts')
                        cursor.executemany(query, values)
            self.connection.commit()
        except Exception:
            # Never log driver messages: they can include credentials or SQL.
            # The local queue remains intact if the commit outcome is unknown.
            self.close()
            raise


def deliver(queue, database):
    # Limit work each poll so replay of a long outage cannot starve control.
    rows = queue.batch(limit=100)
    if not rows:
        return None
    database.write(rows)
    queue.acknowledge(rows)
    return rows[-1][0]
