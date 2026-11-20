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
        self.bluez_mask = self.directory / 'bluetooth.service'
        self.runtime['BLUEZ_MASK'] = self.bluez_mask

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

    def test_bluez_is_masked_until_hci_has_been_bound_again(self):
        bluetooth = self.directory / 'serial0-0'
        (bluetooth / 'of_node').mkdir(parents=True)
        (bluetooth / 'of_node/compatible').write_bytes(b'qcom,wcn7861-bt\0')
        dsp = self.directory / 'adsp-state'
        dsp.write_text('offline')
        calls = []

        def systemctl(args, **kwargs):
            action = args[-2] if args[-1] == 'bluetooth.service' else args[-1]
            if action in ('stop', 'start'):
                self.assertEqual(self.bluez_mask.exists(), action == 'stop')
            calls.append(action)
            return Mock(returncode=0)

        def change_driver(device, driver_path, action):
            self.assertEqual(device, bluetooth)
            self.assertEqual(driver_path, self.runtime['BT_DRIVER'])
            self.assertTrue(self.bluez_mask.is_file())
            inode = self.bluez_mask.stat()
            self.assertEqual(json.loads(self.state.read_text())['bluez_mask'],
                             [inode.st_dev, inode.st_ino])
            calls.append(action)

        with patch.dict(self.runtime, wifi_port=lambda: (None, None), adsp_state=lambda: dsp,
                        BLUETOOTH=bluetooth,
                        driver=lambda device: self.runtime['BT_DRIVER'] if device == bluetooth else None,
                        sound_available=lambda: False, read_auto_hibern8=lambda: 150000,
                        set_auto_hibern8=Mock(), set_adsp=Mock(), change_driver=change_driver), \
                patch('subprocess.run', side_effect=systemctl), \
                patch('subprocess.check_output', side_effect=['loaded', 'masked', 'error']), \
                patch('builtins.print'):
            self.runtime['before']('boot')
            self.runtime['after']('boot')
        self.assertEqual(calls[1:], ['daemon-reload', 'stop', 'unbind', 'bind', 'daemon-reload', 'start'])
        self.assertFalse(self.bluez_mask.exists())
        self.assertFalse(self.state.exists())

    def test_bluetooth_rollback_releases_only_its_own_mask(self):
        self.bluez_mask.symlink_to('/dev/null')
        with patch.dict(self.runtime, change_driver=Mock(side_effect=OSError('bind failed'))), \
                patch('subprocess.run') as systemctl:
            with self.assertRaisesRegex(OSError, 'bind failed'):
                self.runtime['restore_bluetooth'](dict(bluetooth=True, bluez=True, bluez_mask=[0, 0]))
            self.assertTrue(self.bluez_mask.is_symlink())
            inode = self.bluez_mask.lstat()
            with self.assertRaisesRegex(OSError, 'bind failed'):
                self.runtime['restore_bluetooth'](dict(bluetooth=True, bluez=True,
                                                       bluez_mask=[inode.st_dev, inode.st_ino]))
            self.assertFalse(self.bluez_mask.is_symlink())
        self.assertEqual(systemctl.call_count, 2)

    def test_post_hook_restores_audio_and_leaves_routine_recovery_armed(self):
        record = dict(boot='boot', adsp=True, sound=True, wifi=False, bluetooth=False,
                      bluez=False, auto_hibern8=150000)
        self.state.write_text(json.dumps(record))
        audio, timer = Mock(), Mock()
        with patch.dict(self.runtime, restore_audio=audio, set_auto_hibern8=timer), patch('builtins.print'):
            self.runtime['audio_before_thaw']('boot')
            audio.assert_called_once_with(record)
            timer.assert_not_called()
            self.assertEqual(json.loads(self.state.read_text()), record)
            self.runtime['after']('boot')
        self.assertEqual(audio.call_count, 2)
        timer.assert_called_once_with(150000)
        self.assertFalse(self.state.exists())

    def test_post_hook_requires_this_boot_and_a_previously_running_dsp(self):
        audio = Mock()
        with patch.dict(self.runtime, restore_audio=audio):
            self.runtime['audio_before_thaw']('boot')
            self.state.write_text(json.dumps(dict(boot='boot', adsp=False)))
            self.runtime['audio_before_thaw']('boot')
            self.state.write_text(json.dumps(dict(boot='other', adsp=True)))
            with self.assertRaisesRegex(RuntimeError, 'different boot'):
                self.runtime['audio_before_thaw']('boot')
        audio.assert_not_called()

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
