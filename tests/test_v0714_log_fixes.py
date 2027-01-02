"""Regression tests for v0.7.14 / v0.7.17 production log failure fixes."""
import json
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'agent'))

from chart_sync import _corridor, locate_note_y
from chart_timing import compile_chart
from costume_unlock import FlowError
from daily_tasks import DailyFlow
from live_effects import LiveEffectsMixin, LiveEffectsState
from online_live import OnlineLiveFlow
from online_policy import disambiguating_difficulty, final_song, final_song_candidates
from settlement import ANDROID_KEYCODE_BACK, SAFE_ADVANCE_POINT, SettlementNavigator, SettlementPolicy
from skill_practice import SkillPracticeFlow
from song_navigation import title_key
from wakeup import RULES, WakeupFlow


def _dummy_context():
    return SimpleNamespace(
        tasker=SimpleNamespace(controller=None, stopping=False),
        get_node_data=lambda node: {'attach': {'enabled': True}},
    )


def _modal_frame():
    """Centered white dialog with pink title separator (matches dialog_box)."""
    img = np.full((720, 1280, 3), 60, dtype=np.uint8)
    img[120:600, 160:1120] = 250
    img[180:184, 180:1100] = (120, 60, 235)  # BGR pink separator
    return img


class DailyMissionAndHomeFixTests(unittest.TestCase):
    def test_invitation_with_generated_code_and_top_tabs_is_skipped(self):
        flow = DailyFlow(_dummy_context())
        flow.wait = Mock()
        flow.tap_hit = Mock()
        flow.mission_page = Mock(return_value=None)

        def hit_text(roi, pattern):
            if roi == [1020, 100, 252, 190]:
                return None
            if roi == [260, 125, 1000, 65] and re.search(pattern, '创建邀请码'):
                return SimpleNamespace(text='创建邀请码', box=[420, 145, 110, 26])
            return None

        flow.hit_text = Mock(side_effect=hit_text)
        flow.claim_mission_category('邀请邦友')
        self.assertEqual(flow.report['skipped_missions'],
                         [{'category': '邀请邦友', 'reason': 'invitation_not_linked'}])
        flow.tap_hit.assert_not_called()

    def test_invitation_with_copy_button_and_banner_is_skipped(self):
        flow = DailyFlow(_dummy_context())
        flow.wait = Mock()
        flow.tap_hit = Mock()
        flow.mission_page = Mock(return_value=None)

        def hit_text(roi, pattern):
            if roi == [1060, 580, 190, 85] and re.search(pattern, '复制'):
                return SimpleNamespace(text='复制', box=[1120, 605, 50, 26])
            if roi == [300, 185, 950, 470] and re.search(pattern, '邦友邀请'):
                return SimpleNamespace(text='邦友邀请', box=[650, 220, 180, 40])
            return None

        flow.hit_text = Mock(side_effect=hit_text)
        flow.claim_mission_category('邀请邦友')
        self.assertEqual(flow.report['skipped_missions'],
                         [{'category': '邀请邦友', 'reason': 'invitation_not_linked'}])
        flow.tap_hit.assert_not_called()

    def test_claim_button_must_remain_enabled_on_settled_frame_before_tap(self):
        flow = DailyFlow(_dummy_context())
        button = SimpleNamespace(box=[1100, 150, 100, 25])
        bright = np.full((720, 1280, 3), 255, dtype=np.uint8)
        grey = np.full((720, 1280, 3), 128, dtype=np.uint8)
        frames = [bright, grey]
        flow.image = bright
        flow.wait = Mock(side_effect=lambda _: setattr(flow, 'image', frames.pop(0) if frames else grey))
        flow.hit_text = Mock(return_value=button)
        flow.tap_hit = Mock()
        flow.finish_claim = Mock()
        with patch('daily_tasks.time.sleep'):
            flow.claim_mission_page('限时招募券获取任务')
        flow.tap_hit.assert_not_called()
        flow.finish_claim.assert_not_called()

    def test_home_handles_already_open_menu_overlay_instead_of_failing(self):
        flow = DailyFlow(_dummy_context())
        flow.image = _modal_frame()
        state = {'home': False}
        flow.snap = Mock(side_effect=lambda: setattr(
            flow, 'image', np.full((720, 1280, 3), 250, dtype=np.uint8) if state['home'] else _modal_frame()))
        flow.dismiss_notifications = Mock(return_value=False)
        menu_home = SimpleNamespace(box=[169, 187, 157, 47])
        def reco(name):
            if state['home']:
                return SimpleNamespace(box=[779, 608, 140, 95]) if name == 'CU_HomeBand' else None
            if name == 'DY_MenuHeader':
                return SimpleNamespace(box=[156, 111, 80, 38])
            if name == 'DY_MenuHome':
                return menu_home
            return None
        flow.reco = Mock(side_effect=reco)
        flow.tap_hit = Mock(side_effect=lambda hit: state.update(home=True))
        flow.home()
        flow.tap_hit.assert_called_once_with(menu_home)

    def test_home_still_blocks_unknown_non_menu_dialog(self):
        flow = DailyFlow(_dummy_context())
        flow.image = _modal_frame()
        flow.snap = Mock()
        flow.dismiss_notifications = Mock(return_value=False)
        flow.reco = Mock(return_value=None)
        with self.assertRaisesRegex(FlowError, '存在未识别的弹窗'):
            flow.home()


