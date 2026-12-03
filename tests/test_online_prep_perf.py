"""Verify P0 online preparation optimizations and their safety boundaries."""
import copy
import json
from pathlib import Path
import re
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'agent'))
from chart_policy import ChartOptions, ChartSelection
from chart_worker import needs_pre_stage_overlay_check
from online_errors import has_modal_overlay, match_shared_ocr_node
from online_live import OnlineFatal, OnlineLiveFlow, READY_SUBMIT_REUSE_SECONDS
from online_policy import RoomClock, RoomInterrupted


def load_fixture(relative):
    return np.asarray(Image.open(ROOT / 'tests/fixtures' / relative).convert('RGB'))[:, :, ::-1].copy()


def online_nodes(*names):
    pipeline = json.loads((ROOT / 'assets/resource/pipeline/online_live.json').read_text(encoding='utf-8'))
    return {
        name: {
            'enabled': True,
            'inverse': False,
            'recognition': {
                'type': 'OCR',
                'param': {'index': 0, **{k: v for k, v in pipeline[name].items() if k != 'recognition'}},
            },
        }
        for name in names
    }


def make_non_modal_frame():
    frame = np.full((720, 1280, 3), 80, dtype=np.uint8)
    return frame


class ModalOverlayGateTests(unittest.TestCase):
    def test_fixtures_distinguish_normal_room_pages_from_real_modals(self):
        normal_pages = (
            'coop/ready.png',
            'coop/song.png',
            'coop/shuffle.png',
            'versus/ready.png',
            'versus/room_free.png',
        )
        for relative in normal_pages:
            path = ROOT / 'tests/fixtures' / relative
            if path.is_file():
                with self.subTest(normal=relative):
                    self.assertFalse(has_modal_overlay(load_fixture(relative)))

        modal_pages = (
            'online_recovery/connection_failed.png',
            'online_recovery/matching_timeout.png',
            'notifications/band_story.png',
            'notifications/trial_goals.png',
        )
        for relative in modal_pages:
            path = ROOT / 'tests/fixtures' / relative
            if path.is_file():
                with self.subTest(modal=relative):
                    self.assertTrue(has_modal_overlay(load_fixture(relative)))

    def test_degenerate_or_stub_frames_never_bypass_error_checks(self):
        self.assertTrue(has_modal_overlay(None))
        self.assertTrue(has_modal_overlay(object()))
        self.assertTrue(has_modal_overlay(np.zeros((720, 1280, 3), dtype=np.uint8)))


