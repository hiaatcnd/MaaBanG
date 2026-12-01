"""Unit tests for Windows 1 ms timer scope, hybrid wait, stop throttling and stats."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'agent'))

from playback_timer import HighResolutionTimer, StopSignal, summarize_event_timings, wait_until


class PlaybackTimerTests(unittest.TestCase):
    def test_high_res_timer_pairs_begin_and_end_on_normal_and_exception_exit(self):
        winmm = Mock()
        winmm.timeBeginPeriod.return_value = 0
        with HighResolutionTimer(1, platform='win32', winmm=winmm) as timer:
            self.assertTrue(timer.active)
            self.assertEqual(timer.status()['period_ms'], 1)
        self.assertFalse(timer.active)
        winmm.timeBeginPeriod.assert_called_once_with(1)
        winmm.timeEndPeriod.assert_called_once_with(1)

        winmm.reset_mock()
        with self.assertRaisesRegex(RuntimeError, 'boom'):
            with HighResolutionTimer(1, platform='win32', winmm=winmm) as timer:
                self.assertTrue(timer.active)
                raise RuntimeError('boom')
        self.assertFalse(timer.active)
        winmm.timeEndPeriod.assert_called_once_with(1)

    def test_high_res_timer_degrades_safely_on_failure_or_non_windows(self):
        winmm = Mock()
        winmm.timeBeginPeriod.return_value = 97
        with HighResolutionTimer(1, platform='win32', winmm=winmm) as timer:
            self.assertFalse(timer.active)
            self.assertIn('97', timer.error)
        winmm.timeEndPeriod.assert_not_called()

        linux_winmm = Mock()
        with HighResolutionTimer(1, platform='linux', winmm=linux_winmm) as timer:
            self.assertFalse(timer.active)
            self.assertIsNone(timer.error)
        linux_winmm.timeBeginPeriod.assert_not_called()

        with self.assertRaises(ValueError):
            HighResolutionTimer(0)

    def test_stop_signal_throttles_file_polls_and_honors_memory_flags(self):
        now = [10.0]
        observer_failed = threading.Event()
        with tempfile.TemporaryDirectory() as folder:
            stop_path = Path(folder) / 'stop'
            signal = StopSignal(stop_path, observer_failed, clock=lambda: now[0], poll_interval_s=0.025)
            self.assertIsNone(signal.reason(allow_io=True))
            self.assertEqual(signal.file_polls, 1)
            now[0] = 10.010
            self.assertIsNone(signal.reason(allow_io=True))
            self.assertEqual(signal.file_polls, 1)  # Throttled within 25 ms.
            now[0] = 10.030
            stop_path.write_text('stop', encoding='utf8')
            # Spin window with allow_io=False must not hit disk.
            self.assertIsNone(signal.reason(allow_io=False))
            self.assertEqual(signal.file_polls, 1)
            # Coarse check polls disk and latches requested event in memory.
            self.assertEqual(signal.reason(allow_io=True), 'stop')
            self.assertEqual(signal.file_polls, 2)
            # Subsequent spin check sees latched memory event without disk I/O.
            self.assertEqual(signal.reason(allow_io=False), 'stop')
            self.assertEqual(signal.file_polls, 2)

        observer_failed.set()
        signal2 = StopSignal(Path('nonexistent-stop-file'), observer_failed, clock=lambda: 0.0)
        self.assertEqual(signal2.reason(allow_io=False), 'observer')
        self.assertEqual(signal2.file_polls, 0)

    def test_wait_until_uses_coarse_sleep_then_micro_spin_without_disk_io(self):
        now = [0.0]
        sleeps = []
        stop_io_flags = []

        def clock():
            return now[0]

        def sleeper(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        def check_stop(allow_io=True):
            stop_io_flags.append(allow_io)
            if not allow_io:
                now[0] += 0.0005  # Simulate clock advancing during micro-spin.

        sent, target, meta = wait_until(
            lambda t: (0.012, 'meta'),
            check_stop=check_stop,
            clock=clock,
            sleeper=sleeper,
            spin_window_s=0.002,
            max_sleep_s=0.005,
            sleep_margin_s=0.0015,
        )
        self.assertGreaterEqual(sent, 0.012)
        self.assertEqual(target, 0.012)
        self.assertEqual(meta, 'meta')
        self.assertTrue(sleeps)
        self.assertTrue(all(0.0005 <= s <= 0.005 for s in sleeps))
        self.assertIn(True, stop_io_flags)
        self.assertIn(False, stop_io_flags)

    def test_wait_until_returns_immediately_when_already_late_and_propagates_stop(self):
        sleeper = Mock()
        sent, target, meta = wait_until(
            lambda t: (1.0, 0.0),
            check_stop=lambda allow_io=True: None,
            clock=lambda: 1.25,
            sleeper=sleeper,
        )
        self.assertEqual((sent, target, meta), (1.25, 1.0, 0.0))
        sleeper.assert_not_called()

        def abort_in_spin(allow_io=True):
            if not allow_io:
                raise RuntimeError('任务已停止')

        with self.assertRaisesRegex(RuntimeError, '已停止'):
            wait_until(
                lambda t: (0.001, 0.0),
                check_stop=abort_in_spin,
                clock=lambda: 0.0,
                sleeper=sleeper,
                spin_window_s=0.002,
            )

    def test_summarize_event_timings_quantiles_and_thresholds(self):
        events = [
            {'late_ms': 0.2, 'submit_ms': 1.0, 'wait_ms': 2.0, 'api_ms': 3.0},
            {'late_ms': 0.8, 'submit_ms': 35.0, 'wait_ms': None, 'api_ms': 36.0},
            {'late_ms': 160.0, 'submit_ms': 200.0, 'wait_ms': 5.0, 'api_ms': 205.0},
        ]
        summary = summarize_event_timings(events)
        self.assertEqual(summary['event_count'], 3)
        self.assertEqual(summary['metrics']['submit_ms']['over_30ms'], 2)
        self.assertEqual(summary['metrics']['submit_ms']['over_150ms'], 1)
        self.assertEqual(summary['metrics']['wait_ms']['count'], 2)
        self.assertEqual(summary['metrics']['late_ms']['max'], 160.0)
        empty = summarize_event_timings([])
        self.assertEqual(empty['event_count'], 0)
        self.assertIsNone(empty['metrics']['late_ms']['p50'])


if __name__ == '__main__':
    unittest.main()
