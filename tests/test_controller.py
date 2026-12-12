import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import config
import control
from conext_com import CheckedClient, CommunicationError, ModbusClient, XW
from mysql_write import Database, Queue, QueueFull, deliver
from pylontech_com import ACTIVATE, BatteryError, US2000B, parse_bms


def settings(directory):
    # Deliberately independent of the production config and its credentials.
    return config.Settings('rfc2217://127.0.0.1:4001?timeout=5', '127.0.0.1',
        10, 30, 31, 6, 5, 30, False, False, Path(directory)/'csv', True, True,
        Path(directory), 100, 80, 40, 45.5, 2, 46.5, 2.5, 3,
        'localhost', 'test', 'test%literal', 'test')


def reply(count=6):
    return 'pwr\r\nPower Volt Curr Tempr Tlow Thigh Vlow Vhigh Base.St Volt.St Curr.St Temp.St Coulomb Time B.V.St B.T.St\r\n' + '\r\n'.join(
        f'{n} 49895 -226 -1000 17000 17000 3324 3328 Dischg Normal Normal Normal 94% 2026-12-12 07:08:44 Normal Normal'
        for n in range(1, count+1)) + '\r\n7 - - - - - - - Absent - - - - - - -\r\nCommand completed successfully\r\n$$\r\npylon>'


def batteries(soc):
    return [[soc, 50, -0.2, 20, 'Idle', 'Normal', 'Normal', 'Normal'] for _ in range(6)]


def snapshot(shave='Disable'):
    row = ['Inverter: 1'] + [0]*21
    row[14], row[16], row[21] = 45.5, 2, shave
    return row


class BatteryTests(unittest.TestCase):
    def test_signed_current_temperature_and_module_order(self):
        rows = parse_bms(reply(), 6)
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[5][:4], [94, 49.895, -0.226, -1.0])

    def test_rejects_truncated_missing_duplicate_bad_numeric_and_extra_module(self):
        for response in [reply().replace('pylon>', ''), reply(5),
                         reply().replace('2 49895', '1 49895'),
                         reply().replace('94%', '101%'),
                         reply().replace('49895', 'nan'),
                         reply().replace('6 49895', '8 49895')]:
            with self.subTest(response=response[:20]), self.assertRaises(BatteryError):
                parse_bms(response, 6)

    def test_startup_baud_sequence_and_reconnect_after_failed_read(self):
        with tempfile.TemporaryDirectory() as d:
            port = Mock(); factory = Mock(return_value=port); sleep = Mock()
            battery = US2000B(settings(d), factory, sleep)
            battery._response = Mock(side_effect=['pylon>', reply(), BatteryError('timeout'), 'pylon>', reply()])
            battery.read()
            self.assertEqual(factory.call_args.kwargs['baudrate'], 1200)
            self.assertEqual(port.baudrate, 115200)
            self.assertEqual(port.write.call_args_list[0].args, (ACTIVATE,))
            sleep.assert_called_with(5)
            with self.assertRaises(BatteryError): battery.read()
            port.close.assert_called_once()
            battery.read()
            self.assertEqual(factory.call_count, 2)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.s = settings(self.tmp.name)
        self.inverter = Mock()
        for name in ['write_Load_Shave_Status', 'write_Low_Battery_Cut_Out', 'write_Hysteresis']:
            getattr(self.inverter, name).side_effect = lambda value: value
        self.policy = control.Policy(self.s, self.inverter)

    def test_configured_threshold_boundaries_and_deadband(self):
        for soc, before, expected in [(80, 'Disable', 'Enable'), (40, 'Enable', 'Disable'),
                                      (60, 'Enable', 'Enable'), (60, 'Disable', 'Disable')]:
            row = snapshot(before); self.policy.update(batteries(soc), row)
            self.assertEqual(row[21], expected)
        self.assertEqual(self.inverter.write_Load_Shave_Status.call_count, 2)

    def test_fallback_only_after_three_failures_and_recovery(self):
        self.policy.update(None, None); self.policy.update(None, None)
        self.assertEqual(self.inverter.mock_calls, [])
        self.policy.update(None, None)
        self.inverter.write_Load_Shave_Status.assert_called_once_with('Disable')
        self.inverter.write_Low_Battery_Cut_Out.assert_called_once_with(46.5)
        self.inverter.write_Hysteresis.assert_called_once_with(2.5)
        self.assertEqual(self.policy.mode, 'fallback')
        row = snapshot(); row[14], row[16] = 46.5, 2.5
        self.policy.update(batteries(85), row)
        self.assertEqual((self.policy.failures, self.policy.mode), (0, 'active'))
        self.assertEqual((row[14], row[16], row[21]), (45.5, 2, 'Enable'))

    def test_success_resets_consecutive_counter(self):
        self.policy.update(None, None); self.policy.update(None, None)
        self.policy.update(batteries(60), snapshot())
        self.policy.update(None, None)
        self.assertEqual(self.policy.failures, 1)
        self.assertEqual(self.inverter.mock_calls, [])

    def test_failed_fallback_attempts_all_settings_then_retries_before_normal_control(self):
        self.inverter.write_Load_Shave_Status.side_effect = CommunicationError('offline')
        with self.assertRaises(CommunicationError): self.policy.fallback()
        self.inverter.write_Low_Battery_Cut_Out.assert_called_once()
        self.inverter.write_Hysteresis.assert_called_once()
        self.assertTrue(self.policy.fallback_pending)
        self.inverter.write_Load_Shave_Status.side_effect = lambda v:v
        self.policy.update(batteries(95), snapshot())
        self.assertEqual(self.policy.mode, 'fallback')
        self.assertFalse(self.policy.fallback_pending)
        self.policy.update(batteries(95), snapshot())
        self.assertEqual(self.policy.mode, 'active')

    def test_disabled_control_never_writes_including_shutdown(self):
        p = control.Policy(replace(self.s, control=False), self.inverter)
        for _ in range(4):p.update(None, None)
        p.update(batteries(95), snapshot());p.fallback()
        self.assertEqual(self.inverter.mock_calls, [])

    def test_no_enable_when_voltage_write_fails(self):
        self.inverter.write_Hysteresis.side_effect = CommunicationError('readback mismatch')
        row = snapshot();row[16] = 2.5
        with self.assertRaises(CommunicationError):self.policy.update(batteries(95), row)
        self.inverter.write_Load_Shave_Status.assert_not_called()


