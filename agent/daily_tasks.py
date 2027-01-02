"""Home rewards, Michelle collections and the daily free recruitment."""
from task_logging import log, finish, failure, record_warning
import json
from pathlib import Path
import time

import numpy as np
from maa.custom_action import CustomAction

from costume_unlock import CostumeFlow, FlowError, normalized
from notifications import NotificationMixin, dialog_box
from daily_policy import (EXCHANGE_CATEGORIES, integer, mission_page, mission_tab_index,
                          remaining_draws, verify_exchange, verify_free_confirmation,
                          selected_exchange_categories, verify_event_free_confirmation)


def left_mission_toast(image):
    """Detect left-edge mission/album achievement banners covering the mission tabs."""
    if not isinstance(image, np.ndarray) or image.shape[:2] != (720, 1280):
        return False
    strip = image[100:158, 0:180].astype(np.int16)
    b, g, r = strip[:, :, 0], strip[:, :, 1], strip[:, :, 2]
    pink = (r > 200) & (g < 100) & (b > 70) & (r - g > 120)
    wide_rows = np.sum((pink.mean(axis=1) > 0.55) & (pink[:, :15].mean(axis=1) > 0.8))
    return int(wide_rows) >= 14


def _boxes_close(first, second, tolerance=4):
    return (first is not None and second is not None
            and len(first) == 4 and len(second) == 4
            and all(abs(int(a) - int(b)) <= tolerance for a, b in zip(first, second)))


class MissionTabUnconfirmed(FlowError):
    def __init__(self, expected, selected):
        super().__init__(f'未确认任务标签：{expected} / {selected}')
        self.selected = selected


