"""Unit tests for SettlementNavigator: safe-pixel + BACK cadence, fallbacks and safety guards."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'agent'))

from costume_unlock import FlowError
from settlement import ANDROID_KEYCODE_BACK, SAFE_ADVANCE_POINT, SettlementNavigator, SettlementPolicy


def _solid_frame(value):
    return np.full((720, 1280, 3), value, dtype=np.uint8)


def _fake_flow(frames, *, back_ok=True, click_ok=True):
    state = {'index': -1, 'actions': [], 'clock': 0.0}
    flow = SimpleNamespace()
    flow.report = {}
    flow.image = None

    def make_ctrl():
        def post_click(x, y):
            state['actions'].append(('click', x, y))
            return SimpleNamespace(wait=lambda: SimpleNamespace(succeeded=click_ok))

        def post_click_key(key):
            state['actions'].append(('key', key))
            return SimpleNamespace(wait=lambda: SimpleNamespace(succeeded=back_ok))

        return SimpleNamespace(post_click=post_click, post_click_key=post_click_key)

    flow.controller = make_ctrl()
    flow.check_stop = Mock()
    flow.invalidate_frame_recognition = Mock()
    flow.require_clear_notification_overlay = Mock()
    flow.dismiss_notifications = Mock(return_value=False)
    flow.reco = Mock(return_value=False)
    flow.hit_text = Mock(return_value=None)
    flow.tap = Mock(side_effect=lambda x, y: state['actions'].append(('tap', x, y)))
    flow.tap_hit = Mock(side_effect=lambda hit: state['actions'].append(('tap_hit', hit)))
    flow.click = Mock(side_effect=lambda node: state['actions'].append(('click_node', node)))
    flow.ocr = Mock(return_value=[])

    def snap():
        state['index'] = min(state['index'] + 1, len(frames) - 1)
        flow.image = frames[state['index']]

    def pause(seconds):
        state['clock'] += seconds

    flow.snap = Mock(side_effect=snap)
    flow.pause = Mock(side_effect=pause)
    return flow, state


class SettlementNavigatorTests(unittest.TestCase):
    def test_alternates_safe_pixel_and_back_and_stops_immediately_at_destination(self):
        frames = [_solid_frame(20), _solid_frame(40), _solid_frame(60)]
        flow, state = _fake_flow(frames)
        policy = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: state['index'] >= 2,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
        )
        nav = SettlementNavigator(flow, policy)
        nav.run()
        self.assertEqual(state['actions'], [
            ('click', *SAFE_ADVANCE_POINT),
            ('key', ANDROID_KEYCODE_BACK),
        ])
        self.assertEqual(flow.report['settlement']['accelerate_clicks'], 1)
        self.assertEqual(flow.report['settlement']['back_presses'], 1)
        self.assertEqual(flow.invalidate_frame_recognition.call_count, 2)

    def test_delayed_transition_after_safe_click_stops_without_sending_back(self):
        frames = [_solid_frame(20), _solid_frame(60)]
        flow, state = _fake_flow(frames)
        policy = SettlementPolicy(
            label='自动演出',
            destinations=lambda: state['index'] >= 1,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
        )
        SettlementNavigator(flow, policy).run()
        self.assertEqual(state['actions'], [('click', *SAFE_ADVANCE_POINT)])
        self.assertEqual(flow.report['settlement']['back_presses'], 0)

    def test_pre_confirmation_only_accelerates_never_sends_back(self):
        frames = [_solid_frame(10), _solid_frame(20), _solid_frame(30), _solid_frame(40)]
        flow, state = _fake_flow(frames)
        confirmed = [False]

        def on_frame():
            if state['index'] >= 2:
                confirmed[0] = True

        policy = SettlementPolicy(
            label='联网演出',
            destinations=lambda: state['index'] >= 3,
            on_frame=on_frame,
            can_finish=lambda: confirmed[0],
            allow_back_now=lambda: confirmed[0],
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
        )
        SettlementNavigator(flow, policy).run()
        # Frames 0 & 1 are unconfirmed -> only safe pixel; frame 2 confirmed -> safe pixel then exits on 3.
        self.assertTrue(all(action[0] == 'click' for action in state['actions']))
        self.assertEqual(flow.report['settlement']['back_presses'], 0)

    def test_back_controller_failure_falls_back_to_footer_button(self):
        frames = [_solid_frame(10), _solid_frame(20), _solid_frame(30)]
        flow, state = _fake_flow(frames, back_ok=False)
        button = SimpleNamespace(box=[1000, 620, 120, 45])
        flow.hit_text.return_value = button
        policy = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: state['index'] >= 2,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
        )
        SettlementNavigator(flow, policy).run()
        self.assertEqual(state['actions'], [
            ('click', *SAFE_ADVANCE_POINT),
            ('key', ANDROID_KEYCODE_BACK),
            ('tap_hit', button),
        ])
        self.assertEqual(flow.report['settlement']['fallback_clicks'], 1)
        self.assertEqual(flow.report['settlement']['back_fallbacks'], 1)

    def test_stagnant_back_falls_back_to_footer_button_and_recovers(self):
        # Frame stays identical across 2 BACK attempts, then changes after fallback click.
        still = _solid_frame(50)
        done = _solid_frame(200)
        flow, state = _fake_flow([still])
        scene = {'done': False}
        button = SimpleNamespace(box=[1000, 620, 120, 45])
        flow.hit_text.return_value = button
        flow.snap.side_effect = lambda: setattr(flow, 'image', done if scene['done'] else still)
        flow.tap_hit.side_effect = lambda hit: (state['actions'].append(('tap_hit', hit)), scene.update(done=True))

        policy = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: scene['done'],
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
            back_stagnant_limit=2,
        )
        SettlementNavigator(flow, policy).run()
        self.assertEqual(flow.report['settlement']['back_presses'], 2)
        self.assertEqual(flow.report['settlement']['back_fallbacks'], 1)
        self.assertEqual(flow.report['settlement']['fallback_clicks'], 1)

    def test_stuck_fallback_button_stops_after_bounded_retries(self):
        still = _solid_frame(50)
        flow, state = _fake_flow([still], click_ok=False)
        button = SimpleNamespace(box=[1000, 620, 120, 45])
        flow.hit_text.return_value = button
        policy = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: False,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
            max_same_control_clicks=3,
        )
        with self.assertRaisesRegex(FlowError, '3 次后画面未变化'):
            SettlementNavigator(flow, policy).run()
        # Initial click + 1st retry + stops before 3rd redundant click on same unchanged frame -> 2 clicks.
        # Wait: 1st click sets _same_footer_clicks=1, 2nd sets 2 (retry 1/2), 3rd reaches 3 and raises.
        self.assertEqual(flow.report['settlement']['fallback_clicks'], 2)

    def test_hard_blocks_never_send_back_or_safe_click(self):
        # 1) Live failed
        flow, state = _fake_flow([_solid_frame(30)])
        flow.hit_text.side_effect = lambda roi, pat: object() if '演出失败' in pat else None
        policy = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: False,
            check_live_failed=True,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
        )
        with self.assertRaisesRegex(FlowError, '演出失败'):
            SettlementNavigator(flow, policy).run()
        self.assertEqual(state['actions'], [])

        # 2) Unknown/transaction dialog
        flow2, state2 = _fake_flow([_solid_frame(30)])
        flow2.require_clear_notification_overlay.side_effect = FlowError('存在未识别的弹窗')
        policy2 = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: False,
            dialog_box_fn=lambda img: [200, 100, 880, 500],
            clock=lambda: state2['clock'],
        )
        with self.assertRaisesRegex(FlowError, '未识别的弹窗'):
            SettlementNavigator(flow2, policy2).run()
        self.assertEqual(state2['actions'], [])

    def test_accidental_exit_game_dialog_after_back_is_cancelled_and_stops(self):
        frames = [_solid_frame(10), _solid_frame(20), _solid_frame(30), _solid_frame(40)]
        flow, state = _fake_flow(frames)
        cancel_hit = SimpleNamespace(text='取消', box=[420, 480, 120, 45])
        confirm_hit = SimpleNamespace(text='确定', box=[740, 480, 120, 45])
        title_hit = SimpleNamespace(text='确认退出游戏吗', box=[450, 180, 380, 40])
        flow.ocr.return_value = [title_hit, cancel_hit, confirm_hit]

        def detect_box(img):
            # Frame 2 (after BACK on frame 1) shows the accidental quit dialog; frame 3 cleared it.
            return [200, 120, 880, 450] if state['index'] == 2 else None

        policy = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: False,
            dialog_box_fn=detect_box,
            clock=lambda: state['clock'],
        )
        with self.assertRaisesRegex(FlowError, '退出游戏确认'):
            SettlementNavigator(flow, policy).run()
        self.assertIn(('tap_hit', cancel_hit), state['actions'])
        self.assertNotIn(('tap_hit', confirm_hit), state['actions'])

    def test_story_controls_use_explicit_clicks_and_bound_retries(self):
        frames = [_solid_frame(10), _solid_frame(20), _solid_frame(30)]
        flow, state = _fake_flow(frames)
        flow.reco.side_effect = lambda node: (
            (state['index'] == 0 and node == 'LV_TalkMenu') or
            (state['index'] == 1 and node == 'LV_TalkSkipConfirm')
        )
        policy = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: state['index'] >= 2,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
        )
        SettlementNavigator(flow, policy).run()
        self.assertEqual(state['actions'], [('click_node', 'LV_TalkMenu'), ('tap', 770, 448)])
        self.assertEqual(flow.report['settlement']['back_presses'], 0)

        # Stuck talk control stops after bounded retries.
        flow2, state2 = _fake_flow([_solid_frame(10)])
        flow2.reco.side_effect = lambda node: node == 'LV_TalkSkip'
        policy2 = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: False,
            dialog_box_fn=lambda img: None,
            clock=lambda: state2['clock'],
            max_same_control_clicks=3,
        )
        with self.assertRaisesRegex(FlowError, '对话控件'):
            SettlementNavigator(flow2, policy2).run()
        self.assertEqual(flow2.report['settlement']['talk_actions'], 2)

    def test_honors_user_stop_and_timeout(self):
        flow, state = _fake_flow([_solid_frame(10)])
        flow.check_stop.side_effect = FlowError('任务已被用户停止')
        policy = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: False,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
        )
        with self.assertRaisesRegex(FlowError, '已.*停止'):
            SettlementNavigator(flow, policy).run()
        flow.snap.assert_not_called()

        flow2, state2 = _fake_flow([_solid_frame(10)], click_ok=False)
        policy2 = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: False,
            dialog_box_fn=lambda img: None,
            clock=lambda: state2['clock'],
            timeout_s=1.0,
            timeout_message='结算超时测试',
        )
        with self.assertRaisesRegex(FlowError, '结算超时测试'):
            SettlementNavigator(flow2, policy2).run()

    def test_non_adb_controller_skips_android_back_and_uses_footer_fallback(self):
        frames = [_solid_frame(10), _solid_frame(40)]
        flow, state = _fake_flow(frames)
        flow.controller.info = {'type': 'custom'}
        button = SimpleNamespace(box=[1000, 620, 120, 45])
        flow.hit_text.return_value = button
        policy = SettlementPolicy(
            label='谱面演出',
            destinations=lambda: state['index'] >= 1,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
        )
        SettlementNavigator(flow, policy).run()
        self.assertEqual(state['actions'], [('tap_hit', button)])
        self.assertEqual(flow.report['settlement']['back_presses'], 0)
        self.assertEqual(flow.report['settlement']['accelerate_clicks'], 0)

    def test_talk_skip_disables_back_on_non_black_fade_into_home(self):
        # Reproduces the coop log failure: safe click primes BACK, then post-live talk
        # (LV_TalkMenu -> LV_TalkSkip -> LV_TalkSkipConfirm) transitions via a non-black
        # fade frame (Home map visible, CU_HomeBand not yet slid in) into Home.
        for use_custom_handler in (False, True):
            with self.subTest(custom_talk=use_custom_handler):
                frames = [
                    _solid_frame(30),  # 0: settlement screen -> safe click primes BACK
                    _solid_frame(40),  # 1: LV_TalkMenu
                    _solid_frame(50),  # 2: LV_TalkSkip
                    _solid_frame(60),  # 3: LV_TalkSkipConfirm
                    _solid_frame(95),  # 4: non-black fade into Home (CU_HomeBand still absent)
                    _solid_frame(120), # 5: Home ready (CU_HomeBand visible)
                ]
                flow, state = _fake_flow(frames)
                talk_nodes = {1: 'LV_TalkMenu', 2: 'LV_TalkSkip', 3: 'LV_TalkSkipConfirm'}
                flow.reco.side_effect = lambda node: (
                    talk_nodes.get(state['index']) == node
                    or (state['index'] >= 5 and node == 'CU_HomeBand')
                )

                def custom_talk():
                    node = talk_nodes.get(state['index'])
                    if not node:
                        return False
                    if node == 'LV_TalkSkipConfirm':
                        flow.tap(770, 448)
                    else:
                        flow.click(node)
                    return True

                policy = SettlementPolicy(
                    label='协力演出',
                    destinations=lambda: bool(flow.reco('CU_HomeBand')),
                    handle_talk=custom_talk if use_custom_handler else None,
                    dialog_box_fn=lambda img: None,
                    clock=lambda: state['clock'],
                )
                SettlementNavigator(flow, policy).run()
                self.assertEqual(flow.report['settlement']['back_presses'], 0)
                self.assertNotIn(('key', ANDROID_KEYCODE_BACK), state['actions'])
                self.assertEqual(state['actions'][-1], ('click', *SAFE_ADVANCE_POINT))

    def test_post_talk_stagnant_screen_falls_back_to_footer_without_back(self):
        # If a static button screen unexpectedly follows talk, bounded safe clicks
        # fall back to explicit footer OCR without sending Android BACK.
        still = _solid_frame(80)
        done = _solid_frame(150)
        flow, state = _fake_flow([still])
        scene = {'stage': 'talk'}
        button = SimpleNamespace(box=[1000, 620, 120, 45])
        flow.hit_text.return_value = button

        def snap():
            flow.image = done if scene['stage'] == 'done' else still

        def handle_talk():
            if scene['stage'] == 'talk':
                flow.tap(770, 448)
                scene['stage'] = 'static'
                return True
            return False

        flow.snap.side_effect = snap
        flow.tap_hit.side_effect = lambda hit: (
            state['actions'].append(('tap_hit', hit)),
            scene.update(stage='done'),
        )
        policy = SettlementPolicy(
            label='协力演出',
            destinations=lambda: scene['stage'] == 'done',
            handle_talk=handle_talk,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
            back_stagnant_limit=2,
        )
        SettlementNavigator(flow, policy).run()
        self.assertEqual(flow.report['settlement']['back_presses'], 0)
        self.assertEqual(flow.report['settlement']['fallback_clicks'], 1)
        self.assertEqual(state['actions'], [
            ('tap', 770, 448),
            ('click', *SAFE_ADVANCE_POINT),
            ('click', *SAFE_ADVANCE_POINT),
            ('tap_hit', button),
        ])

        # Stuck footer button after talk still stops after max_same_control_clicks.
        flow2, state2 = _fake_flow([still])
        stage2 = {'talk_done': False}
        flow2.hit_text.return_value = button
        flow2.snap.side_effect = lambda: setattr(flow2, 'image', still)

        def handle_talk2():
            if not stage2['talk_done']:
                flow2.tap(770, 448)
                stage2['talk_done'] = True
                return True
            return False

        policy2 = SettlementPolicy(
            label='协力演出',
            destinations=lambda: False,
            handle_talk=handle_talk2,
            dialog_box_fn=lambda img: None,
            clock=lambda: state2['clock'],
            back_stagnant_limit=2,
            max_same_control_clicks=3,
        )
        with self.assertRaisesRegex(FlowError, '3 次后画面未变化'):
            SettlementNavigator(flow2, policy2).run()
        self.assertEqual(flow2.report['settlement']['back_presses'], 0)
        self.assertEqual(flow2.report['settlement']['fallback_clicks'], 2)

    def test_modal_action_resets_cadence_before_back(self):
        frames = [_solid_frame(20), _solid_frame(40), _solid_frame(80), _solid_frame(120)]
        flow, state = _fake_flow(frames)
        policy = SettlementPolicy(
            label='协力演出',
            destinations=lambda: state['index'] >= 3,
            handle_modals=lambda: state['index'] == 1,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
        )
        SettlementNavigator(flow, policy).run()
        self.assertEqual(flow.report['settlement']['back_presses'], 0)
        self.assertEqual(state['actions'], [
            ('click', *SAFE_ADVANCE_POINT),
            ('click', *SAFE_ADVANCE_POINT),
        ])

    def test_stale_frame_recheck_aborts_back_when_screen_transitions_to_home(self):
        # Frame 0: safe click primes BACK.
        # Frame 1: long recognition (>= back_recheck_age_s) before BACK; recheck snaps
        # Frame 2 (transitioned to Home) and aborts BACK instead of opening exit dialog.
        frames = [_solid_frame(20), _solid_frame(40), _solid_frame(140), _solid_frame(140)]
        flow, state = _fake_flow(frames)
        flow.reco.side_effect = lambda node: state['index'] >= 2 and node == 'CU_HomeBand'

        def slow_on_frame():
            if state['index'] == 1:
                state['clock'] += 1.0

        policy = SettlementPolicy(
            label='协力演出',
            destinations=lambda: bool(flow.reco('CU_HomeBand')),
            on_frame=slow_on_frame,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
            back_recheck_age_s=0.35,
        )
        SettlementNavigator(flow, policy).run()
        self.assertEqual(flow.report['settlement']['back_presses'], 0)
        self.assertEqual(flow.report['settlement']['back_rechecks'], 1)
        self.assertEqual(flow.report['settlement']['back_recheck_aborts'], 1)
        self.assertEqual(state['actions'], [('click', *SAFE_ADVANCE_POINT)])

    def test_stale_frame_recheck_allows_back_when_settlement_frame_is_stable(self):
        # Frame 0: safe click; Frame 1 & recheck Frame 2: same stable settlement screen
        # (minor animation diff < threshold); BACK proceeds and Frame 3 reaches destination.
        frames = [_solid_frame(20), _solid_frame(50), _solid_frame(52), _solid_frame(160)]
        flow, state = _fake_flow(frames)

        def slow_on_frame():
            if state['index'] == 1:
                state['clock'] += 1.0

        policy = SettlementPolicy(
            label='协力演出',
            destinations=lambda: state['index'] >= 3,
            on_frame=slow_on_frame,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
            back_recheck_age_s=0.35,
        )
        SettlementNavigator(flow, policy).run()
        self.assertEqual(flow.report['settlement']['back_rechecks'], 1)
        self.assertEqual(flow.report['settlement']['back_recheck_aborts'], 0)
        self.assertEqual(flow.report['settlement']['back_presses'], 1)
        self.assertEqual(state['actions'], [
            ('click', *SAFE_ADVANCE_POINT),
            ('key', ANDROID_KEYCODE_BACK),
        ])


if __name__ == '__main__':
    unittest.main()