class SkillPracticeFixTests(unittest.TestCase):
    def test_empty_target_message_accepts_height_42_box(self):
        flow = SkillPracticeFlow(_dummy_context(), Path('debug/test_sp'))
        img = np.full((720, 1280, 3), 255, dtype=np.uint8)
        # Put dark text pixels exactly where real log reported [529, 382, 364, 42]
        img[386:412, 533:893] = 80
        flow.image = img
        flow.ocr = Mock(return_value=[
            SimpleNamespace(text='没有可以进行技能练习的成员。', box=[529, 382, 364, 42]),
        ])
        self.assertTrue(flow.empty_target_message())
        # Still rejects if a stray card remains elsewhere in the grid.
        img[220:300, 320:400] = 60
        self.assertFalse(flow.empty_target_message())

    def test_switch_to_skill_tab_retries_before_opening_filter(self):
        flow = SkillPracticeFlow(_dummy_context(), Path('debug/test_sp'))
        flow.image = np.full((720, 1280, 3), 255, dtype=np.uint8)
        flow.snap = Mock()
        flow.require_clear_notification_overlay = Mock()
        clicks = []
        flow.click = Mock(side_effect=lambda node: clicks.append(node))
        # First click fails to reach SP_Filter; second click reaches it.
        flow.reco = Mock(side_effect=lambda node: (
            True if node == 'SP_Filter' and len(clicks) >= 2
            else (True if node == 'MN_Members' else None)
        ))
        clock = {'t': 0.0}
        def fake_sleep(dt):
            clock['t'] += 6.0 if len(clicks) < 2 else dt
        with patch('skill_practice.time.monotonic', side_effect=lambda: clock['t']), \
             patch('skill_practice.time.sleep', side_effect=fake_sleep):
            flow.switch_to_skill_tab()
        self.assertEqual(clicks, ['SP_Tab', 'SP_Tab'])

    def test_submit_batch_retries_sp_submit_when_confirm_modal_missed_and_preview_unchanged(self):
        flow = SkillPracticeFlow(_dummy_context(), Path('debug/test_sp'))
        flow.image = _modal_frame()
        flow.require_material_page = Mock()
        flow.require_clear_notification_overlay = Mock()
        flow.save_report = Mock()
        flow.save_frame = Mock()
        flow.snap = Mock()
        flow.preview = Mock(return_value=(2, 3, 15))
        flow.text = Mock(return_value='已选择的休息室成员将会消失，确定进行技能练习吗？')
        flow.tap_hit = Mock()
        flow.await_result = Mock()
        clicks = []
        flow.click = Mock(side_effect=lambda node: clicks.append(node))
        ok_btn = SimpleNamespace(box=[700, 440, 120, 45])
        flow.reco = Mock(side_effect=lambda node: (
            ok_btn if node == 'SP_ConfirmOK'
            else (True if node == 'SP_Confirm' and len(clicks) >= 2 else None)
        ))
        clock = {'t': 0.0}
        def fake_sleep(dt):
            clock['t'] += 6.0 if len(clicks) < 2 else dt
        with patch('skill_practice.time.monotonic', side_effect=lambda: clock['t']), \
             patch('skill_practice.time.sleep', side_effect=fake_sleep):
            row = {'member': '美竹兰', 'selected_cards': 1, 'status': 'batch_ready'}
            flow.submit_batch(row)
        self.assertEqual(clicks, ['SP_Submit', 'SP_Submit'])
        flow.tap_hit.assert_called_once_with(ok_btn)
        flow.await_result.assert_called_once_with(row)

    def test_submit_batch_stops_without_retry_if_preview_changed(self):
        flow = SkillPracticeFlow(_dummy_context(), Path('debug/test_sp'))
        flow.image = np.full((720, 1280, 3), 255, dtype=np.uint8)
        flow.require_material_page = Mock()
        flow.require_clear_notification_overlay = Mock()
        flow.save_report = Mock()
        flow.snap = Mock()
        flow.preview = Mock(side_effect=[(2, 3, 15), (2, 2, 0)])
        flow.click = Mock()
        flow.reco = Mock(return_value=None)
        clock = {'t': 0.0}
        with patch('skill_practice.time.monotonic', side_effect=lambda: clock['t']), \
             patch('skill_practice.time.sleep', side_effect=lambda dt: clock.__setitem__('t', clock['t'] + 6.0)):
            with self.assertRaisesRegex(FlowError, '预览发生变化'):
                flow.submit_batch({'member': '美竹兰', 'selected_cards': 1, 'status': 'batch_ready'})
        flow.click.assert_called_once_with('SP_Submit')


