"""Unit tests for worker native logging isolation and A/B benchmark aggregation."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'agent'))
sys.path.insert(0, str(ROOT / 'tools'))

import benchmark_worker_logging as ab_tool
from chart_worker import play
from playback_controller import PlaybackOptions
from playback_timer import (
    NATIVE_LOGGING_ENV,
    configure_worker_native_logging,
    inspect_native_log_file,
    resolve_native_logging_mode,
)


class _FakeLoggingLevel:
    Off = 0
    Error = 2


class WorkerLoggingTests(unittest.TestCase):
    def test_resolve_mode_precedence_and_validation(self):
        self.assertEqual(resolve_native_logging_mode(None, environ={}), 'off')
        self.assertEqual(resolve_native_logging_mode(None, environ={NATIVE_LOGGING_ENV: 'file'}), 'file')
        self.assertEqual(resolve_native_logging_mode('file', environ={NATIVE_LOGGING_ENV: 'off'}), 'file')
        self.assertEqual(resolve_native_logging_mode(' OFF ', environ={}), 'off')
        with self.assertRaisesRegex(ValueError, '原生日志模式'):
            resolve_native_logging_mode('verbose', environ={})
        with self.assertRaisesRegex(ValueError, '原生日志模式'):
            resolve_native_logging_mode(None, environ={NATIVE_LOGGING_ENV: 'invalid'})

    def test_configure_off_never_sets_log_dir_or_creates_debug_folder(self):
        tasker = Mock()
        tasker.set_stdout_level.return_value = True
        tasker.set_save_draw.return_value = True
        tasker.set_save_on_error.return_value = True
        with tempfile.TemporaryDirectory() as folder:
            info = configure_worker_native_logging(
                folder, 'off', tasker_cls=tasker, logging_level_cls=_FakeLoggingLevel)
            tasker.set_log_dir.assert_not_called()
            tasker.set_stdout_level.assert_called_once_with(0)
            tasker.set_save_draw.assert_called_once_with(False)
            tasker.set_save_on_error.assert_called_once_with(False)
            self.assertEqual(info['native_logging_mode'], 'off')
            self.assertIsNone(info['native_log'])
            self.assertFalse(info['native_log_dir_configured'])
            self.assertFalse((Path(folder) / 'debug').exists())
            self.assertEqual(inspect_native_log_file(folder),
                             {'native_log_file_present': False, 'native_log_bytes': 0})

    def test_configure_file_creates_debug_dir_and_sets_log_dir(self):
        tasker = Mock()
        tasker.set_stdout_level.return_value = True
        tasker.set_save_draw.return_value = True
        tasker.set_save_on_error.return_value = True
        tasker.set_log_dir.return_value = True
        with tempfile.TemporaryDirectory() as folder:
            info = configure_worker_native_logging(
                folder, 'file', tasker_cls=tasker, logging_level_cls=_FakeLoggingLevel)
            expected_dir = Path(folder) / 'debug'
            tasker.set_log_dir.assert_called_once_with(expected_dir)
            tasker.set_stdout_level.assert_called_once_with(0)
            self.assertEqual(info['native_logging_mode'], 'file')
            self.assertEqual(info['native_log'], str(expected_dir / 'maafw.log'))
            self.assertTrue(info['native_log_dir_configured'])
            self.assertTrue(expected_dir.is_dir())
            (expected_dir / 'maafw.log').write_text('hello', encoding='utf8')
            self.assertEqual(inspect_native_log_file(folder),
                             {'native_log_file_present': True, 'native_log_bytes': 5})

    def _run_worker_prep(self, folder, *, native_logging=None, connect_ok=True):
        destination = Path(folder)
        chart = destination / 'chart.json'
        chart.write_text(json.dumps([
            {'type': 'BPM', 'beat': 0, 'bpm': 120},
            {'type': 'Single', 'beat': 2, 'lane': 3},
        ]), encoding='utf8')
        cfg = {
            'chart': {'path': str(chart), 'sha256': hashlib.sha256(chart.read_bytes()).hexdigest()},
            'controller': {},
            'jitter': 'medium',
            'seed': 7,
            'start_mode': 'online',
        }
        if native_logging is not None:
            cfg['native_logging'] = native_logging
        config = destination / 'config.json'
        config.write_text(json.dumps(cfg), encoding='utf8')
        (destination / 'stop').write_text('stop', encoding='utf8')

        def make_ctrl():
            return SimpleNamespace(
                set_screenshot_target_short_side=Mock(),
                post_connection=lambda: SimpleNamespace(job_id='c', wait=lambda: SimpleNamespace(succeeded=connect_ok)),
                post_screencap=lambda: SimpleNamespace(wait=lambda: SimpleNamespace(succeeded=True)),
                cached_image=SimpleNamespace(shape=(720, 1280, 3)),
                post_click=Mock(),
                post_touch_up=Mock(),
            )

        resource = SimpleNamespace(
            post_bundle=lambda bundle: SimpleNamespace(wait=lambda: SimpleNamespace(succeeded=True)),
            register_custom_action=Mock(),
        )
        tasker_cls = Mock()
        tasker_cls.set_log_dir.return_value = True
        tasker_cls.set_stdout_level.return_value = True
        tasker_cls.set_save_draw.return_value = True
        tasker_cls.set_save_on_error.return_value = True
        with patch('maa.controller.AdbController', side_effect=[make_ctrl(), make_ctrl()]), \
                patch('maa.resource.Resource', return_value=resource), \
                patch('maa.tasker.Tasker', tasker_cls), \
                patch('maa.toolkit.Toolkit.init_option') as init_option, \
                patch('chart_worker.playback_options', return_value=PlaybackOptions(
                    'unused', 'unused', {'extras': {'mumu': {'enable': True}}}, 12, 'toolkit_discovery', -9, -1)):
            code = play(config)
        report = json.loads((destination / 'playback.json').read_text(encoding='utf8'))
        return code, report, tasker_cls, init_option

    def test_worker_off_mode_never_calls_init_option_or_set_log_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            _, report, tasker_cls, init_option = self._run_worker_prep(folder, native_logging='off')
            init_option.assert_not_called()
            tasker_cls.set_log_dir.assert_not_called()
            self.assertEqual(report['backend']['native_logging_mode'], 'off')
            self.assertIsNone(report['backend']['native_log'])
            self.assertFalse(report['backend']['native_log_file_present'])
            self.assertEqual(report['backend']['native_log_bytes'], 0)
            self.assertEqual(report['backend']['enabled_extras'], ['mumu'])

    def test_worker_connection_failure_in_off_mode_includes_repro_hint(self):
        with tempfile.TemporaryDirectory() as folder:
            code, report, _, _ = self._run_worker_prep(folder, native_logging='off', connect_ok=False)
            self.assertEqual(code, 1)
            self.assertIn(NATIVE_LOGGING_ENV, report['error'])

    def test_worker_defaults_to_off_mode_after_ab_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.dict('os.environ', {}, clear=False):
                os.environ.pop(NATIVE_LOGGING_ENV, None)
                _, report, tasker_cls, init_option = self._run_worker_prep(folder, native_logging=None)
            init_option.assert_not_called()
            tasker_cls.set_log_dir.assert_not_called()
            self.assertEqual(report['backend']['native_logging_mode'], 'off')
            self.assertIsNone(report['backend']['native_log'])
            self.assertFalse(report['backend']['native_log_file_present'])

    def test_worker_explicit_file_mode_sets_log_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            _, report, tasker_cls, init_option = self._run_worker_prep(folder, native_logging='file')
            init_option.assert_not_called()
            tasker_cls.set_log_dir.assert_called_once_with(Path(folder) / 'debug')
            self.assertEqual(report['backend']['native_logging_mode'], 'file')

    def test_ab_benchmark_schedule_and_summary_validation(self):
        plan = ab_tool.interleaved_schedule(3, first='off')
        self.assertEqual([r['native_logging'] for r in plan], ['off', 'file', 'off', 'file', 'off', 'file'])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            runs = []
            for idx, (mode, present, size, submits) in enumerate([
                ('file', True, 4096, [12.0, 45.0, 180.0]),
                ('off', False, 0, [2.0, 4.0, 6.0]),
            ], 1):
                run_dir = root / f'run{idx}'
                run_dir.mkdir()
                (run_dir / 'playback.json').write_text(json.dumps({
                    'status': 'input_complete',
                    'seed': 42,
                    'chart': {'song_id': '306', 'difficulty': 'expert'},
                    'backend': {
                        'native_logging_mode': mode,
                        'native_log_file_present': present,
                        'native_log_bytes': size,
                    },
                    'recoveries': [] if mode == 'off' else [{}],
                    'events': [{'submit_ms': s, 'wait_ms': 1.0, 'api_ms': s + 1.0, 'late_ms': 0.5} for s in submits],
                }), encoding='utf8')
                runs.append(ab_tool.load_run_summary(run_dir))
            summary = ab_tool.summarize_ab_runs(runs)
            self.assertEqual(summary['warnings'], [])
            self.assertTrue(summary['groups']['file']['log_isolation_all_valid'])
            self.assertTrue(summary['groups']['off']['log_isolation_all_valid'])
            self.assertEqual(summary['groups']['file']['pooled_timing']['metrics']['submit_ms']['over_150ms'], 1)
            self.assertEqual(summary['groups']['off']['pooled_timing']['metrics']['submit_ms']['over_150ms'], 0)
            self.assertLess(summary['delta_off_minus_file']['submit_ms']['max'], 0)
            self.assertIn('submit_ms', ab_tool.format_markdown_table(summary))

            # Verify invalid off-mode log presence raises a warning in the summary.
            runs[1]['log_isolation_valid'] = False
            warned = ab_tool.summarize_ab_runs(runs)
            self.assertTrue(warned['warnings'])


if __name__ == '__main__':
    unittest.main()
