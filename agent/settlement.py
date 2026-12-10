"""Unified live settlement navigator using safe-pixel + BACK cadence with fallback."""
from dataclasses import dataclass
import re
import time

import numpy as np

from costume_unlock import FlowError, normalized
from notifications import dialog_box
from task_logging import log


# Bottom-right literal pixel avoids the home "Live" button hitbox (<= 1265, 710)
# and all settlement footer confirmation controls.
SAFE_ADVANCE_POINT = (1279, 719)
ANDROID_KEYCODE_BACK = 4
EXIT_GAME_PATTERN = re.compile(r'退出游戏|结束游戏|离开游戏|关闭游戏')
SPEND_GUARD = re.compile(r'消耗|购买|花费|招募(?!券)|交换|兑换|恢复体力|继续演出')
DEFAULT_FOOTER_ROI = (940, 602, 274, 100)
DEFAULT_FOOTER_PATTERN = '^下一步$|^确定$|^确认$|^关闭$'


def _frame_thumbnail(image):
    if not isinstance(image, np.ndarray) or image.ndim != 3 or image.shape[0] < 16 or image.shape[1] < 16:
        return None
    return image[::16, ::16].astype(np.int16)


def _frame_changed(before, after, threshold=1.5):
    if before is None or after is None or before.shape != after.shape:
        return True
    return float(np.mean(np.abs(before - after))) >= threshold


def _is_black_frame(image):
    if not isinstance(image, np.ndarray) or image.size == 0:
        return False
    return float(image.mean()) < 4.0


def _boxes_close(left, right, tolerance=4):
    if left is None or right is None or len(left) != 4 or len(right) != 4:
        return False
    return all(abs(int(a) - int(b)) <= tolerance for a, b in zip(left, right))


def _check_stop(flow):
    fn = getattr(flow, 'check_stop', None)
    if callable(fn) and (getattr(flow, 'ctx', None) is not None or 'check_stop' in getattr(flow, '__dict__', {})):
        fn()


def _invalidate(flow):
    fn = getattr(flow, 'invalidate_frame_recognition', None)
    if callable(fn):
        fn()


def _pause(flow, seconds):
    fn = getattr(flow, 'pause', None)
    if callable(fn):
        fn(seconds)
    else:
        _check_stop(flow)
        time.sleep(seconds)


@dataclass
class SettlementPolicy:
    label: str
    destinations: object
    timeout_s: float = 180.0
    timeout_message: str = '未识别演出结算页面，保留现场'
    guard_frame: object = None
    handle_modals: object = None
    handle_talk: object = None
    on_frame: object = None
    can_finish: object = None
    allow_back_now: object = None
    before_footer_click: object = None
    after_footer_click: object = None
    footer_roi: tuple = DEFAULT_FOOTER_ROI
    footer_pattern: str = DEFAULT_FOOTER_PATTERN
    unknown_dialog_grace_s: float = 0.0
    accelerate_wait_s: float = 0.25
    back_wait_s: float = 0.6
    fallback_wait_s: float = 0.5
    post_fallback_wait_s: float = 0.0
    back_stagnant_limit: int = 2
    max_same_control_clicks: int = 3
    back_recheck_age_s: float = 0.35
    back_recheck_change_threshold: float = 12.0
    check_live_failed: bool = False
    require_clear_before_destination: bool = True
    dialog_box_fn: object = dialog_box
    clock: object = time.monotonic