class DailyFlow(NotificationMixin, CostumeFlow):
    def __init__(self, context):
        super().__init__(context, 0)
        self.report = {"status": "running", "claims": [], "exchanges": [], "draws": 0}

    def hit_text(self, roi, expected):
        hits = self.ocr(roi, expected)
        return hits[0] if hits else None

    def tap_hit(self, hit):
        x, y, w, h = hit.box
        self.tap(x+w//2, y+h//2)

    def stable_integer(self, roi):
        previous = None
        text = ''
        for _ in range(4):
            self.snap()
            text = self.text(roi)
            try:
                current = integer(text)
            except ValueError:
                current = None
            if current is not None and current == previous:
                return current
            previous = current
            time.sleep(0.15)
        raise FlowError(f'无法读取稳定的数量：{text!r}')

    def _is_clear_home(self):
        return (dialog_box(getattr(self, 'image', None)) is None
                and not self.reco("DY_MenuHeader")
                and bool(self.reco("CU_HomeBand")))

    def _dismiss_home_modals(self):
        if self.dismiss_notifications():
            return True
        if self.reco("DY_ObtainedHeader") or self.reco("DY_ClaimedHeader"):
            self.tap(640, 601)
            return True
        if self.reco("DY_ExchangeSuccess"):
            self.tap(640, 526)
            return True
        if self.reco("DY_ExchangeQuantity") or self.reco("DY_ExchangeVerify"):
            self.tap(509, 582)
            return True
        if self.reco("DY_FreeConfirm"):
            self.tap(509, 476)
            return True
        return False

    def open_page(self, entry_node, target_node, *, label, timeout=16.0,
                  attempt_wait=4.0, max_attempts=3):
        """Click a navigation entry and verify target_node, with fresh re-recognition retries."""
        deadline = time.monotonic() + timeout
        attempts = 0
        last_click_at = None
        entry_disappeared = False
        stable_box = None
        while time.monotonic() < deadline:
            self.check_stop()
            self.snap()
            if self.dismiss_notifications():
                stable_box = None
                continue
            if self.reco(target_node):
                return
            self.require_clear_notification_overlay()
            hit = self.reco(entry_node)
            if not hit:
                if attempts > 0:
                    entry_disappeared = True
                stable_box = None
                time.sleep(0.25)
                continue
            if attempts == 0:
                self.tap_hit(hit)
                attempts = 1
                last_click_at = time.monotonic()
                entry_disappeared = False
                stable_box = None
                continue
            elapsed = time.monotonic() - last_click_at
            if elapsed < attempt_wait:
                time.sleep(0.25)
                continue
            if entry_disappeared:
                # Entry disappeared once (transition started) then reappeared.
                # Require two fresh stable frames before retrying.
                entry_disappeared = False
                stable_box = tuple(hit.box)
                time.sleep(0.25)
                continue
            if attempts >= max_attempts:
                break
            box = tuple(hit.box)
            if _boxes_close(box, stable_box):
                attempts += 1
                log(f'[{label}] 点击 {entry_node} 后仍未进入 {target_node}，重新识别后第 '
                    f'{attempts - 1}/{max_attempts - 1} 次补点', level='warn')
                self.report.setdefault('navigation_retries', []).append({
                    'label': label, 'entry': entry_node, 'target': target_node,
                    'retry': attempts - 1, 'box': list(box),
                })
                self.tap_hit(hit)
                last_click_at = time.monotonic()
                entry_disappeared = False
                stable_box = None
                continue
            stable_box = box
            time.sleep(0.25)
        raise FlowError(f'页面识别超时：{entry_node if attempts == 0 else target_node}')

    def home(self):
        for _ in range(6):
            self.snap()
            if self._dismiss_home_modals():
                continue
            if self.reco("DY_MenuHeader"):
                break
            self.require_clear_notification_overlay()
            break
        if self._is_clear_home():
            return
        # Phase 1: open the top-right menu if not already open, while also
        # recognizing an unobstructed home if a home-entry animation finishes.
        if not self.reco("DY_MenuHeader"):
            menu_deadline = time.monotonic() + 16.0
            menu_attempts = 0
            last_click_at = None
            stable_box = None
            reuse_frame = True
            while time.monotonic() < menu_deadline:
                self.check_stop()
                if reuse_frame:
                    reuse_frame = False
                else:
                    self.snap()
                    if self._dismiss_home_modals():
                        stable_box = None
                        continue
                if self._is_clear_home():
                    return
                if self.reco("DY_MenuHeader"):
                    break
                self.require_clear_notification_overlay()
                hit = self.reco("DY_MenuButton")
                if not hit:
                    stable_box = None
                    time.sleep(0.25)
                    continue
                if menu_attempts == 0:
                    self.tap_hit(hit)
                    menu_attempts = 1
                    last_click_at = time.monotonic()
                    stable_box = None
                    continue
                if time.monotonic() - last_click_at < 4.0:
                    time.sleep(0.25)
                    continue
                if menu_attempts >= 3:
                    raise FlowError("页面识别超时：DY_MenuHeader")
                box = tuple(hit.box)
                if _boxes_close(box, stable_box):
                    menu_attempts += 1
                    log(f'[返回主页] 点击菜单按钮后未打开菜单，重新识别后第 {menu_attempts - 1}/2 次补点',
                        level='warn')
                    self.report.setdefault('home_retries', []).append({
                        'stage': 'open_menu', 'retry': menu_attempts - 1, 'box': list(box),
                    })
                    self.tap_hit(hit)
                    last_click_at = time.monotonic()
                    stable_box = None
                    continue
                stable_box = box
                time.sleep(0.25)
            else:
                raise FlowError("页面识别超时：DY_MenuHeader")
        # Phase 2: click "主页" in the menu and wait for home, retrying only if
        # the menu dialog remains open with a stable DY_MenuHome button.
        home_deadline = time.monotonic() + 25.0
        home_attempts = 0
        last_click_at = None
        menu_closed = False
        stable_box = None
        reuse_frame = True
        while time.monotonic() < home_deadline:
            self.check_stop()
            if reuse_frame:
                reuse_frame = False
            else:
                self.snap()
                if self._dismiss_home_modals():
                    stable_box = None
                    continue
            if self._is_clear_home():
                return
            if self.reco("DY_MenuHeader"):
                hit = self.reco("DY_MenuHome")
                if not hit:
                    stable_box = None
                    time.sleep(0.25)
                    continue
                if home_attempts == 0:
                    self.tap_hit(hit)
                    home_attempts = 1
                    last_click_at = time.monotonic()
                    menu_closed = False
                    stable_box = None
                    continue
                if menu_closed:
                    # Menu disappeared once (transition may be in flight); wait
                    # for cooldown before re-evaluating stability.
                    if time.monotonic() - last_click_at < 4.0:
                        time.sleep(0.25)
                        continue
                    menu_closed = False
                    stable_box = tuple(hit.box)
                    time.sleep(0.25)
                    continue
                if time.monotonic() - last_click_at < 4.0:
                    time.sleep(0.25)
                    continue
                if home_attempts >= 3:
                    raise FlowError("页面识别超时：CU_HomeBand")
                box = tuple(hit.box)
                if _boxes_close(box, stable_box):
                    home_attempts += 1
                    log(f'[返回主页] 点击菜单“主页”后仍停留在菜单，重新识别后第 {home_attempts - 1}/2 次补点',
                        level='warn')
                    self.report.setdefault('home_retries', []).append({
                        'stage': 'menu_home', 'retry': home_attempts - 1, 'box': list(box),
                    })
                    self.tap_hit(hit)
                    last_click_at = time.monotonic()
                    menu_closed = False
                    stable_box = None
                    continue
                stable_box = box
                time.sleep(0.25)
                continue
            if home_attempts > 0:
                menu_closed = True
            stable_box = None
            self.require_clear_notification_overlay()
            time.sleep(0.25)
        raise FlowError("页面识别超时：CU_HomeBand")

    def finish_claim(self, list_header, timeout=30):
        """Observe the claim result, drain notices, then verify the list is clear."""
        deadline = time.monotonic() + timeout
        confirmed = False
        legacy_attempts = 0
        while time.monotonic() < deadline:
            self.snap()
            # Item-specific notices can replace or precede the generic receipt.
            if self.dismiss_notifications():
                confirmed = True
                continue
            if self.reco("DY_ClaimedHeader"):
                if legacy_attempts >= 3:
                    raise FlowError("一键领取结果点击后未消失")
                self.tap(640, 601)
                legacy_attempts += 1
                confirmed = True
                continue
            self.require_clear_notification_overlay()
            if confirmed and self.reco(list_header):
                return
            time.sleep(.25)
        raise FlowError("领取结果未确认或未返回列表，不重复领取")

    def gifts(self):
        log('[主页礼物] 正在打开礼物箱')
        self.home()
        self.open_page("DY_GiftEntry", "DY_GiftHeader", label="主页礼物")
        for _ in range(100):
            self.wait("DY_GiftHeader")
            if self.reco("DY_GiftEmpty"):
                self.report["status"] = "finished"
                self.home()
                return
            button = self.hit_text([975,105,225,63], "一键领取")
            if not button:
                # The fixed header appears before the list finishes sliding in.
                deadline = time.monotonic()+8
                while not button and time.monotonic()<deadline:
                    time.sleep(.25)
                    self.snap()
                    button = self.hit_text([975,105,225,63], "一键领取")
                if not button:
                    raise FlowError("礼物列表中找不到一键领取")
            self.tap_hit(button)
            self.finish_claim("DY_GiftHeader")
            self.report["claims"].append("gifts")
            log(f'[主页礼物] 已确认领取第 {len(self.report["claims"])} 批礼物')
        raise FlowError("礼物领取未收敛，请检查容量限制")

    def wait_mission_tabs_clear(self, timeout=15.0):
        """Wait for transient left-edge achievement banners covering mission tabs."""
        if not left_mission_toast(getattr(self, 'image', None)):
            return
        log('[任务奖励] 左侧出现任务达成提示横幅，等待其消失')
        self.report['mission_toast_waits'] = self.report.get('mission_toast_waits', 0) + 1
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.check_stop()
            time.sleep(0.3)
            self.snap()
            if self.dismiss_notifications():
                continue
            self.require_clear_notification_overlay()
            if not left_mission_toast(getattr(self, 'image', None)):
                time.sleep(0.25)
                self.snap()
                if not left_mission_toast(getattr(self, 'image', None)):
                    return
        raise FlowError('左侧任务达成提示横幅等待超时，保留现场')

    def mission_tabs(self):
        """Read complete visible tabs in screen order, without a name whitelist."""
        self.require_clear_notification_overlay()
        self.wait_mission_tabs_clear()
        # The blank left edge of each card separates even two-line labels.
        white = (self.image[90:710,60:72].min(axis=2) > 235).mean(axis=1) > .8
        edges = np.flatnonzero(np.diff(np.r_[False,white,False]))
        hits = self.ocr([80,100,160,610])
        tabs = []
        for top,bottom in zip(edges[::2]+90,edges[1::2]+90):
            if not (100 < top and bottom < 710 and 65 <= bottom-top <= 100):
                continue  # A clipped card must be scrolled fully into view first.
            lines = sorted((hit for hit in hits if top <= hit.box[1]
                            and hit.box[1]+hit.box[3] <= bottom),
                           key=lambda hit:(hit.box[1],hit.box[0]))
            name = normalized(''.join(hit.text for hit in lines))
            if not name:
                raise FlowError('任务标签文字无法识别，不跳过此页')
            tabs.append((name,(150,int((top+bottom)//2))))
        if not tabs:
            raise FlowError('未识别到完整任务标签')
        return tabs

    def scroll_mission_tabs(self, direction):
        self.wait_mission_tabs_clear()
        before = self.image[100:710,35:235].astype(float)
        self.swipe(150,*direction)
        self.wait("DY_MissionHeader")
        self.wait_mission_tabs_clear()
        return np.mean(np.abs(self.image[100:710,35:235].astype(float)-before)) >= 1

    def claim_mission_category(self, category):
        self.wait("DY_MissionHeader")
        page = self.mission_page()
        # A category may remember its last page. Start at the first to cover all rewards.
        while page and page[0] > 1:
            page = self.switch_mission_page(page, -1)
        for _ in range(100):
            self.claim_mission_page(category)
            current, total = page or (1, 1)
            self.report.setdefault('mission_pages', []).append(
                {'category': category, 'page': current, 'total': total})
            log(f"[任务奖励] 已检查：{category} {current}/{total}")
            actual = self.mission_page()
            if actual != page:
                # Claiming can rebuild/paginate the list. Process the current
                # page before advancing so refreshed rewards are not skipped.
                page = actual
                continue
            if current == total:
                return
            page = self.switch_mission_page(page, 1)
        raise FlowError(f"任务分页遍历未收敛：{category}")

    def mission_page(self):
        self.require_clear_notification_overlay()
        if not self.reco("DY_MissionNext"):
            return None  # Single-page relationship cards have unrelated text here.
        text = self.text([880, 160, 100, 35])
        try:
            return mission_page(text)
        except ValueError as exc:
            raise FlowError(str(exc)) from exc

    def switch_mission_page(self, page, direction):
        current, total = page
        expected = (current + direction, total)
        if direction not in (-1, 1) or not 1 <= expected[0] <= total:
            raise FlowError("任务翻页超出范围")
        self.require_clear_notification_overlay()
        # Arrow colour alone is unreliable: even the disabled arrow matches the template.
        self.tap(955 if direction > 0 else 898, 142)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.snap()
            if self.reco("DY_MissionHeader"):
                try:
                    actual = self.mission_page()
                except FlowError:
                    actual = None  # Allow a short transition, without clicking again.
                if actual == expected:
                    return actual
            time.sleep(.2)
        raise FlowError(f"未确认任务翻页：{current}/{total} → {expected[0]}/{total}")

    def claim_mission_page(self, category):
        # All-claim only covers the currently displayed page of this category.
        for _ in range(100):
            self.wait("DY_MissionHeader")
            # Relationship cards push the shared claim button below the header.
            button = self.hit_text([1020,100,252,190], "^(?:全部领取|一键领取)$")
            if not button:
                if (self.hit_text([950,580,282,76], "^创建邀请码$|^输入邀请码$")
                        or self.hit_text([260,125,1000,65], "^创建邀请码$|^输入邀请码$")
                        or (self.hit_text([1060,580,190,85], "^复制$")
                            and self.hit_text([300,185,950,470], "邦友邀请|邀请码"))):
                    self.report.setdefault('skipped_missions',[]).append({'category':category,'reason':'invitation_not_linked'})
                    log(f'[任务奖励] {category}：未建立邀请关系，跳过')
                    return  # No existing invitation relationship, hence no rewards to claim.
                if self.hit_text([600,365,350,65], '^此任务已被锁定$'):
                    self.report.setdefault('skipped_missions',[]).append({'category':category,'reason':'locked'})
                    log(f'[任务奖励] {category}：任务未解锁，跳过')
                    return
                raise FlowError(f"任务分类没有已支持的领取按钮：{category}")
            x,y,w,h = button.box
            # Sample the button fill beside its text: disabled buttons are grey.
            enabled = np.median(self.image[y+2:y+h-2, max(1020,x-25):x-7]) > 220
            if not enabled:
                return
            # Confirm the enabled claim button on a second settled frame so a
            # tab-transition flash or animation cannot cause a missed/stale tap.
            time.sleep(.15)
            self.wait("DY_MissionHeader")
            confirmed_button = self.hit_text([1020,100,252,190], "^(?:全部领取|一键领取)$")
            if not confirmed_button:
                continue
            cx,cy,cw,ch = confirmed_button.box
            if np.median(self.image[cy+2:cy+ch-2, max(1020,cx-25):cx-7]) <= 220:
                return
            self.tap_hit(confirmed_button)
            self.finish_claim("DY_MissionHeader")
            self.report["claims"].append(category)
            log(f"[任务奖励] {category}：本批奖励领取已确认")
        raise FlowError(f"任务奖励领取未收敛：{category}")

    def confirm_mission_tab(self, name, tabs):
        names = [label for label, _ in tabs]
        for attempt in range(3):
            self.wait("DY_MissionHeader")
            self.require_clear_notification_overlay()
            self.wait_mission_tabs_clear()
            selected = normalized(''.join(hit.text for hit in sorted(
                self.ocr([80,178,160,72]), key=lambda hit:(hit.box[1],hit.box[0]))))
            index = mission_tab_index(selected, names)
            if index is not None and names[index] == name:
                if selected != name:
                    record_warning(self.report, '[任务奖励] 标签识别有单字差异，已唯一确认分类',
                                   expected=name, selected=selected)
                return selected
            if attempt < 2:
                time.sleep(.25)
        raise MissionTabUnconfirmed(name, selected)

    def select_mission_tab(self, name, tabs):
        """Retry only category navigation, after observing a stable fresh target."""
        names = [label for label, _ in tabs]
        point = tabs[names.index(name)][1]
        for attempt in range(3):
            self.check_stop()
            self.require_clear_notification_overlay()
            self.wait_mission_tabs_clear()
            self.tap(*point)
            try:
                return self.confirm_mission_tab(name, tabs)
            except MissionTabUnconfirmed as error:
                if attempt == 2:
                    raise
                # Unreadable/ambiguous labels are not evidence of a missed tap.
                if (mission_tab_index(error.selected, names) is None or
                        sum(mission_tab_index(name, [label]) is not None for label in names) != 1):
                    raise
                previous = None
                for observation in range(4):
                    self.wait('DY_MissionHeader', timeout=2)
                    self.require_clear_notification_overlay()
                    self.wait_mission_tabs_clear()
                    selected = normalized(''.join(hit.text for hit in sorted(
                        self.ocr([80,178,160,72]), key=lambda hit:(hit.box[1],hit.box[0]))))
                    index = mission_tab_index(selected, names)
                    if index is not None and names[index] == name:
                        return selected  # Delayed success: never re-click the new page.
                    if selected != error.selected:
                        raise error
                    fresh = self.mission_tabs()
                    targets = [row for row in fresh if mission_tab_index(name, [row[0]]) is not None]
                    if len(targets) != 1:
                        raise error
                    target = targets[0]
                    if (previous is not None and target[0] == previous[0] and
                            all(abs(a-b) <= 3 for a,b in zip(target[1],previous[1]))):
                        point = target[1]
                        break
                    previous = target
                    if observation < 3:
                        time.sleep(.25)
                else:
                    raise error
                detail = {'category': name, 'selected': selected,
                          'retry': attempt+1, 'point': list(point)}
                self.report.setdefault('mission_tab_retries', []).append(detail)
                log(f'[任务奖励] 点击后仍停在“{selected}”，重新识别“{name}”后'
                    f'第 {attempt+1}/2 次补点', level='warn')

    def missions(self):
        log('[任务奖励] 正在打开任务列表，从第一页检查各分类')
        self.home()
        self.open_page("DY_MissionEntry", "DY_MissionHeader", label="任务奖励")
        self.wait("DY_MissionHeader")
        for _ in range(12):
            if not self.scroll_mission_tabs((310,570)):
                break
        else:
            raise FlowError('任务标签未滚动到顶部')
        visited = self.report['mission_tabs'] = []
        visited_names = set()
        for _ in range(100):
            self.wait("DY_MissionHeader")
            tabs = self.mission_tabs()
            pending = next(((name,point) for name,point in tabs if name not in visited_names),None)
            if pending:
                name,_ = pending
                log(f"[任务奖励] 检查：{name}")
                selected = self.select_mission_tab(name, tabs)
                self.claim_mission_category(selected)
                visited.append(selected)
                visited_names.update((name, selected))
            elif not self.scroll_mission_tabs((560,320)):
                self.report["status"] = "finished"
                self.home()
                return
        raise FlowError('任务标签遍历未收敛')

    def open_exchange(self):
        log('[贴纸交换] 正在打开米歇尔交换所')
        self.home()
        self.open_page("DY_MenuButton", "DY_MenuHeader", label="贴纸交换")
        self.open_page("DY_MenuExchange", "DY_ExchangeHeader", label="贴纸交换")
        self.open_page("DY_MichelleEntry", "DY_MichelleHeader", label="贴纸交换")

    def select_exchange_category(self, category):
        log(f"[贴纸交换] 检查：{category}")
        self.wait("DY_MichelleHeader")
        x = dict(zip(EXCHANGE_CATEGORIES, (574,704,834,964,1094)))[category]
        self.tap(x,190)
        self.wait("DY_MichelleHeader")
        if np.median(self.image[177:205,x-46:x-27]) < 225:
            raise FlowError(f"未确认交换分类：{category}")
        return x

    def exchange_item(self, category, hit):
        cx = min((277,519,762,1004), key=lambda x: abs(x-(hit.box[0]+hit.box[2]//2)))
        cy = hit.box[1]+hit.box[3]//2
        cost = self.stable_integer([cx+5,cy-65,69,33])
        balance = self.stable_integer([390,112,76,34])
        if balance < cost:
            return False
        self.tap_hit(hit)
        self.wait("DY_ExchangeQuantity")
        if not self.reco("DY_StickerConfirm"):
            raise FlowError("未识别到米歇尔贴纸费用图标")
        name = normalized(self.text([391,301,493,37]))
        quantity = self.stable_integer([608,355,57,47])
        before = self.stable_integer([609,439,80,40])
        after = self.stable_integer([789,439,86,40])
        verify_exchange(category,quantity,before,after,cost)
        if not name:
            raise FlowError("无法确认交换项目")
        self.tap(770,582)
        self.wait("DY_ExchangeVerify")
        if normalized(self.text([391,301,493,37])) != name or not self.reco("DY_StickerConfirm"):
            raise FlowError("二次确认页的项目或货币不一致")
        quantity2 = self.stable_integer([836,368,47,35])
        before2 = self.stable_integer([609,408,80,36])
        after2 = self.stable_integer([789,408,86,36])
        verify_exchange(category,quantity2,before2,after2,cost)
        row = {"category":category,"name":name,"cost":cost,"before":before2,"after":after2,"status":"submitted"}
        self.report["exchanges"].append(row)
        self.tap(770,582)  # Submit exactly once. An uncertain result is never retried.
        self.wait("DY_ExchangeSuccess",20)
        self.tap(640,526)
        self.wait("DY_MichelleHeader")
        row["status"] = "success_confirmed"
        log(f"[贴纸交换] {category}：{name}，消耗 {cost} 贴纸")
        return True

    def exchange(self, categories=None):
        if categories is None:
            categories = selected_exchange_categories(self.ctx)
        if any(category not in EXCHANGE_CATEGORIES for category in categories):
            raise ValueError("未知交换分类")
        categories = [category for category in EXCHANGE_CATEGORIES if category in categories]
        self.report["categories"] = categories
        if not categories:
            self.report["status"] = "no_categories_selected"
            self.home()
            return
        self.open_exchange()
        for category in categories:
            self.select_exchange_category(category)
            for _ in range(1500):
                self.wait("DY_MichelleHeader")
                hits = [h for h in self.ocr([156,244,965,409], "^交换$")
                        if h.box[1]+h.box[3]//2 >= 312]
                if hits:
                    hit = min(hits,key=lambda h:(h.box[1],h.box[0]))
                    if not self.exchange_item(category,hit):
                        self.report["status"] = "insufficient_stickers"
                        self.home()
                        return
                    continue
                # Exchangeable items sort first; an empty top page finishes this category.
                break
            else:
                raise FlowError(f"交换操作未收敛：{category}")
        self.report["status"] = "finished"
        self.home()

    def select_free_recruit(self):
        # Continue on the page left by the event scan instead of reopening it.
        self.wait_recruit_page()
        if self.reco("DY_FreeBanner"):
            return
        if not self.reco("DY_FreeTab"):
            # The event scan may finish below the daily pool. Search from the
            # top when its tab is no longer visible, without leaving recruitment.
            self.rewind_recruit_tabs()
        previous = None
        for _ in range(30):
            self.snap()
            self.dismiss_notifications()
            self.require_clear_notification_overlay()
            if self.reco("DY_FreeTab"):
                self.click("DY_FreeTab")
                self.wait_recruit_page("DY_FreeBanner")
                return
            # The bottom-left promotion is fixed over the scrollable tabs.
            # Neither start a gesture there nor include it in movement checks.
            area = self.image[100:565,28:229].astype(float)
            if previous is not None and np.mean(np.abs(area-previous)) < 1:
                break
            previous = area
            self.swipe(130,520,320)
        raise FlowError("招募列表未找到每日三次免费演出招募")

    def free_remaining(self):
        self.wait("DY_FreeBanner")
        return remaining_draws(self.text([1110,596,108,36]))

    def finish_draw(self, return_node="DY_FreeBanner"):
        deadline = time.monotonic()+120
        attempts = {}
        last_action = {}
        result_seen = False
        previous_stage = None
        previous_member = None
        consecutive = 0
        while time.monotonic() < deadline:
            self.snap()
            if self.dismiss_notifications():
                continue
            if self.reco("DY_ObtainedHeader"):
                stage, target = "obtained", (640,602)
            elif self.reco("DY_RecruitResult") and np.median(self.image[145:170,110:130]) > 220:
                result_seen = True
                stage, target = "result", (1067,647)
            elif result_seen and self.reco(return_node):
                self.require_clear_notification_overlay()
                return
            elif hit := self.reco("DY_RecruitCut"):
                # The ticket can cover SKIP. Cut it through its own visible prompt.
                stage = "cut"
                x, y, w, h = hit.box
                target = (x+w//2, y+h//2)
            elif (self.reco("DY_MemberReveal") or self.reco("DY_FiveStarReveal")
                  or self.reco("DY_FullscreenMemberReveal")):
                # Full-screen reveals can omit the bottom-left Share button.
                # Require a recognized reveal and bound retries per member;
                # never repeat the draw submission.
                stage, target = "member", (985,570)
            elif hit := self.reco("DY_RecruitSkip"):
                stage = "skip"
                x, y, w, h = hit.box
                target = (x+w//2, y+h//2)
            else:
                time.sleep(0.4)
                continue
            self.report["draw_stage"] = stage
            member = normalized(self.text([580,270,670,435])) if stage == 'member' else None
            if stage != previous_stage or (member and member != previous_member):
                consecutive = 0
            previous_stage, previous_member = stage, member
            now = time.monotonic()
            # Re-recognize each time; retry only navigation, never the draw submission.
            if now-last_action.get(stage, float("-inf")) < 3:
                time.sleep(0.4)
                continue
            if consecutive >= 3:
                raise FlowError(f"招募阶段 {stage} 点击 3 次后仍未推进，不重复提交招募")
            consecutive += 1
            attempts[stage] = attempts.get(stage, 0)+1
            last_action[stage] = now
            self.report["draw_attempts"] = dict(attempts)
            log(f"[免费招募] {stage}：本画面第 {consecutive}/3 次推进")
            self.tap(*target)
        raise FlowError("招募结果未确认，不重复提交招募")

    def event_free_button(self):
        self.require_clear_notification_overlay()
        # Only the cost line inside recruitment buttons, never banner advertising.
        for hit in self.ocr([880,652,375,42], "^免费$"):
            x,y,w,h = hit.box
            # Used-up offers retain the word underneath a dark disabled overlay.
            if np.median(self.image[y:y+h,max(880,x-5):min(1255,x+w+5)]) > 220:
                return hit
        return None

    def wait_recruit_page(self, node="DY_RecruitDetails"):
        self.wait(node)
        # The page label can remain visible behind a sticker inheritance result.
        # Clear it before scrolling, comparing cards, or checking draw buttons.
        if self.dismiss_notifications():
            self.wait(node)
        self.require_clear_notification_overlay()

    def rewind_recruit_tabs(self):
        # Selecting a tab centers it at y=218. Scroll back to the first pool.
        for _ in range(30):
            before = self.image[100:565,28:229].astype(float)
            self.swipe(130,310,520)
            time.sleep(.8)
            self.wait_recruit_page()
            if np.mean(np.abs(self.image[100:565,28:229].astype(float)-before)) < 1:
                break
        else:
            raise FlowError("招募列表未回到顶部")

    def recruit_events(self):
        log('[免费招募] 正在检查活动免费招募')
        self.home()
        self.open_page("DY_RecruitEntry", "DY_RecruitDetails", label="免费招募")
        self.wait_recruit_page()
        self.rewind_recruit_tabs()
        visited = []
        for index in range(60):
            self.wait_recruit_page()
            card = self.image[180:255,45:215].copy()
            if any(np.mean(np.abs(card.astype(float)-old)) < 1 for old in visited):
                record_warning(self.report,'[免费招募] 招募列表未继续翻页，结束活动卡池扫描')
                return
            visited.append(card.astype(float))
            self.report["recruit_tabs_checked"] = index+1
            # The daily pool is handled separately after the event scan.
            if not self.reco("DY_FreeBanner"):
                for _ in range(20):
                    button = self.event_free_button()
                    if not button:
                        break
                    self.tap_hit(button)
                    self.wait("DY_EventFreeConfirm")
                    confirmation = self.text([370,260,540,160])
                    verify_event_free_confirmation(confirmation)
                    # A stale button in this pool must not repeat a completed
                    # offer. Different pools may use the same confirmation text.
                    offers = self.report.setdefault("event_draws", [])
                    if any(row['pool']==index and row["confirmation"]==normalized(confirmation) for row in offers):
                        self.tap(510,476)
                        self.wait_recruit_page()
                        record_warning(self.report,'[免费招募] 本卡池的免费招募已完成，跳过尚未刷新的按钮')
                        break
                    row = {"pool":index,"confirmation": normalized(confirmation), "status": "submitted"}
                    offers.append(row)
                    self.report["draw_in_flight"] = True
                    self.tap(770,476)
                    self.finish_draw("DY_RecruitDetails")
                    row["status"] = "success_confirmed"
                    self.report["draw_in_flight"] = False
                    self.report["draws"] += 1
                    log("[免费招募] 已完成活动免费招募")
                else:
                    raise FlowError("活动免费招募未收敛")
            # Next card's blank margin; a fixed promotion below y=565 is excluded.
            if np.mean(self.image[285:345,42:49].min(axis=2) > 235) < .9:
                return
            self.tap(130,318)
            time.sleep(.5)
        raise FlowError("招募列表遍历未收敛")

    def recruit(self):
        self.recruit_events()
        self.recruit_daily()

    def submit_daily_draw(self):
        confirmation = self.text([479,270,327,94])
        verify_free_confirmation(confirmation)
        confirmation = normalized(confirmation)
        self.report.update(draw_in_flight=True, draw_stage="submitting",
                           draw_attempts={}, draw_submit_attempts=1)
        self.tap(770,476)
        last_submit = time.monotonic()
        deadline = last_submit + 12
        while time.monotonic() < deadline:
            self.snap()
            # Retry only while this same verified confirmation stays visible.
            # Any disappearance transfers ownership to result handling, even if
            # it is just a loading frame; never resubmit from an uncertain result.
            if not self.reco("DY_FreeConfirm"):
                return
            current = self.text([479,270,327,94])
            verify_free_confirmation(current)
            if normalized(current) != confirmation:
                raise FlowError("免费招募确认内容发生变化，停止提交")
            if time.monotonic() - last_submit < 3:
                time.sleep(.4)
                continue
            if self.report["draw_submit_attempts"] >= 3:
                break
            self.report["draw_submit_attempts"] += 1
            log(f'[免费招募] 免费确认框未关闭：第 {self.report["draw_submit_attempts"]}/3 次提交')
            self.tap(770,476)
            last_submit = time.monotonic()
        raise FlowError("免费招募确认框点击 3 次或等待超时后仍未关闭，停止提交")

    def recruit_daily(self):
        log('[免费招募] 正在检查每日免费招募及剩余次数')
        self.select_free_recruit()
        for _ in range(3):
            try:
                count = self.free_remaining()
            except ValueError:
                count = None
                record_warning(self.report,'[免费招募] 剩余次数无法读取，按免费按钮和确认页继续')
            if count is not None:
                log(f"[免费招募] 每日免费剩余 {count} 次")
            if count == 0:
                break
            if not self.hit_text([1176,652,77,39], "^免费$"):
                self.report["status"] = "free_draw_not_available"
                self.home()
                return
            self.tap(1188,657)
            self.wait("DY_FreeConfirm")
            self.submit_daily_draw()
            self.finish_draw()
            self.report["draw_in_flight"] = False
            self.report["draws"] += 1
            log('[免费招募] 本次招募已完成')
        self.report["status"] = "finished"
        self.home()


class DailyAction(CustomAction):
    operation = ""

    def run(self, context, argv):
        label = {'gifts':'领取主页礼物', 'missions':'领取任务奖励',
                 'exchange':'米歇尔贴纸交换', 'recruit':'每日免费招募'}[self.operation]
        log(f'[{label}] 开始执行')
        flow = DailyFlow(context)
        output = Path("debug/daily")
        output.mkdir(parents=True,exist_ok=True)
        try:
            getattr(flow,self.operation)()
            finish(label, flow.report)
            return True
        except Exception as exc:
            flow.report.update(status="error",error=str(exc))
            failure(label, exc, context)
            return False
        finally:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            if flow.report["status"] == "error" and flow.image is not None:
                from PIL import Image
                Image.fromarray(flow.image[:,:,::-1]).save(output/f"{self.operation}-{stamp}.png")
            (output/f"{self.operation}-{stamp}.json").write_text(json.dumps(flow.report,ensure_ascii=False,indent=2),encoding="utf-8")


class ClaimHomeGifts(DailyAction):
    operation = "gifts"


class ClaimHomeMissions(DailyAction):
    operation = "missions"


class ExchangeMichelle(DailyAction):
    operation = "exchange"


class DailyFreeRecruit(DailyAction):
    operation = "recruit"
