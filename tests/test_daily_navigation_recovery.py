"""Regression tests for home/entry navigation retries and mission toast clearing."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'agent'))

from costume_unlock import FlowError
from daily_tasks import DailyFlow, left_mission_toast


def _plain_frame(value=240):
    return np.full((720, 1280, 3), value, dtype=np.uint8)


def _modal_frame():
    frame = np.full((720, 1280, 3), 80, dtype=np.uint8)
    frame[80:640, 140:1140] = 250
    frame[136:142, 160:1120] = (120, 70, 240)
    return frame


def _left_toast_frame():
    frame = _plain_frame(245)
    # Match real pink left-edge banner header: y=110..148, x=0..315 (BGR).
    frame[112:148, 0:315] = (110, 50, 245)
    return frame


class HomeNavigationRecoveryTests(unittest.TestCase):
    def _flow(self):
        ctx = SimpleNamespace(tasker=SimpleNamespace(controller=None, stopping=False))
        flow = DailyFlow(ctx)
        flow.image = _plain_frame()
        flow.dismiss_notifications = Mock(return_value=False)
        return flow

    def test_home_returns_when_home_animation_settles_after_swallowed_menu_click(self):
        # Reproduces 2027-01-01 ChartLive failures: first home frame dips below CU_HomeBand
        # threshold during fade-in, DY_MenuButton click is swallowed, next frame settles on Home.
        flow = self._flow()
        step = {'n': 0}
        menu_btn = SimpleNamespace(box=[1205, 37, 46, 34])
        home_band = SimpleNamespace(box=[779, 608, 140, 95])

        def snap():
            step['n'] += 1
            flow.image = _plain_frame()

        def reco(name):
            if step['n'] == 1:
                return menu_btn if name == 'DY_MenuButton' else None
            return home_band if name == 'CU_HomeBand' else None

        flow.snap = Mock(side_effect=snap)
        flow.reco = Mock(side_effect=reco)
        flow.tap_hit = Mock()
        with patch('daily_tasks.time.sleep'):
            flow.home()
        flow.tap_hit.assert_called_once_with(menu_btn)
        self.assertNotIn('home_retries', flow.report)

    def test_home_retries_missed_menu_home_click_with_fresh_coordinates(self):
        # Reproduces 2026-12-29 ClaimHomeGifts failure: menu stays open after first DY_MenuHome tap.
        flow = self._flow()
        clock = {'t': 0.0}
        stage = {'state': 'menu', 'clicks': []}
        first_box = SimpleNamespace(box=[169, 187, 157, 47])
        fresh_box = SimpleNamespace(box=[171, 188, 157, 47])

        def snap():
            flow.image = _modal_frame() if stage['state'] == 'menu' else _plain_frame()

        def reco(name):
            if stage['state'] == 'menu':
                if name == 'DY_MenuHeader':
                    return SimpleNamespace(box=[156, 111, 80, 38])
                if name == 'DY_MenuHome':
                    return first_box if not stage['clicks'] else fresh_box
                return None
            return SimpleNamespace(box=[779, 608, 140, 95]) if name == 'CU_HomeBand' else None

        def tap_hit(hit):
            stage['clicks'].append(tuple(hit.box))
            if len(stage['clicks']) == 2:
                stage['state'] = 'home'

        def sleep(dt):
            clock['t'] += dt

        flow.snap = Mock(side_effect=snap)
        flow.reco = Mock(side_effect=reco)
        flow.tap_hit = Mock(side_effect=tap_hit)
        with patch('daily_tasks.time.monotonic', side_effect=lambda: clock['t']), \
                patch('daily_tasks.time.sleep', side_effect=sleep):
            flow.home()
        self.assertEqual(stage['clicks'], [(169, 187, 157, 47), (171, 188, 157, 47)])
        self.assertEqual(len(flow.report['home_retries']), 1)
        self.assertEqual(flow.report['home_retries'][0]['stage'], 'menu_home')

    def test_home_delayed_transition_after_menu_closes_never_reclicks(self):
        flow = self._flow()
        clock = {'t': 0.0}
        stage = {'state': 'menu'}
        menu_home = SimpleNamespace(box=[169, 187, 157, 47])

        def snap():
            if stage['state'] == 'loading' and clock['t'] >= 8.0:
                stage['state'] = 'home'
            flow.image = _modal_frame() if stage['state'] == 'menu' else _plain_frame()

        def reco(name):
            if stage['state'] == 'menu':
                if name == 'DY_MenuHeader':
                    return SimpleNamespace(box=[156, 111, 80, 38])
                if name == 'DY_MenuHome':
                    return menu_home
            elif stage['state'] == 'home' and name == 'CU_HomeBand':
                return SimpleNamespace(box=[779, 608, 140, 95])
            return None

        def tap_hit(hit):
            stage['state'] = 'loading'

        def sleep(dt):
            clock['t'] += dt

        flow.snap = Mock(side_effect=snap)
        flow.reco = Mock(side_effect=reco)
        flow.tap_hit = Mock(side_effect=tap_hit)
        with patch('daily_tasks.time.monotonic', side_effect=lambda: clock['t']), \
                patch('daily_tasks.time.sleep', side_effect=sleep):
            flow.home()
        flow.tap_hit.assert_called_once_with(menu_home)
        self.assertNotIn('home_retries', flow.report)

    def test_home_menu_home_retries_are_bounded_and_respect_stop(self):
        flow = self._flow()
        clock = {'t': 0.0}
        menu_home = SimpleNamespace(box=[169, 187, 157, 47])
        flow.snap = Mock(side_effect=lambda: setattr(flow, 'image', _modal_frame()))
        flow.reco = Mock(side_effect=lambda name: (
            SimpleNamespace(box=[156, 111, 80, 38]) if name == 'DY_MenuHeader'
            else menu_home if name == 'DY_MenuHome' else None))
        flow.tap_hit = Mock()
        with patch('daily_tasks.time.monotonic', side_effect=lambda: clock['t']), \
                patch('daily_tasks.time.sleep', side_effect=lambda dt: clock.update(t=clock['t'] + dt)):
            with self.assertRaisesRegex(FlowError, '页面识别超时：CU_HomeBand'):
                flow.home()
        self.assertEqual(flow.tap_hit.call_count, 3)

        # Stopping request aborts immediately without another click.
        flow2 = self._flow()
        flow2.ctx.tasker.stopping = True
        flow2.tap_hit = Mock()
        with self.assertRaisesRegex(FlowError, '任务已被用户停止'):
            flow2.home()
        flow2.tap_hit.assert_not_called()

    def test_home_menu_button_retries_are_bounded(self):
        flow = self._flow()
        clock = {'t': 0.0}
        menu_btn = SimpleNamespace(box=[1205, 37, 46, 34])
        flow.snap = Mock(side_effect=lambda: setattr(flow, 'image', _plain_frame()))
        flow.reco = Mock(side_effect=lambda name: menu_btn if name == 'DY_MenuButton' else None)
        flow.tap_hit = Mock()
        with patch('daily_tasks.time.monotonic', side_effect=lambda: clock['t']), \
                patch('daily_tasks.time.sleep', side_effect=lambda dt: clock.update(t=clock['t'] + dt)):
            with self.assertRaisesRegex(FlowError, '页面识别超时：DY_MenuHeader'):
                flow.home()
        self.assertEqual(flow.tap_hit.call_count, 3)


class OpenPageRecoveryTests(unittest.TestCase):
    def _flow(self):
        ctx = SimpleNamespace(tasker=SimpleNamespace(controller=None, stopping=False))
        flow = DailyFlow(ctx)
        flow.image = _plain_frame()
        flow.dismiss_notifications = Mock(return_value=False)
        return flow

    def test_open_page_retries_missed_gift_entry_with_fresh_coordinates(self):
        # Reproduces 2026-12-27 ClaimHomeGifts failure: DY_GiftEntry tap swallowed on home.
        flow = self._flow()
        clock = {'t': 0.0}
        stage = {'entered': False, 'clicks': []}
        first_box = SimpleNamespace(box=[1207, 233, 52, 50])
        second_box = SimpleNamespace(box=[1208, 234, 52, 50])

        def reco(name):
            if stage['entered']:
                return SimpleNamespace(box=[124, 23, 48, 24]) if name == 'DY_GiftHeader' else None
            if name == 'DY_GiftEntry':
                return first_box if not stage['clicks'] else second_box
            return None

        def tap_hit(hit):
            stage['clicks'].append(tuple(hit.box))
            if len(stage['clicks']) == 2:
                stage['entered'] = True

        flow.snap = Mock()
        flow.reco = Mock(side_effect=reco)
        flow.tap_hit = Mock(side_effect=tap_hit)
        with patch('daily_tasks.time.monotonic', side_effect=lambda: clock['t']), \
                patch('daily_tasks.time.sleep', side_effect=lambda dt: clock.update(t=clock['t'] + dt)):
            flow.open_page('DY_GiftEntry', 'DY_GiftHeader', label='主页礼物')
        self.assertEqual(stage['clicks'], [(1207, 233, 52, 50), (1208, 234, 52, 50)])
        self.assertEqual(len(flow.report['navigation_retries']), 1)

    def test_open_page_delayed_arrival_never_reclicks(self):
        flow = self._flow()
        clock = {'t': 0.0}
        stage = {'clicked': False}
        entry = SimpleNamespace(box=[1207, 233, 52, 50])

        def reco(name):
            if stage['clicked'] and clock['t'] >= 2.5:
                return SimpleNamespace(box=[124, 23, 48, 24]) if name == 'DY_GiftHeader' else None
            if not stage['clicked'] and name == 'DY_GiftEntry':
                return entry
            return None

        flow.snap = Mock()
        flow.reco = Mock(side_effect=reco)
        flow.tap_hit = Mock(side_effect=lambda _: stage.update(clicked=True))
        with patch('daily_tasks.time.monotonic', side_effect=lambda: clock['t']), \
                patch('daily_tasks.time.sleep', side_effect=lambda dt: clock.update(t=clock['t'] + dt)):
            flow.open_page('DY_GiftEntry', 'DY_GiftHeader', label='主页礼物')
        flow.tap_hit.assert_called_once_with(entry)
        self.assertNotIn('navigation_retries', flow.report)

    def test_open_page_stops_on_exhaustion_unknown_overlay_and_stop(self):
        flow = self._flow()
        clock = {'t': 0.0}
        entry = SimpleNamespace(box=[1207, 233, 52, 50])
        flow.snap = Mock()
        flow.reco = Mock(side_effect=lambda name: entry if name == 'DY_GiftEntry' else None)
        flow.tap_hit = Mock()
        with patch('daily_tasks.time.monotonic', side_effect=lambda: clock['t']), \
                patch('daily_tasks.time.sleep', side_effect=lambda dt: clock.update(t=clock['t'] + dt)):
            with self.assertRaisesRegex(FlowError, '页面识别超时：DY_GiftHeader'):
                flow.open_page('DY_GiftEntry', 'DY_GiftHeader', label='主页礼物')
        self.assertEqual(flow.tap_hit.call_count, 3)

        # Unknown modal overlay blocks background clicks immediately.
        flow2 = self._flow()
        flow2.image = _modal_frame()
        flow2.snap = Mock()
        flow2.reco = Mock(side_effect=lambda name: entry if name == 'DY_GiftEntry' else None)
        flow2.tap_hit = Mock()
        with self.assertRaisesRegex(FlowError, '未识别的弹窗'):
            flow2.open_page('DY_GiftEntry', 'DY_GiftHeader', label='主页礼物')
        flow2.tap_hit.assert_not_called()


class MissionToastClearTests(unittest.TestCase):
    def _flow(self):
        ctx = SimpleNamespace(tasker=SimpleNamespace(controller=None, stopping=False))
        flow = DailyFlow(ctx)
        flow.dismiss_notifications = Mock(return_value=False)
        flow.wait = Mock()
        flow.tap = Mock()
        return flow

    def test_left_mission_toast_distinguishes_banner_from_plain_mission_screen(self):
        self.assertTrue(left_mission_toast(_left_toast_frame()))
        self.assertFalse(left_mission_toast(_plain_frame()))
        self.assertFalse(left_mission_toast(None))

    def test_confirm_mission_tab_waits_for_left_toast_without_reclicking(self):
        # Reproduces 2027-01-01 ClaimHomeMissions failure: left album-mission toast
        # covers the selected tab label right after switching to "邀请邦友".
        flow = self._flow()
        toast_frame = _left_toast_frame()
        clean_frame = _plain_frame()
        frames = iter([toast_frame, toast_frame, clean_frame, clean_frame])
        flow.image = toast_frame
        flow.snap = Mock(side_effect=lambda: setattr(flow, 'image', next(frames, clean_frame)))
        flow.ocr = Mock(side_effect=lambda roi: (
            [SimpleNamespace(text='累计获得或解锁56件的默认3D演出服装吧', box=[80, 178, 160, 40])]
            if left_mission_toast(flow.image)
            else [SimpleNamespace(text='邀请邦友', box=[100, 200, 100, 25])]
        ))
        tabs = [('每月演出任务', (150, 219)), ('邀请邦友', (150, 310))]
        with patch('daily_tasks.time.sleep'):
            selected = flow.select_mission_tab('邀请邦友', tabs)
        self.assertEqual(selected, '邀请邦友')
        flow.tap.assert_called_once_with(150, 310)
        self.assertGreaterEqual(flow.report.get('mission_toast_waits', 0), 1)

    def test_left_toast_timeout_raises_clear_error(self):
        flow = self._flow()
        clock = {'t': 0.0}
        flow.image = _left_toast_frame()
        flow.snap = Mock()
        with patch('daily_tasks.time.monotonic', side_effect=lambda: clock['t']), \
                patch('daily_tasks.time.sleep', side_effect=lambda dt: clock.update(t=clock['t'] + dt)):
            with self.assertRaisesRegex(FlowError, '左侧任务达成提示横幅等待超时'):
                flow.wait_mission_tabs_clear(timeout=2.0)

    def test_recorded_mission_toast_screenshot_and_public_fixtures(self):
        from PIL import Image
        for name in ('linked_invitation.png', 'return_invitation.png'):
            path = ROOT / 'tests/fixtures/daily' / name
            img = np.asarray(Image.open(path).convert('RGB'))[:, :, ::-1]
            self.assertFalse(left_mission_toast(img), name)
        private_toast = Path.home() / '.maabang/debug/on_error/2027.01.01-11.52.51.14_ClaimHomeMissions.png'
        if not private_toast.is_file():
            self.skipTest('Private mission toast screenshot not present')
        toast_img = np.asarray(Image.open(private_toast).convert('RGB'))[:, :, ::-1]
        self.assertTrue(left_mission_toast(toast_img))

    def test_recorded_omikuji_wakeup_screenshot_with_production_ocr(self):
        private_omikuji = Path.home() / '.maabang/debug/on_error/2027.01.02-10.02.39.442_StartWakeup.png'
        if not private_omikuji.is_file():
            self.skipTest('Private omikuji screenshot not present')
        if not (ROOT / 'assets/resource/model/ocr/rec.onnx').is_file():
            self.skipTest('Local OCR models required')
        import json
        from PIL import Image
        from maa.controller import CustomController
        from maa.custom_action import CustomAction
        from maa.resource import Resource
        from maa.tasker import Tasker
        from notifications import dialog_box
        from wakeup import RULES, startup_decision

        frame = np.asarray(Image.open(private_omikuji).convert('RGB'))[:, :, ::-1].copy()
        rules = json.loads(RULES.read_text(encoding='utf-8'))

        class Controller(CustomController):
            def connect(self): return True
            def request_uuid(self): return 'omikuji-wakeup-replay'
            def screencap(self): return frame

        resource = Resource()
        self.assertTrue(resource.post_bundle(ROOT / 'assets/resource').wait().succeeded)
        controller = Controller()
        self.assertTrue(controller.post_connection().wait().succeeded)
        tasker = Tasker()
        tasker.bind(resource, controller)
        actual = []

        class Check(CustomAction):
            def run(self, ctx, argv):
                box = dialog_box(frame)
                res = ctx.run_recognition('CU_OCR', frame, {'CU_OCR': {'roi': box or [0, 0, 1280, 720], 'expected': '.+'}})
                hits = list(res.filtered_results) if res else []
                actual.append((box, startup_decision(hits, rules, modal=box is not None)))
                return True

        resource.register_custom_action('OmikujiWakeupCheck', Check())
        self.assertTrue(tasker.post_task('OmikujiWakeupCheck', {
            'OmikujiWakeupCheck': {'action': 'Custom', 'custom_action': 'OmikujiWakeupCheck'}
        }).wait().succeeded)
        box, decision = actual[0]
        self.assertIsNone(box)
        self.assertEqual(decision[:2], ('click', '活动抽签'))
        self.assertEqual(decision[2].text, '开始抽签')


if __name__ == '__main__':
    unittest.main()