class GuardRoomAndHeaderMergeTests(unittest.TestCase):
    def make_flow(self, frame, texts_by_roi=None, matched_headers=None):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        nodes = online_nodes('OL_Fatal', 'OL_Disconnected', 'OL_RoomPage', 'OL_CoopSongPage', 'OL_RandomSong')
        texts_by_roi = texts_by_roi or {}
        matched_headers = set(matched_headers or ())
        job = SimpleNamespace(wait=Mock(return_value=SimpleNamespace(succeeded=True)))
        controller = SimpleNamespace(
            cached_image=frame,
            post_screencap=Mock(return_value=job),
            post_click=Mock(return_value=job),
        )

        def recognize(name, image, override=None):
            if name in nodes:
                params = {**nodes[name]['recognition']['param'], **(override or {}).get(name, {})}
                patterns = params['expected']
                if isinstance(patterns, str):
                    patterns = [patterns]
                pool = texts_by_roi.get(tuple(params['roi']), [])
                hits = [
                    SimpleNamespace(text=text, score=.99, box=[400, 300, 150, 30])
                    for text in pool
                    if any(re.search(p, text) for p in patterns)
                ]
            else:
                hits = [SimpleNamespace(text=name, score=.99, box=[1010, 580, 220, 100])] if name in matched_headers else []
            return SimpleNamespace(hit=bool(hits), filtered_results=hits, best_result=hits[0] if hits else None)

        context = SimpleNamespace(
            tasker=SimpleNamespace(controller=controller, stopping=False),
            get_node_data=Mock(side_effect=lambda name: copy.deepcopy(nodes.get(name))),
            run_recognition=Mock(side_effect=recognize),
        )
        flow = OnlineLiveFlow(context, ChartOptions.parse({'mode': 'coop', 'fire': 0}), folder.name)
        flow.foreground_package = Mock(return_value='com.bilibili.star.bili')
        flow.room_active = True
        flow.left_entry = True
        flow.room_clock = RoomClock(time.monotonic())
        return flow

    def test_guard_room_skips_large_error_ocr_on_non_modal_frame_and_merges_headers(self):
        frame = make_non_modal_frame()
        flow = self.make_flow(frame, texts_by_roi={(110, 50, 340, 45): ['随机选曲']})
        flow.snap()
        # Same-frame header checks reuse the single OCR run during guard_room().
        self.assertIsNone(flow._match_header('OL_CoopSongPage'))
        self.assertIsNotNone(flow._match_header('OL_RandomSong'))
        called_names = [call.args[0] for call in flow.ctx.run_recognition.call_args_list]
        self.assertNotIn('OL_Fatal', called_names)
        self.assertNotIn('OL_Disconnected', called_names)
        self.assertEqual(called_names.count('OL_RoomPage'), 1)
        self.assertNotIn('OL_CoopSongPage', called_names)
        self.assertNotIn('OL_RandomSong', called_names)

    def test_guard_room_immediately_detects_bright_modal_disconnect_and_fatal(self):
        modal = make_non_modal_frame()
        modal[260:385, 350:930] = 250
        for text, exc_type in (('房间已解散', RoomInterrupted), ('正在维护', OnlineFatal)):
            with self.subTest(text=text):
                flow = self.make_flow(modal, texts_by_roi={(240, 130, 800, 455): [text]})
                with self.assertRaisesRegex(exc_type, text):
                    flow.snap()
                called_names = [call.args[0] for call in flow.ctx.run_recognition.call_args_list]
                self.assertIn('OL_Fatal', called_names)

    def test_await_final_unknown_frame_forces_room_error_check_and_throttles_waiting_save(self):
        frame = make_non_modal_frame()
        flow = self.make_flow(frame, texts_by_roi={(240, 130, 800, 455): ['连接中断']})
        flow.pause = Mock()
        flow.save_frame = Mock()
        with self.assertRaisesRegex(RoomInterrupted, '连接中断'):
            flow.await_final()
        called_names = [call.args[0] for call in flow.ctx.run_recognition.call_args_list]
        self.assertIn('OL_Fatal', called_names)
        flow.save_frame.assert_not_called()

    def test_await_final_prunes_matching_and_fullscreen_ocr_after_random_song(self):
        frame = make_non_modal_frame()
        flow = self.make_flow(frame)
        flow.current_attempt = {}
        flow.coop_song_submitted = True
        flow.pause = Mock()
        flow.save_frame = Mock()
        flow.room_clock = RoomClock(0)

        # Sequence: RandomSong -> transition -> transition -> FinalConfirm.
        step = [0]
        header_seq = ['随机选曲', '', '', '']
        final_seq = [False, False, False, True]

        def step_snap():
            idx = step[0]
            step[0] += 1
            flow.invalidate_frame_recognition()
            flow.image = frame
            flow._step_idx = idx
            return frame

        flow.snap = Mock(side_effect=step_snap)
        flow.is_final_page = Mock(side_effect=lambda: final_seq[flow._step_idx])
        flow.ready_loading = Mock(return_value=False)
        flow.hit_text = Mock(return_value=None)
        flow.room_error = Mock(return_value=None)
        flow._match_header = Mock(side_effect=lambda target: (
            object() if target == 'OL_RandomSong' and header_seq[flow._step_idx] == '随机选曲' else None
        ))
        flow.reco = Mock(return_value=None)

        with patch('online_live.time.monotonic', return_value=25.):
            flow.await_final()

        # After submission and RandomSong, neither matching prompts nor full-screen OL_Matching run.
        flow.hit_text.assert_not_called()
        flow.reco.assert_not_called()
        # Two consecutive transition frames save coop_waiting.png only once.
        flow.save_frame.assert_called_once_with('coop_waiting.png')

    def test_unspecified_song_submission_does_not_write_duplicate_screenshot(self):
        with tempfile.TemporaryDirectory() as folder:
            flow = OnlineLiveFlow(
                SimpleNamespace(tasker=SimpleNamespace(controller=None, stopping=False)),
                ChartOptions.parse({'mode': 'coop', 'coop_song': ''}),
                folder,
            )
            flow.current_attempt = {}
            flow.save_frame = Mock()
            flow.tap_hit = Mock()
            flow.ready_loading = Mock(return_value=False)
            button = object()
            flow.hit_text = Mock(return_value=button)
            self.assertTrue(flow.submit_coop_song())
            flow.save_frame.assert_called_once_with('coop_song_page.png')
            flow.tap_hit.assert_called_once_with(button)