class SongMatchingAndEffectsFixTests(unittest.TestCase):
    def test_cjk_variant_normalization_resolves_zettai_reido_without_new_collisions(self):
        self.assertEqual(title_key('絕対零度'), title_key('絶対零度'))
        self.assertEqual(title_key('绝对零度'), title_key('絶対零度'))
        self.assertEqual(final_song('絕対零度')['id'], '791')
        self.assertEqual(final_song('绝对零度')['id'], '791')

        # Ensure known duplicate-title songs still remain ambiguous without disambiguation.
        with self.assertRaises(ValueError):
            final_song('オレンジ')

    def test_live_effects_accepts_off_with_star_artifact(self):
        class FakeEffects(LiveEffectsMixin):
            def __init__(self, label):
                self.image = np.full((720, 1280, 3), 140, dtype=np.uint8)
                self._label = label

            def ocr(self, roi):
                return [
                    SimpleNamespace(text=self._label, box=[200, 640, 80, 30]),
                    SimpleNamespace(text='3D Cut in模式', box=[520, 640, 150, 30]),
                ]

        self.assertEqual(FakeEffects('OFF★')._live_effects_state(), LiveEffectsState('off', False))
        self.assertEqual(FakeEffects('★OFF')._live_effects_state(), LiveEffectsState('off', False))
        self.assertEqual(FakeEffects('3D演奏★')._live_effects_state(), LiveEffectsState('on', False))


class ChartTimingAndSyncFixTests(unittest.TestCase):
    def test_single_point_slide_compiles_as_tap_while_empty_and_long_reject(self):
        # Official song 792 EXPERT beat 124 has a 1-point non-hidden Slide.
        chart = [
            {'type': 'BPM', 'beat': 0, 'bpm': 120},
            {'type': 'Single', 'lane': 0, 'beat': 2},
            {'type': 'Slide', 'connections': [{'lane': 3, 'beat': 4}]},
        ]
        events = compile_chart(chart, slide_motion_delay=0.02, avoid_full_combo=True)
        # Single at beat 2 is omitted by avoid_full_combo; 1-point Slide at beat 4 is preserved.
        self.assertEqual(len(events), 2)
        self.assertEqual((events[0].action, events[0].time, events[0].lane), ('down', 2.0, 3.0))
        self.assertAlmostEqual(events[1].time - events[0].time, 0.025)
        self.assertEqual(events[1].action, 'up')

        # Invalid forms must still raise Missing gesture points.
        for bad in (
            {'type': 'Slide', 'connections': []},
            {'type': 'Slide', 'connections': [{'lane': 3, 'beat': 4, 'hidden': True}]},
            {'type': 'Long', 'connections': [{'lane': 3, 'beat': 4}]},
        ):
            with self.assertRaisesRegex(ValueError, 'Missing gesture points'):
                compile_chart([{'type': 'BPM', 'beat': 0, 'bpm': 120}, bad])

    def test_locate_note_y_green_detects_saturated_g218_head_over_earlier_tick(self):
        img = np.zeros((720, 1280, 3), dtype=np.uint8)
        left, right, corridor = _corridor(5)
        # Draw a dim green ribbon y=83..125 (G=190) and an earlier bright tick at y=82.
        for y in range(83, 126):
            cols = np.flatnonzero(corridor[y - 60])
            img[y, left + cols[:6]] = (96, 190, 65)
        tick_cols = np.flatnonzero(corridor[82 - 60])
        img[82, left + tick_cols] = (20, 240, 20)
        # Draw the actual first-note green slide head at y=131 with BGR=[3, 218, 2].
        head_cols = np.flatnonzero(corridor[131 - 60])
        img[131, left + head_cols] = (3, 218, 2)
        self.assertEqual(locate_note_y(img, 5, 'green'), 131.0)