class SettlementNavigator:
    """Advance settlement screens safely: inspect -> guard -> single input -> re-snap."""

    def __init__(self, flow, policy):
        self.flow = flow
        self.policy = policy
        self._cadence_disabled = False
        self._next_step = 'accelerate'
        self._back_disabled_after_talk = False
        self._back_sent_any = False
        self._awaiting_back_effect = False
        self._before_back_thumb = None
        self._back_stagnant_streak = 0
        self._awaiting_safe_effect = False
        self._before_safe_thumb = None
        self._safe_stagnant_streak = 0
        self._fallback_logged = False
        self._last_footer_box = None
        self._last_footer_thumb = None
        self._same_footer_clicks = 0
        self._talk_last_node = None
        self._talk_same_clicks = 0
        self.stats = {
            'accelerate_clicks': 0,
            'back_presses': 0,
            'back_fallbacks': 0,
            'back_rechecks': 0,
            'back_recheck_aborts': 0,
            'fallback_clicks': 0,
            'modal_actions': 0,
            'talk_actions': 0,
        }

    def _can_cadence(self):
        if self._cadence_disabled:
            return False
        ctrl = getattr(self.flow, 'controller', None)
        if ctrl is None or not (hasattr(ctrl, 'post_click') and hasattr(ctrl, 'post_click_key')):
            return False
        # Android KEYCODE_BACK (4) applies only to Android ADB controllers.
        info = getattr(ctrl, 'info', None)
        if isinstance(info, dict) and 'type' in info and info['type'] != 'adb':
            return False
        return True

    def _safe_click(self, *, track_stagnation=False):
        _check_stop(self.flow)
        _invalidate(self.flow)
        ctrl = self.flow.controller
        if track_stagnation:
            self._before_safe_thumb = _frame_thumbnail(getattr(self.flow, 'image', None))
        try:
            job = ctrl.post_click(*SAFE_ADVANCE_POINT)
            ok = bool(job.wait().succeeded)
        except Exception:
            ok = False
        if not ok:
            self._cadence_disabled = True
            self.stats['back_fallbacks'] += 1
            log(f'[{self.policy.label}] 结算安全像素点击未确认，回退常规控件识别', level='warn')
            return False
        self.stats['accelerate_clicks'] += 1
        if track_stagnation:
            self._awaiting_safe_effect = True
        return True

    def _recheck_before_back(self, snap_thumb):
        """Re-capture right before BACK when recognition took long enough to transition."""
        self.stats['back_rechecks'] += 1
        self.flow.snap()
        fresh_image = getattr(self.flow, 'image', None)
        fresh_thumb = _frame_thumbnail(fresh_image)
        if _is_black_frame(fresh_image):
            self.stats['back_recheck_aborts'] += 1
            return False, False, True
        if _frame_changed(snap_thumb, fresh_thumb, threshold=self.policy.back_recheck_change_threshold):
            self.stats['back_recheck_aborts'] += 1
            return False, True, True
        if self.policy.dialog_box_fn(fresh_image) is not None:
            self.stats['back_recheck_aborts'] += 1
            return False, False, False
        if self.flow.reco('CU_HomeBand') or self.policy.destinations():
            self.stats['back_recheck_aborts'] += 1
            return False, False, False
        return True, False, False

    def _send_back(self):
        _check_stop(self.flow)
        _invalidate(self.flow)
        ctrl = self.flow.controller
        self._before_back_thumb = _frame_thumbnail(getattr(self.flow, 'image', None))
        try:
            job = ctrl.post_click_key(ANDROID_KEYCODE_BACK)
            ok = bool(job.wait().succeeded)
        except Exception:
            ok = False
        if not ok:
            self._cadence_disabled = True
            self.stats['back_fallbacks'] += 1
            log(f'[{self.policy.label}] 结算 BACK 按键未确认，回退常规控件识别', level='warn')
            return False
        self.stats['back_presses'] += 1
        self._back_sent_any = True
        self._awaiting_back_effect = True
        return True

    def _guard_accidental_exit_dialog(self, box):
        """If BACK unexpectedly opened Android quit-game prompt, cancel it and stop."""
        if not self._back_sent_any or box is None:
            return
        ocr = getattr(self.flow, 'ocr', None)
        if not callable(ocr):
            return
        x, y, w, h = box
        hits = ocr([x + 12, y + 8, w - 24, h - 16])
        if not hits:
            return
        text = ' '.join(normalized(hit.text) for hit in hits)
        if not EXIT_GAME_PATTERN.search(text):
            return
        if SPEND_GUARD.search(text):
            raise FlowError(f'{self.policy.label}结算期间出现未知交易弹窗，保留现场')
        footer = [hit for hit in hits if hit.box[1] > y + h * 0.55]
        cancel = [hit for hit in footer if normalized(hit.text) == '取消']
        if len(cancel) != 1:
            raise FlowError(f'{self.policy.label}结算期间意外触发退出游戏确认且未找到唯一取消按钮，保留现场')
        for attempt in range(self.policy.max_same_control_clicks):
            _check_stop(self.flow)
            if attempt:
                log(f'[{self.policy.label}] 退出游戏确认仍未关闭，第 {attempt}/2 次补点取消', level='warn')
            self.flow.tap_hit(cancel[0])
            _pause(self.flow, 0.35)
            self.flow.snap()
            new_box = self.policy.dialog_box_fn(getattr(self.flow, 'image', None))
            if new_box is None:
                raise FlowError(f'{self.policy.label}结算期间意外触发退出游戏确认，已取消并保留现场')
            nx, ny, nw, nh = new_box
            new_hits = ocr([nx + 12, ny + 8, nw - 24, nh - 16])
            new_text = ' '.join(normalized(hit.text) for hit in new_hits)
            if not EXIT_GAME_PATTERN.search(new_text):
                raise FlowError(f'{self.policy.label}结算期间意外触发退出游戏确认，已处理但页面变化，保留现场')
            new_cancel = [hit for hit in new_hits if hit.box[1] > ny + nh * 0.55 and normalized(hit.text) == '取消']
            if len(new_cancel) != 1:
                break
            cancel = new_cancel
        raise FlowError(f'{self.policy.label}结算期间意外触发退出游戏确认，取消 3 次后仍未消失，保留现场')

    def _default_handle_talk(self):
        for node, coords in (('LV_TalkSkipConfirm', (770, 448)), ('LV_TalkSkip', None), ('LV_TalkMenu', None)):
            if self.flow.reco(node):
                if self._talk_last_node == node:
                    self._talk_same_clicks += 1
                    if self._talk_same_clicks >= self.policy.max_same_control_clicks:
                        raise FlowError(f'{self.policy.label}演出后对话控件 {node} 点击 3 次后未变化，保留现场')
                else:
                    self._talk_last_node = node
                    self._talk_same_clicks = 1
                if coords is not None:
                    self.flow.tap(*coords)
                else:
                    self.flow.click(node)
                self.stats['talk_actions'] += 1
                return True
        self._talk_last_node = None
        self._talk_same_clicks = 0
        return False

    def _fallback_advance(self):
        dismiss = getattr(self.flow, 'dismiss_notifications', None)
        if callable(dismiss) and getattr(self.flow, 'image', None) is not None:
            if self.policy.dialog_box_fn(self.flow.image) is not None and dismiss():
                self._back_stagnant_streak = 0
                self._fallback_logged = False
                self._same_footer_clicks = 0
                self.stats['modal_actions'] += 1
                return True
        button = self.flow.hit_text(list(self.policy.footer_roi), self.policy.footer_pattern)
        if button is None:
            self._last_footer_box = None
            self._same_footer_clicks = 0
            return False
        box = getattr(button, 'box', None)
        thumb = _frame_thumbnail(getattr(self.flow, 'image', None))
        same_screen = (
            self._last_footer_box is not None
            and _boxes_close(box, self._last_footer_box)
            and not _frame_changed(self._last_footer_thumb, thumb)
        )
        if same_screen:
            self._same_footer_clicks += 1
            if self._same_footer_clicks >= self.policy.max_same_control_clicks:
                raise FlowError(f'{self.policy.label}结算按钮点击 {self.policy.max_same_control_clicks} 次后画面未变化，保留现场')
            log(f'[{self.policy.label}] 结算按钮未生效，第 {self._same_footer_clicks}/2 次补点', level='warn')
        else:
            self._same_footer_clicks = 1
        self._last_footer_box = box
        self._last_footer_thumb = thumb
        if callable(self.policy.before_footer_click):
            self.policy.before_footer_click()
        self.flow.tap_hit(button)
        self.stats['fallback_clicks'] += 1
        if callable(self.policy.after_footer_click):
            self.policy.after_footer_click()
        return True

    def _record_stats(self):
        report = getattr(self.flow, 'report', None)
        if isinstance(report, dict):
            report['settlement'] = dict(self.stats)

    def run(self):
        policy = self.policy
        deadline = policy.clock() + policy.timeout_s
        overlay_since = None
        try:
            while policy.clock() < deadline:
                _check_stop(self.flow)
                self.flow.snap()
                snap_at = policy.clock()
                current_thumb = _frame_thumbnail(getattr(self.flow, 'image', None))
                if self._awaiting_back_effect:
                    self._awaiting_back_effect = False
                    if _frame_changed(self._before_back_thumb, current_thumb):
                        self._back_stagnant_streak = 0
                        self._fallback_logged = False
                    else:
                        self._back_stagnant_streak += 1
                if self._awaiting_safe_effect:
                    self._awaiting_safe_effect = False
                    if _frame_changed(self._before_safe_thumb, current_thumb):
                        self._safe_stagnant_streak = 0
                    else:
                        self._safe_stagnant_streak += 1

                if callable(policy.guard_frame) and policy.guard_frame():
                    return

                if policy.check_live_failed and self.flow.hit_text([190, 200, 350, 90], '演出失败'):
                    raise FlowError('演出失败，已停止；不会使用星石继续')

                if callable(policy.handle_modals) and policy.handle_modals():
                    self.stats['modal_actions'] += 1
                    self._next_step = 'accelerate'
                    self._back_stagnant_streak = 0
                    self._safe_stagnant_streak = 0
                    self._fallback_logged = False
                    self._same_footer_clicks = 0
                    overlay_since = None
                    continue

                talk_handler = policy.handle_talk if callable(policy.handle_talk) else self._default_handle_talk
                if talk_handler():
                    if callable(policy.handle_talk):
                        self.stats['talk_actions'] += 1
                    # Post-live story/talk transitions directly toward Home; never send
                    # Android BACK on a following fade/transition frame.
                    self._next_step = 'accelerate'
                    self._back_disabled_after_talk = True
                    self._back_stagnant_streak = 0
                    self._safe_stagnant_streak = 0
                    self._fallback_logged = False
                    self._same_footer_clicks = 0
                    overlay_since = None
                    continue

                box = policy.dialog_box_fn(getattr(self.flow, 'image', None))
                if box is not None:
                    self._guard_accidental_exit_dialog(box)
                    if policy.unknown_dialog_grace_s > 0:
                        overlay_since = overlay_since or policy.clock()
                        if policy.clock() - overlay_since > policy.unknown_dialog_grace_s:
                            self.flow.require_clear_notification_overlay()
                        _pause(self.flow, 0.2)
                        continue
                    self.flow.require_clear_notification_overlay()
                overlay_since = None

                if callable(policy.on_frame):
                    policy.on_frame()

                can_finish = policy.can_finish() if callable(policy.can_finish) else True
                if can_finish:
                    if policy.require_clear_before_destination:
                        self.flow.require_clear_notification_overlay()
                    if policy.destinations():
                        return

                allow_back = policy.allow_back_now() if callable(policy.allow_back_now) else True
                effective_allow_back = allow_back and not self._back_disabled_after_talk
                can_cadence = self._can_cadence()

                if can_cadence and not effective_allow_back:
                    if self._back_disabled_after_talk and self._safe_stagnant_streak >= policy.back_stagnant_limit:
                        self._before_safe_thumb = current_thumb
                        if self._fallback_advance():
                            self._awaiting_safe_effect = True
                            if policy.post_fallback_wait_s > 0:
                                _pause(self.flow, policy.post_fallback_wait_s)
                            continue
                    if self._safe_click(track_stagnation=self._back_disabled_after_talk):
                        _pause(self.flow, policy.accelerate_wait_s)
                        continue
                    can_cadence = False

                if can_cadence and self._back_stagnant_streak < policy.back_stagnant_limit:
                    if self._next_step == 'accelerate':
                        if self._safe_click():
                            self._next_step = 'back'
                            _pause(self.flow, policy.accelerate_wait_s)
                            continue
                    else:
                        # Never queue BACK on a black fade/loading frame or on
                        # the Home screen (where BACK opens the exit-game prompt).
                        if _is_black_frame(getattr(self.flow, 'image', None)) or self.flow.reco('CU_HomeBand'):
                            _pause(self.flow, policy.accelerate_wait_s)
                            continue
                        if (policy.back_recheck_age_s is not None
                                and (policy.clock() - snap_at) >= policy.back_recheck_age_s):
                            ok_to_back, scene_changed, should_pause = self._recheck_before_back(current_thumb)
                            if not ok_to_back:
                                if scene_changed:
                                    self._next_step = 'accelerate'
                                if should_pause:
                                    _pause(self.flow, policy.accelerate_wait_s)
                                continue
                        if self._send_back():
                            self._next_step = 'accelerate'
                            _pause(self.flow, policy.back_wait_s)
                            continue

                if self._back_stagnant_streak >= policy.back_stagnant_limit and not self._fallback_logged:
                    self._fallback_logged = True
                    self.stats['back_fallbacks'] += 1
                    log(f'[{policy.label}] 结算 BACK 连续 {self._back_stagnant_streak} 次画面无变化，回退安全控件识别',
                        level='warn')

                if self._fallback_advance():
                    self._next_step = 'accelerate'
                    if self._back_stagnant_streak >= policy.back_stagnant_limit:
                        self._back_stagnant_streak = 0
                        self._fallback_logged = False
                    if policy.post_fallback_wait_s > 0:
                        _pause(self.flow, policy.post_fallback_wait_s)
                    continue

                _pause(self.flow, policy.fallback_wait_s)
            raise FlowError(policy.timeout_message)
        finally:
            self._record_stats()