class ReadyFrameReuseTests(unittest.TestCase):
    def make_flow(self):
        flow = OnlineLiveFlow.__new__(OnlineLiveFlow)
        flow.settings = ChartOptions.parse({'mode': 'coop', 'fire': 0})
        flow.image = make_non_modal_frame()
        flow.room_clock = RoomClock(0)
        flow.current_attempt = {}
        flow.report = {'state': 'preparing', 'attempts': 1, 'completed_rounds': 0}
        flow._ready_submit_frame = None
        flow._final_star_pair = None
        flow.check_stop = Mock()
        flow.snap = Mock()
        flow.state = Mock()
        flow.quick_tap = Mock()
        flow.reco = Mock(return_value=SimpleNamespace(box=[1010, 580, 220, 100]))
        flow.loading_final_page = Mock(return_value=False)
        return flow

    def test_fresh_marked_frame_reuses_capture_once_then_requires_new_snap(self):
        flow = self.make_flow()
        selection = ChartSelection('564', 'expert')
        with patch('online_live.time.monotonic', side_effect=[10.0, 10.1, 10.1, 10.2, 10.2]):
            flow.mark_ready_submit_frame(selection)
            flow.submit_online_ready(selection)
            flow.snap.assert_not_called()
            flow.quick_tap.assert_called_once_with(1120, 630)
            # Token was one-shot: a second submission must capture fresh.
            flow.submit_online_ready(selection)
            flow.snap.assert_called_once_with()

    def test_expired_changed_or_invalidated_frame_forces_fresh_snap(self):
        selection = ChartSelection('564', 'expert')
        other = ChartSelection('91', 'expert')

        # Expired beyond READY_SUBMIT_REUSE_SECONDS
        flow = self.make_flow()
        with patch('online_live.time.monotonic', side_effect=[10.0, 10.0 + READY_SUBMIT_REUSE_SECONDS + 0.1,
                                                              10.0 + READY_SUBMIT_REUSE_SECONDS + 0.1]):
            flow.mark_ready_submit_frame(selection)
            flow.submit_online_ready(selection)
        flow.snap.assert_called_once_with()

        # Frame replaced
        flow = self.make_flow()
        with patch('online_live.time.monotonic', return_value=10.0):
            flow.mark_ready_submit_frame(selection)
            flow.image = make_non_modal_frame()
            flow.submit_online_ready(selection)
        flow.snap.assert_called_once_with()

        # Selection mismatch
        flow = self.make_flow()
        with patch('online_live.time.monotonic', return_value=10.0):
            flow.mark_ready_submit_frame(selection)
            flow.submit_online_ready(other)
        flow.snap.assert_called_once_with()

        # Invalidated by input / recognition reset
        flow = self.make_flow()
        with patch('online_live.time.monotonic', return_value=10.0):
            flow.mark_ready_submit_frame(selection)
            flow.invalidate_frame_recognition()
            flow.submit_online_ready(selection)
        flow.snap.assert_called_once_with()