class ModbusTests(unittest.TestCase):
    def test_short_reads_and_failed_writes_raise(self):
        client = CheckedClient()
        with patch.object(ModbusClient, 'read_holding_registers', return_value=[1]):
            with self.assertRaises(CommunicationError):client.read_holding_registers(1, 2)
        with patch.object(ModbusClient, 'write_single_register', return_value=False):
            with self.assertRaises(CommunicationError):client.write_single_register(1, 2)

    def test_write_readback_mismatch_raises(self):
        with patch.object(ModbusClient, 'write_multiple_registers', return_value=True), \
             patch.object(ModbusClient, 'read_holding_registers', return_value=[46000, 0]):
            xw = XW().open('127.0.0.2', SERVER_UNIT=12)
            with self.assertRaises(CommunicationError):xw.write_Low_Battery_Cut_Out(46.5)
            self.assertEqual((xw._port.host, xw._port.unit_id), ('127.0.0.2', 12))

    def test_voltage_encoding_and_grid_support_address(self):
        xw = XW(); xw._port = Mock()
        self.assertEqual(xw.write_Low_Battery_Cut_Out(46.5), 46.5)
        xw._port.write_multiple_registers.assert_called_with(0x017C, [46500, 0])
        xw.write_Grid_Support_Status('Enable')
        xw._port.write_single_register.assert_called_with(0x01B3, 1)
        with self.assertRaises(ValueError):xw.write_Hysteresis(float('nan'))


