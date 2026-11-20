import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / 'device/hibernate/tb522fu-hibernate-devices'


class HibernateDeviceTests(unittest.TestCase):
    def setUp(self):
        namespace = runpy.run_path(str(SCRIPT))
        self.runtime = namespace['after'].__globals__
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.state = self.directory / 'state.json'
        self.runtime['STATE'] = self.state

    def test_failed_audio_recovery_still_restores_radios_and_preserves_record(self):
        self.state.write_text(json.dumps(dict(boot='boot', wifi=True, bluetooth=True,
                                              bluez=True, adsp=True, sound=True)))
        audio = Mock(side_effect=OSError('codec unavailable'))
        wifi = Mock()
        bluetooth = Mock()
        with patch.dict(self.runtime, restore_audio=audio, restore_wifi=wifi,
                        restore_bluetooth=bluetooth), patch('sys.stderr'):
            with self.assertRaisesRegex(RuntimeError, 'incomplete for audio'):
                self.runtime['after']('boot')
            wifi.assert_called_once_with()
            bluetooth.assert_called_once_with(json.loads(self.state.read_text()))
            audio.side_effect = None
            self.runtime['after']('boot')
        self.assertFalse(self.state.exists())

    def test_failed_recovery_restores_automatic_hibern8_timer(self):
        self.state.write_text(json.dumps(dict(boot='boot', wifi=False, bluetooth=False,
                                              bluez=False, adsp=True, sound=True, auto_hibern8=150000)))
        timer = self.directory / 'auto_hibern8'
        timer.write_text('0')
        audio = Mock(side_effect=OSError('codec unavailable'))
        with patch.dict(self.runtime, restore_audio=audio, restore_bluetooth=Mock(),
                        AUTO_HIBERN8=timer, driver=lambda device: self.runtime['UFS_DRIVER']), patch('sys.stderr'):
            with self.assertRaisesRegex(RuntimeError, 'incomplete for audio'):
                self.runtime['after']('boot')
        self.assertEqual(int(timer.read_text()), 150000)
        self.assertTrue(self.state.exists())

    def test_prep_records_timer_before_changing_it(self):
        timer = self.directory / 'auto_hibern8'
        timer.write_text('150000')
        dsp = self.directory / 'adsp-state'
        dsp.write_text('offline')

        def set_timer(value):
            self.assertEqual(value, 0)
            self.assertEqual(json.loads(self.state.read_text())['auto_hibern8'], 150000)
            raise OSError('timer refused write')

        fake_systemctl = Mock(return_value=Mock(returncode=3))
        with patch.dict(self.runtime, wifi_port=lambda: (None, None), adsp_state=lambda: dsp,
                        sound_available=lambda: False, read_auto_hibern8=lambda: 150000,
                        set_auto_hibern8=set_timer, driver=lambda device: None), \
                patch('subprocess.run', fake_systemctl):
            with self.assertRaisesRegex(OSError, 'timer refused write'):
                self.runtime['before']('boot')
        self.assertTrue(self.state.exists())

    def test_stale_recovery_record_cannot_touch_devices(self):
        self.state.write_text(json.dumps(dict(boot='other')))
        with self.assertRaisesRegex(RuntimeError, 'different boot'):
            self.runtime['after']('boot')
        self.assertTrue(self.state.is_file())

    def test_rescan_failure_restores_autoprobe(self):
        port = self.directory / 'port'
        port.mkdir()
        bus = port / 'bus'
        control = self.directory / 'drivers_autoprobe'
        control.write_text('1\n')
        changes = []

        def write(path, value):
            changes.append((path, value))
            if path == bus / 'rescan':
                self.assertEqual(control.read_text(), '0')
                raise OSError('PCI rescan failed')
            path.write_text(value)

        with patch.dict(self.runtime, wifi_port=lambda: (port, bus),
                        WLAN=port / '0000:01:00.0', AUTOPROBE=control, write=write):
            with self.assertRaisesRegex(OSError, 'PCI rescan failed'):
                self.runtime['restore_wifi']()
        self.assertEqual(changes, [(control, '0'), (bus / 'rescan', '1'), (control, '1')])
        self.assertEqual(control.read_text(), '1')