class PreStageWorkerOverlayGateTests(unittest.TestCase):
    def test_grace_window_skips_normal_frame_but_catches_bright_dialog_immediately(self):
        normal = make_non_modal_frame()
        modal = normal.copy()
        modal[260:385, 350:930] = 250

        # Normal ready page during initial 1.5s grace window: no OCR contention.
        self.assertFalse(needs_pre_stage_overlay_check(normal, elapsed=0.05, since_last_check=0.55))
        self.assertFalse(needs_pre_stage_overlay_check(normal, elapsed=1.49, since_last_check=1.99))
        # Once past grace window, periodic check runs at >= 2.0s intervals.
        self.assertTrue(needs_pre_stage_overlay_check(normal, elapsed=1.50, since_last_check=2.00))
        self.assertFalse(needs_pre_stage_overlay_check(normal, elapsed=2.00, since_last_check=0.50))
        self.assertTrue(needs_pre_stage_overlay_check(normal, elapsed=3.50, since_last_check=2.00))

        # Bright disconnect/fatal modal is caught immediately even inside grace window.
        self.assertTrue(needs_pre_stage_overlay_check(modal, elapsed=0.01, since_last_check=0.51))
        self.assertFalse(needs_pre_stage_overlay_check(modal, elapsed=0.20, since_last_check=0.19))
        self.assertTrue(needs_pre_stage_overlay_check(modal, elapsed=0.55, since_last_check=0.54))


class AsyncFrameSaverTests(unittest.TestCase):
    def test_async_save_frame_copies_buffer_and_flushes_cleanly(self):
        with tempfile.TemporaryDirectory() as folder:
            flow = OnlineLiveFlow(
                SimpleNamespace(tasker=SimpleNamespace(controller=None, stopping=False)),
                ChartOptions.parse({'mode': 'coop', 'fire': 0}),
                folder,
            )
            frame = np.zeros((32, 32, 3), dtype=np.uint8)
            frame[:, :] = [10, 20, 200]  # BGR -> RGB (200, 20, 10)
            flow.image = frame
            flow.save_frame('first.png')
            # Mutate buffer immediately to prove save_frame copied before enqueuing.
            frame[:, :] = [0, 255, 0]
            flow.save_frame('second.png')
            flow.flush_saved_frames(close=True)
            first = np.asarray(Image.open(Path(folder) / 'first.png'))
            second = np.asarray(Image.open(Path(folder) / 'second.png'))
            self.assertEqual(tuple(first[0, 0]), (200, 20, 10))
            self.assertEqual(tuple(second[0, 0]), (0, 255, 0))
            self.assertIsNone(flow._frame_save_thread)


class ForegroundPackageFastPathTests(unittest.TestCase):
    def test_uses_device_grep_first_and_falls_back_on_error(self):
        flow = OnlineLiveFlow.__new__(OnlineLiveFlow)
        flow.controller = SimpleNamespace(info={'adb_path': 'adb', 'adb_serial': '127.0.0.1:16384'})
        ok = SimpleNamespace(returncode=0, stdout='  topResumedActivity=ActivityRecord{abc u0 com.bilibili.star.bili/.Main}\n')
        with patch('online_live.subprocess.run', return_value=ok) as run:
            self.assertEqual(flow.foreground_package(), 'com.bilibili.star.bili')
            run.assert_called_once()
            self.assertIn('grep -E', run.call_args.args[0][-1])

        fail = SimpleNamespace(returncode=127, stdout='')
        fallback = SimpleNamespace(returncode=0, stdout='mResumedActivity: ActivityRecord{def u0 com.mumu.launcher/.Home}\n')
        with patch('online_live.subprocess.run', side_effect=[fail, fallback]) as run:
            self.assertEqual(flow.foreground_package(), 'com.mumu.launcher')
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[0][-3:], ['dumpsys', 'activity', 'activities'])