class QueueTests(unittest.TestCase):
    def test_restart_outage_replay_and_unknown_commit(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'q.sqlite3';q = Queue(path, 10);q.add(100, {'bms':batteries(60)})
            committed = set()
            def uncertain(rows):
                committed.update(ts for ts,_ in rows)
                raise OSError('lost commit response')
            db = Mock();db.write.side_effect = uncertain
            with self.assertRaises(OSError):deliver(q, db)
            q.close();q=Queue(path,10)
            self.assertEqual(q.count(), 1)
            db.write.side_effect = lambda rows: committed.update(ts for ts,_ in rows)
            self.assertEqual(deliver(q, db), 100)
            self.assertEqual(q.count(), 0);self.assertEqual(committed, {100});q.close()

    def test_capacity_preserves_pending_data(self):
        with tempfile.TemporaryDirectory() as d:
            q=Queue(Path(d)/'q', 1);q.add(1, {'bms':batteries(60)})
            with self.assertRaises(QueueFull):q.add(2, {})
            self.assertEqual(q.batch()[0][0], 1);q.close()

    def test_database_transaction_keeps_column_order_and_idempotent_keys(self):
        with tempfile.TemporaryDirectory() as d:
            db=Database(settings(d));connection=Mock();cursor=Mock()
            connection.cursor.return_value.__enter__ = Mock(return_value=cursor)
            connection.cursor.return_value.__exit__ = Mock(return_value=False)
            db.connection=connection
            db.write([(100, {'bms':batteries(60), 'xw':snapshot(), 'west':['MPPT: West']+[0]*15})])
            self.assertEqual(cursor.executemany.call_count, 3)
            for call in cursor.executemany.call_args_list:
                query,values=call.args
                self.assertIn('ON DUPLICATE KEY UPDATE ts=ts',query)
                self.assertEqual(query.count('%s'), len(values[0]))
            connection.commit.assert_called_once()
            connection.commit.side_effect=OSError('lost reply')
            with self.assertRaises(OSError):db.write([(100, {'bms':batteries(60)})])
            self.assertIsNone(db.connection)


class RuntimeTests(unittest.TestCase):
    def test_partial_poll_never_logs_stale_batteries_and_db_failure_does_not_block_control(self):
        with tempfile.TemporaryDirectory() as d:
            s=settings(d);q=Queue(Path(d)/'q',100);self.addCleanup(q.close)
            battery=Mock();battery.read.side_effect=[batteries(85), BatteryError('offline')]
            inverter=Mock();inverter.snapshot.side_effect=lambda:snapshot()
            inverter.write_Load_Shave_Status.side_effect=lambda v:v
            west=Mock();west.snapshot.return_value=['MPPT: West']+[0]*15
            east=Mock();east.snapshot.return_value=['MPPT: East']+[0]*15
            db=Mock();db.write.side_effect=OSError('offline')
            m=control.Monitor(s,battery,inverter,west,east,q,db)
            with patch('control.time.time',return_value=100):m.poll()
            inverter.write_Load_Shave_Status.assert_called_with('Enable')
            with patch('control.time.time',return_value=130):m.poll()
            self.assertIn('bms',q.batch()[0][1]);self.assertNotIn('bms',q.batch()[1][1])
            self.assertEqual(m.status['last_bms'],100)
            self.assertEqual(m.status['battery_failures'],1)
            self.assertEqual(control.health(Path(d)/'status.json',now=130)[0],2)

    def test_single_instance_exclusion(self):
        with tempfile.TemporaryDirectory() as d:
            with control.instance_lock(Path(d)):
                with self.assertRaises(RuntimeError):
                    with control.instance_lock(Path(d)):pass

    def test_health_detects_stale_stopped_and_backlog(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'status.json'
            base=dict(state='running',sql_enabled=True,pending=0,errors=[],
                **{k:100 for k in ['heartbeat','last_bms','last_xw','last_west','last_east','last_delivery']})
            control.save_status(p,base);self.assertEqual(control.health(p,now=100)[0],0)
            self.assertEqual(control.health(p,now=221)[0],2)
            for change in [dict(state='stopped'),dict(pending=1),dict(last_bms=None)]:
                control.save_status(p,dict(base,**change));self.assertEqual(control.health(p,now=100)[0],2)

    def test_fatal_poll_runs_shutdown_fallback_and_closes_resources(self):
        with tempfile.TemporaryDirectory() as d:
            s=settings(d);battery,inverter,west,east=[Mock() for _ in range(4)]
            with patch('control.devices',return_value=(battery,inverter,west,east)), \
                 patch('control.Monitor.poll',side_effect=RuntimeError('test fatal')):
                with self.assertRaises(RuntimeError):control.run(s)
            inverter.write_Load_Shave_Status.assert_called_once_with('Disable')
            inverter.write_Low_Battery_Cut_Out.assert_called_once_with(46.5)
            inverter.write_Hysteresis.assert_called_once_with(2.5)
            self.assertEqual(json.loads((Path(d)/'status.json').read_text())['state'],'stopped')
            for device in [battery,inverter,west,east]:device.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