class OnlineDisambiguationAndSettlementFixTests(unittest.TestCase):
    def test_orange_and_other_duplicate_titles_disambiguate_by_level_and_probe(self):
        self.assertEqual(final_song('オレンジ', difficulty='hard', level=19)['id'], '316')
        self.assertEqual(final_song('オレンジ', difficulty='hard', level=22)['id'], '676')
        self.assertEqual(final_song('シル・ヴ・プレジデント', difficulty='expert', level=26)['id'], '389')
        self.assertEqual(final_song('シル・ヴ・プレジデント', difficulty='expert', level=25)['id'], '462')
        self.assertEqual(disambiguating_difficulty(final_song_candidates('オレンジ'), 'expert'), 'hard')

        flow = OnlineLiveFlow.__new__(OnlineLiveFlow)
        flow.image = np.full((720, 1280, 3), 240, dtype=np.uint8)
        flow.settings = SimpleNamespace(avoid_full_combo=False)
        flow.difficulty_y = 580
        flow.check_stop = Mock()
        flow.pause = Mock()
        flow.is_final_page = Mock(return_value=True)
        state = {'diff': 'expert'}
        flow.snap = Mock()
        flow.quick_tap = Mock(side_effect=lambda x, y: state.__setitem__('diff', 'hard'))
        flow.ocr = Mock(return_value=[
            SimpleNamespace(text='HARD', box=[730, 560, 60, 30]),
            SimpleNamespace(text='EXPERT', box=[840, 560, 70, 30]),
        ])
        flow.difficulty_selected = Mock(side_effect=lambda x: (x < 800) == (state['diff'] == 'hard'))
        flow.text = Mock(side_effect=lambda roi: (
            'オレンジ' if roi == [110, 538, 454, 41]
            else ('Lv.22' if state['diff'] == 'hard' else 'Lv.25')
        ))
        song = flow.read_final_song(fresh=False)
        self.assertEqual(song['id'], '676')
        flow.quick_tap.assert_called_once()

        # Re-verification with expected_id='676' on EXPERT Lv.25 needs no extra tap.
        state['diff'] = 'expert'
        flow.quick_tap.reset_mock()
        confirmed = flow.read_final_song(expected_id='676', fresh=False)
        self.assertEqual(confirmed['id'], '676')
        flow.quick_tap.assert_not_called()

    def test_settlement_never_sends_back_on_black_frame_or_home_screen(self):
        black = np.zeros((720, 1280, 3), dtype=np.uint8)
        normal = np.full((720, 1280, 3), 80, dtype=np.uint8)
        frames = [normal, black, normal, normal]
        state = {'index': -1, 'actions': [], 'clock': 0.0}
        flow = SimpleNamespace(
            report={},
            image=None,
            controller=SimpleNamespace(
                post_click=lambda x, y: (state['actions'].append(('click', x, y)),
                                         SimpleNamespace(wait=lambda: SimpleNamespace(succeeded=True)))[1],
                post_click_key=lambda key: (state['actions'].append(('key', key)),
                                            SimpleNamespace(wait=lambda: SimpleNamespace(succeeded=True)))[1],
            ),
            check_stop=Mock(),
            invalidate_frame_recognition=Mock(),
            require_clear_notification_overlay=Mock(),
            dismiss_notifications=Mock(return_value=False),
            reco=Mock(side_effect=lambda node: True if (node == 'CU_HomeBand' and state['index'] == 2) else False),
            hit_text=Mock(return_value=None),
            tap=Mock(),
            tap_hit=Mock(),
            click=Mock(),
            ocr=Mock(return_value=[]),
        )
        flow.snap = Mock(side_effect=lambda: (
            state.__setitem__('index', min(state['index'] + 1, len(frames) - 1)),
            setattr(flow, 'image', frames[state['index']]),
        ))
        flow.pause = Mock(side_effect=lambda s: state.__setitem__('clock', state['clock'] + s))

        policy = SettlementPolicy(
            label='协力演出',
            destinations=lambda: state['index'] >= 3,
            can_finish=lambda: state['index'] >= 3,
            dialog_box_fn=lambda img: None,
            clock=lambda: state['clock'],
        )
        SettlementNavigator(flow, policy).run()
        # Frame 0 -> safe click; Frame 1 (black) -> skip BACK; Frame 2 (CU_HomeBand) -> skip BACK; Frame 3 -> done.
        self.assertEqual(state['actions'], [('click', *SAFE_ADVANCE_POINT)])
        self.assertEqual(flow.report['settlement']['back_presses'], 0)