class StandbyWorkerPrewarmTests(unittest.TestCase):
    def _fake_backends(self):
        def job(name):
            return SimpleNamespace(job_id=name, wait=lambda: SimpleNamespace(succeeded=True))
        controllers = [
            SimpleNamespace(
                set_screenshot_target_short_side=Mock(),
                post_connection=lambda name=name: job(name + '.connect'),
                post_screencap=lambda name=name: job(name + '.capture'),
                cached_image=SimpleNamespace(shape=(720, 1280, 3)),
                post_click=Mock(),
                post_touch_up=Mock(),
            )
            for name in ('touch', 'observer')
        ]
        resource = SimpleNamespace(post_bundle=lambda bundle: job('resource'), register_custom_action=Mock())
        return controllers, resource

    def test_standby_worker_arms_on_job_and_rejects_mismatched_start_token(self):
        import hashlib
        import threading
        from chart_worker import play
        from playback_controller import PlaybackOptions

        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder)
            chart_path = dest / 'chart.json'
            chart_path.write_text(json.dumps([
                {'type': 'BPM', 'beat': 0, 'bpm': 120},
                {'type': 'Single', 'beat': 2, 'lane': 3},
            ]), encoding='utf8')
            sha = hashlib.sha256(chart_path.read_bytes()).hexdigest()
            config_path = dest / 'config.json'
            config_path.write_text(json.dumps({
                'controller': {}, 'start_mode': 'online', 'native_logging': 'off', 'standby': True,
            }), encoding='utf8')
            controllers, resource = self._fake_backends()

            def feed_job_and_wrong_token():
                deadline = time.monotonic() + 5
                while not (dest / 'standby_ready').exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue((dest / 'standby_ready').exists())
                self.assertFalse((dest / 'armed').exists())
                (dest / 'job.json').write_text(json.dumps({
                    'chart': {'path': str(chart_path), 'sha256': sha},
                    'jitter': 'medium', 'seed': 7, 'avoid_full_combo': False,
                    'attempt_id': 'token-expected',
                }), encoding='utf8')
                while not (dest / 'armed').exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual((dest / 'armed').read_text(encoding='utf8').strip(), 'token-expected')
                # Write mismatched token to verify worker refuses to proceed.
                (dest / 'start').write_text('token-stale', encoding='utf8')

            feeder = threading.Thread(target=feed_job_and_wrong_token, daemon=True)
            feeder.start()
            with patch('maa.controller.AdbController', side_effect=controllers), \
                    patch('maa.resource.Resource', return_value=resource), \
                    patch('maa.tasker.Tasker'), patch('maa.toolkit.Toolkit.init_option'), \
                    patch('chart_worker.playback_options', return_value=PlaybackOptions(
                        'unused', 'unused', {}, 12, 'toolkit_discovery', -9, -1)):
                exit_code = play(config_path)
            feeder.join(timeout=5)
            self.assertEqual(exit_code, 1)
            report = json.loads((dest / 'playback.json').read_text(encoding='utf8'))
            self.assertIn('令牌不匹配', report['error'])
            self.assertIn('standby_ready', report['startup_timings_ms'])
            self.assertIn('standby_wait', report['startup_timings_ms'])
            for ctrl in controllers:
                ctrl.post_click.assert_not_called()

    def test_standby_worker_stops_cleanly_before_job_arrives(self):
        from chart_worker import play
        from playback_controller import PlaybackOptions

        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder)
            config_path = dest / 'config.json'
            config_path.write_text(json.dumps({
                'controller': {}, 'start_mode': 'online', 'native_logging': 'off', 'standby': True,
            }), encoding='utf8')
            (dest / 'stop').write_text('stop', encoding='utf8')
            controllers, resource = self._fake_backends()
            with patch('maa.controller.AdbController', side_effect=controllers), \
                    patch('maa.resource.Resource', return_value=resource), \
                    patch('maa.tasker.Tasker'), patch('maa.toolkit.Toolkit.init_option'), \
                    patch('chart_worker.playback_options', return_value=PlaybackOptions(
                        'unused', 'unused', {}, 12, 'toolkit_discovery', -9, -1)):
                exit_code = play(config_path)
            self.assertEqual(exit_code, 1)
            self.assertTrue((dest / 'standby_ready').exists())
            self.assertFalse((dest / 'armed').exists())

    def test_standby_worker_completes_avoid_full_combo_using_job_chart_duration(self):
        import hashlib
        import threading
        from chart_worker import play
        from playback_controller import PlaybackOptions

        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder)
            chart_path = dest / 'chart.json'
            chart_path.write_text(json.dumps([
                {'type': 'BPM', 'beat': 0, 'bpm': 120},
                {'type': 'Single', 'beat': 0.1, 'lane': 3},
                {'type': 'Single', 'beat': 0.2, 'lane': 3},
            ]), encoding='utf8')
            sha = hashlib.sha256(chart_path.read_bytes()).hexdigest()
            config_path = dest / 'config.json'
            config_path.write_text(json.dumps({
                'controller': {}, 'start_mode': 'online', 'native_logging': 'off', 'standby': True,
            }), encoding='utf8')
            controllers, resource = self._fake_backends()
            stage = np.zeros((720, 1280, 3), dtype=np.uint8)
            stage[587:589, 280:1000] = [255, 255, 0]
            stage[36:47, 980:1170] = [0, 255, 0]
            controllers[0].cached_image = stage
            controllers[0].post_touch_down = Mock(return_value=SimpleNamespace(wait=lambda: SimpleNamespace(succeeded=True)))
            controllers[0].post_touch_up = Mock(return_value=SimpleNamespace(wait=lambda: SimpleNamespace(succeeded=True)))
            controllers[1].cached_image = stage

            def feed_job_and_token():
                deadline = time.monotonic() + 5
                while not (dest / 'standby_ready').exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                (dest / 'job.json').write_text(json.dumps({
                    'chart': {'path': str(chart_path), 'sha256': sha, 'duration': 0.05},
                    'jitter': 'precise', 'seed': 7, 'avoid_full_combo': True,
                    'attempt_id': 'token-fc',
                }), encoding='utf8')
                while not (dest / 'armed').exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                (dest / 'start').write_text('token-fc', encoding='utf8')

            feeder = threading.Thread(target=feed_job_and_token, daemon=True)
            feeder.start()
            with patch('maa.controller.AdbController', side_effect=controllers), \
                    patch('maa.resource.Resource', return_value=resource), \
                    patch('maa.tasker.Tasker'), patch('maa.toolkit.Toolkit.init_option'), \
                    patch('chart_worker.playback_options', return_value=PlaybackOptions(
                        'unused', 'unused', {}, 12, 'toolkit_discovery', -9, -1)), \
                    patch('chart_sync.locate_note_y', return_value=400.0), \
                    patch('chart_sync.FirstNoteLock.observe', return_value={'crossing': 0.05}):
                exit_code = play(config_path)
            feeder.join(timeout=5)
            report = json.loads((dest / 'playback.json').read_text(encoding='utf8'))
            self.assertEqual(exit_code, 0, report.get('error'))
            self.assertEqual(report['status'], 'input_complete')
            self.assertTrue(report['avoid_full_combo'])

    def test_online_flow_prewarms_hands_off_and_stops_on_room_interruption(self):
        with tempfile.TemporaryDirectory() as folder:
            controller = SimpleNamespace(info={'type': 'adb', 'adb_path': 'adb', 'adb_serial': '127.0.0.1:16384'})
            flow = OnlineLiveFlow(
                SimpleNamespace(tasker=SimpleNamespace(controller=controller, stopping=False)),
                ChartOptions.parse({'mode': 'coop', 'fire': 0}),
                folder,
            )
            flow.report['attempts'] = 1
            flow.current_attempt = {'songs': []}
            flow.room_clock = RoomClock(time.monotonic())
            flow.verify_chart_start = Mock(return_value=0)
            flow.disable_mv = Mock()
            flow.save_frame = Mock()
            flow.submit_online_ready = Mock()
            flow.monitor_online_worker = Mock()
            flow.check_stop = Mock()
            flow.pause = Mock()

            dest = Path(folder) / 'attempt1_playback'
            proc = Mock()
            proc.returncode = 0

            def poll():
                if (dest / 'job.json').exists() and not (dest / 'armed').exists():
                    job = json.loads((dest / 'job.json').read_text(encoding='utf8'))
                    (dest / 'armed').write_text(job['attempt_id'], encoding='utf8')
                if (dest / 'start').exists():
                    (dest / 'playback.json').write_text(json.dumps({'status': 'input_complete'}), encoding='utf8')
                    return 0
                return None

            proc.poll.side_effect = poll
            with patch('subprocess.Popen', return_value=proc) as popen:
                flow.prewarm_online_worker()
                popen.assert_called_once()
                cfg = json.loads((dest / 'config.json').read_text(encoding='utf8'))
                self.assertTrue(cfg['standby'])
                row = {}
                orig_replace = __import__('os').replace

                def on_replace(src, dst):
                    orig_replace(src, dst)
                    if Path(dst).name == 'job.json':
                        job = json.loads(Path(dst).read_text(encoding='utf8'))
                        (dest / 'armed').write_text(job['attempt_id'], encoding='utf8')

                with patch('chart_live.os.replace', side_effect=on_replace):
                    flow.play_chart(1, ChartSelection('564', 'expert'), {'duration': 1, 'path': 'x', 'sha256': 'y'}, 0, row)

                # Still only 1 Popen call: play_chart reused the prewarmed standby worker.
                popen.assert_called_once()
                self.assertTrue(row['startup_timings_ms']['prewarmed'])
                job = json.loads((dest / 'job.json').read_text(encoding='utf8'))
                self.assertEqual((dest / 'start').read_text(encoding='utf8').strip(), job['attempt_id'])

            # Test cleanup when stopped before handoff.
            flow.report['attempts'] = 2
            dest2 = Path(folder) / 'attempt2_playback'
            proc2 = Mock()
            proc2.poll.return_value = None
            with patch('subprocess.Popen', return_value=proc2):
                flow.prewarm_online_worker()
                flow.stop_prewarmed_worker()
            self.assertEqual((dest2 / 'stop').read_text(encoding='utf8'), 'stop')
            proc2.wait.assert_called_once_with(timeout=5)
            self.assertIsNone(flow._prewarmed_worker)

            # Test fallback spawn if prewarmed worker exited early before play_chart.
            flow.report['attempts'] = 3
            dest3 = Path(folder) / 'attempt3_playback'
            dead_proc = Mock()
            dead_proc.poll.return_value = 1
            fresh_proc = Mock()
            fresh_proc.returncode = 0
            def fresh_poll():
                if (dest3 / 'start').exists():
                    (dest3 / 'playback.json').write_text(json.dumps({'status': 'input_complete'}), encoding='utf8')
                    return 0
                return None
            fresh_proc.poll.side_effect = fresh_poll
            def spawn_seq(cmd, **kwargs):
                if spawn_seq.calls == 0:
                    spawn_seq.calls += 1
                    return dead_proc
                (dest3 / 'armed').write_text('ready', encoding='utf8')
                return fresh_proc
            spawn_seq.calls = 0
            with patch('subprocess.Popen', side_effect=spawn_seq):
                flow.prewarm_online_worker()
                row3 = {}
                flow.play_chart(1, ChartSelection('564', 'expert'), {'duration': 1, 'path': 'x', 'sha256': 'y'}, 0, row3)
            self.assertFalse(row3['startup_timings_ms']['prewarmed'])
            self.assertEqual((dest3 / 'start').read_text(encoding='utf8'), 'start')


if __name__ == '__main__':
    unittest.main()