class WakeupSubpageRecoveryFixTests(unittest.TestCase):
    def test_wakeup_returns_home_via_menu_when_already_on_ingame_subpage(self):
        flow = WakeupFlow.__new__(WakeupFlow)
        flow.ctx = _dummy_context()
        flow.timeout = 30
        flow.unknown_timeout = 10
        flow.allow_download = False
        flow.rules = json.loads(RULES.read_text(encoding='utf-8'))
        flow.report = {'status': 'running', 'steps': []}
        flow.game = SimpleNamespace(launch=Mock())
        flow.require_game_foreground = Mock()
        flow.record = Mock()
        flow.save_frame = Mock()
        flow.save_report = Mock()
        flow.check_stop = Mock()
        flow.dismiss_notifications = Mock(return_value=False)

        subpage = np.full((720, 1280, 3), 245, dtype=np.uint8)
        menu_modal = _modal_frame()
        home = np.full((720, 1280, 3), 250, dtype=np.uint8)

        stage = {'step': 'subpage', 'taps': []}

        def snap():
            flow.image = {'subpage': subpage, 'menu': menu_modal, 'home': home}[stage['step']]

        def reco(name):
            if stage['step'] == 'subpage' and name == 'DY_MenuButton':
                return SimpleNamespace(box=[1190, 15, 75, 70])
            if stage['step'] == 'menu' and name in ('DY_MenuHeader', 'DY_MenuHome'):
                return SimpleNamespace(box=[160, 180, 150, 50])
            if stage['step'] == 'home' and name in ('CU_HomeBand', 'LV_HomeEntry'):
                return SimpleNamespace(box=[800, 600, 100, 80])
            return None

        def tap_hit(hit):
            stage['taps'].append(stage['step'])
            if stage['step'] == 'subpage':
                stage['step'] = 'menu'
            elif stage['step'] == 'menu':
                stage['step'] = 'home'

        def ocr(roi, expected='.+', only_rec=False):
            if stage['step'] == 'menu':
                return [
                    SimpleNamespace(text='菜单', box=[185, 145, 65, 30], score=0.99),
                    SimpleNamespace(text='主页', box=[260, 210, 65, 30], score=0.99),
                    SimpleNamespace(text='登录账号选择', box=[880, 390, 140, 30], score=0.99),
                    SimpleNamespace(text='用户协议', box=[420, 480, 90, 30], score=0.99),
                    SimpleNamespace(text='隐私协议', box=[650, 480, 90, 30], score=0.99),
                ]
            return [SimpleNamespace(text='7.5周年纪念道具交换所', box=[100, 60, 260, 30], score=0.99)]

        flow.snap = Mock(side_effect=snap)
        flow.ocr = Mock(side_effect=ocr)
        flow.reco = Mock(side_effect=reco)
        flow.tap_hit = Mock(side_effect=tap_hit)
        flow.tap = Mock()

        with patch('wakeup.pause'):
            flow.run()

        self.assertEqual(flow.report['status'], 'finished')
        self.assertEqual(stage['taps'], ['subpage', 'menu'])
        flow.tap.assert_not_called()  # Never fired blind fallback tap on exchange shop!

    def test_wakeup_ignores_dimmed_menu_button(self):
        flow = WakeupFlow.__new__(WakeupFlow)
        flow.image = np.full((720, 1280, 3), 130, dtype=np.uint8)
        flow.reco = Mock(return_value=SimpleNamespace(box=[1190, 15, 75, 70]))
        self.assertIsNone(flow.active_menu_button())


if __name__ == '__main__':
    unittest.main()
