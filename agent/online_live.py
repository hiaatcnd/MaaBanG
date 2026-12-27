"""Online live state machine. A room attempt is distinct from a completed song."""
from task_logging import log
from dataclasses import asdict
from concurrent.futures import Future, TimeoutError as FutureTimeout, CancelledError
import json
from pathlib import Path
from threading import Event, Thread
import re
import secrets
import subprocess
import sys
import time
import numpy as np

from chart_live import ChartLiveFlow
from chart_policy import COOP_ROOMS, COOP_ROOM_GROUPS, VERSUS_ROOMS, CURRENT_SONG
from costume_unlock import FlowError, normalized
from online_policy import (RoomClock, RoomInterrupted, retry_delay, final_song,
                           final_song_candidates, disambiguating_difficulty, final_selection)
from online_errors import has_modal_overlay, match_shared_ocr_node, room_error as recognize_room_error
from notifications import dialog_box
from playback_timer import resolve_native_logging_mode
from song_catalog import resolve_song
from chart_sync import stage_state
from full_combo import ONLY_UNFC, ready_star_row
from live_policy import DIFFICULTIES
from settlement import SettlementNavigator, SettlementPolicy


UNCONFIRMED_PAGE_TIMEOUT = 8.
SONG_LOADING_TIMEOUT = 15.
MATCHING_CANCEL_WAIT = 3.
RECOVERY_CLICK_WAIT = 3.
RECOVERY_CLICK_LIMIT = 3
FINAL_STAR_REUSE_SECONDS = 1.
READY_SUBMIT_REUSE_SECONDS = .5


class OnlineFatal(FlowError):
    """A confirmed fatal dialog must never trigger room recovery input."""


class OnlineLiveFlow(ChartLiveFlow):
    def __init__(self, context, options, output):
        super().__init__(context, options, output)
        # Single-song settings helpers are shared with free live, not tours.
        self.options.mode='free'
        self.report.update(attempts=0, retries=[], state='preparing')
        self.room_clock=None
        self.room_active=False
        self.left_entry=False
        self._last_worker_check=0.
        self.charts={}
        self.current_attempt=None
        self._last_foreground_check=0.
        self.entry_node={'coop':'OL_CoopEntry','team':'OL_TeamEntry','versus':'OL_VersusEntry'}[options.mode]
        self.home_node='OL_TeamHome' if options.mode=='team' else 'OL_RoomPage'
        self.difficulty_y=574 if options.mode=='team' else 594
        self.coop_song_submitted=False
        self._ready_submit_frame=None
        self._prewarmed_worker=None

    @property
    def chooses_song(self):
        return self.settings.mode=='coop' or (self.settings.mode=='versus' and self.settings.versus_room=='free')

    @property
    def requested_song(self):
        if self.settings.mode=='coop':
            return self.settings.coop_song
        return self.settings.versus_song if self.chooses_song else ''

    @property
    def online_label(self):
        return {'coop':'协力演出','team':'团队演出','versus':'竞演演出'}[self.settings.mode]

    def reco(self, name, **override):
        if name=='OL_FinalConfirm' and self.settings.mode in ('coop','versus'):
            name='OL_CoopFinalConfirm'
        return super().reco(name,**override)

    def ready_loading(self):
        return self.hit_text([865,595,415,115],'NOW LOADING')

    def loading_final_page(self):
        """Recognize the footer independently of the covered ready button."""
        if (self.settings.mode not in ('coop','versus') or
                getattr(self,'image',None) is None or not self.ready_loading()):
            return False
        labels=self.ocr([540,550,452,65],'EASY|NORMAL|HARD|EXPERT|SPECIAL')
        if not {'easy','normal','hard','expert'} <= {hit.text.strip().lower() for hit in labels}:
            return False
        # Song-list/loading/roulette pages do not have this complete footer.
        # Identity, selected difficulty and cost still get their normal checks.
        return bool(self.hit_text([110,580,130,35],r'^Lv[.．]?\s*\d+'))

    def is_final_page(self):
        return bool(self.reco('OL_FinalConfirm') or self.loading_final_page())

    def _is_effects_ready_page(self):
        if self.settings.mode in ('coop','versus'):
            return self.is_final_page()
        return super()._is_effects_ready_page()

    def state(self, value):
        if self.report['state']!=value:
            self.report['state']=value
            log(f'[{self.online_label}] {value}')
            if self.current_attempt is not None:
                self.current_attempt.setdefault('states',[]).append(value)

    def invalidate_frame_recognition(self):
        # An FC pair is evidence about this exact observation and room, not a
        # song-history cache. Capture attempts and every input end its lifetime.
        self._final_star_pair = None
        self._ready_submit_frame = None
        super().invalidate_frame_recognition()

    def _header_names(self):
        if getattr(self, 'settings', None) is not None and self.chooses_song:
            return (self.home_node, 'OL_CoopSongPage', 'OL_RandomSong')
        return (self.home_node, 'OL_RandomSong')

    def _match_header(self, target):
        return match_shared_ocr_node(getattr(self, 'ctx', None), self.reco,
                                     self._header_names(), target)

    def _check_room_error(self, *, force=False):
        if not force and not has_modal_overlay(getattr(self, 'image', None)):
            return
        error = self.room_error()
        if error:
            name, text = error
            if name == 'OL_Fatal':
                raise OnlineFatal('联网演出无法继续：' + text)
            raise RoomInterrupted(text)

    def mark_ready_submit_frame(self, selection):
        if getattr(self, 'image', None) is not None:
            self._ready_submit_frame = (self.image, selection, time.monotonic())
        else:
            self._ready_submit_frame = None

    def prewarm_online_worker(self):
        """Pre-start a standby chart_worker during matching/roulette wait."""
        if getattr(self, '_prewarmed_worker', None) is not None:
            return
        controller = getattr(self, 'controller', None)
        info = getattr(controller, 'info', None)
        if not isinstance(info, dict) or info.get('type') != 'adb' or getattr(self, 'output', None) is None:
            return
        attempts = self.report.get('attempts', 0)
        if attempts <= 0:
            return
        destination = self.output / f'attempt{attempts}_playback'
        if destination.exists():
            return
        destination.mkdir(parents=True, exist_ok=True)
        attempt_id = f'attempt-{attempts}-{secrets.token_hex(6)}'
        config = {
            'controller': info,
            'start_mode': self.playback_start_mode(),
            'native_logging': resolve_native_logging_mode(getattr(self.settings, 'native_logging', None)),
            'standby': True,
        }
        (destination / 'config.json').write_text(json.dumps(config), encoding='utf8')
        worker_log = (destination / 'worker.log').open('w', encoding='utf8')
        try:
            process = subprocess.Popen(
                [sys.executable, '-X', 'utf8', str(Path(__file__).with_name('chart_worker.py')),
                 str(destination / 'config.json')],
                stdout=worker_log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except Exception:
            worker_log.close()
            raise
        self._prewarmed_worker = {
            'destination': destination,
            'process': process,
            'log': worker_log,
            'attempt_id': attempt_id,
        }

    def stop_prewarmed_worker(self):
        worker = getattr(self, '_prewarmed_worker', None)
        if worker is None:
            return
        self._prewarmed_worker = None
        destination = worker['destination']
        process = worker['process']
        worker_log = worker['log']
        try:
            if process.poll() is None:
                (destination / 'stop').write_text('stop', encoding='utf8')
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=3)
        finally:
            worker_log.close()

    def _take_prewarmed_worker(self, destination):
        worker = getattr(self, '_prewarmed_worker', None)
        if worker is None:
            return None
        if worker['destination'] != destination or worker['process'].poll() is not None:
            self.stop_prewarmed_worker()
            return None
        self._prewarmed_worker = None
        return worker

    def snap(self):
        image=super().snap()
        if self.room_active:
            self.guard_room()
        else:
            # Settlement and recovery may need the disconnect classification
            # next. Share compatible OCR; custom checks keep their original timing.
            fatal=self.room_error(fatal_only=True)
            if fatal:
                raise OnlineFatal('联网演出无法继续：'+fatal[1])
        return image

    def save_error_frame(self,name):
        # The worker owns playback screenshots. Refresh once after it stops;
        # diagnostics must not reclassify or replace the original failure.
        try:
            super().snap()
            self.save_frame(name)
            self.flush_saved_frames()
        except Exception as exc:
            self.current_attempt['error_frame_error']=str(exc)

    def check_foreground(self):
        if time.monotonic()-self._last_foreground_check>1:
            self._last_foreground_check=time.monotonic()
            foreground=self.foreground_package()
            if foreground and foreground!='com.bilibili.star.bili':
                raise RoomInterrupted('游戏已切到后台')

    def guard_room(self):
        self.check_foreground()
        self._check_room_error()
        if self.reco('CU_HomeBand') or self.reco('LV_Menu'):
            raise RoomInterrupted('已返回主界面或演出菜单')
        entry=bool(self._match_header(self.home_node))
        if entry and self.left_entry:
            raise RoomInterrupted('已返回联网演出入口')
        if not entry:
            self.left_entry=True
        if self.room_clock and self.room_clock.expired(time.monotonic()):
            raise RoomInterrupted(self.room_clock.timeout_reason)

    def room_error(self, *, fatal_only=False):
        return recognize_room_error(self.ctx,self.reco,fatal_only=fatal_only)

    def room_disconnected(self):
        """Reuse this frame's error OCR, with fatal errors taking precedence."""
        error=self.room_error()
        if error and error[0]=='OL_Fatal':
            raise OnlineFatal('联网演出无法继续：'+error[1])
        return error is not None

    def foreground_package(self):
        info=self.controller.info
        flags=getattr(subprocess,'CREATE_NO_WINDOW',0)
        pattern=r'(?:topResumedActivity|mResumedActivity).*?\bu\d+\s+([^/\s]+)/'
        # Filter on-device first so ADB only returns ~100 bytes instead of full dumpsys.
        result=subprocess.run([info['adb_path'],'-s',info['adb_serial'],'shell',
                               'dumpsys activity activities | grep -E "topResumedActivity|mResumedActivity"'],
                              capture_output=True,timeout=3,encoding='utf-8',errors='replace',
                              creationflags=flags)
        match=re.search(pattern,result.stdout) if result.returncode==0 else None
        if match:
            return match[1]
        result=subprocess.run([info['adb_path'],'-s',info['adb_serial'],'shell','dumpsys','activity','activities'],
                              capture_output=True,timeout=3,encoding='utf-8',errors='replace',
                              creationflags=flags)
        match=re.search(pattern,result.stdout)
        return match[1] if result.returncode==0 and match else None

    def resume_game(self):
        # Allow the server to observe loss of focus before resuming the game.
        self.pause(3)
        self.invalidate_frame_recognition()
        if not self.controller.post_start_app('com.bilibili.star.bili').wait().succeeded:
            raise FlowError('无法返回游戏')
        self.pause(2)

    def background_room(self):
        self.invalidate_frame_recognition()
        self.controller.post_key_down(3).wait()
        self.controller.post_key_up(3).wait()
        self.resume_game()

    def quick_tap(self,x,y):
        self.check_stop()
        self.invalidate_frame_recognition()
        if not self.controller.post_click(int(x),int(y)).wait().succeeded:
            raise FlowError('联网页面点击失败')
        self.pause(.15)

    def quick_swipe(self,x,y1,y2):
        self.check_stop()
        self.invalidate_frame_recognition()
        if not self.controller.post_swipe(x,y1,x,y2,400).wait().succeeded:
            raise FlowError('协力选曲滑动失败')
        self.pause(.2)

    def dismiss_talk(self):
        for node in ('LV_TalkSkipConfirm','LV_TalkSkip','LV_TalkMenu'):
            if self.reco(node):
                if node=='LV_TalkSkipConfirm':
                    self.tap(770,448)
                else:
                    self.click(node)
                return True
        return False

    def result_modals(self):
        if (self.hit_text([165,50,430,55],'^每日演出报酬$') and
                self.hit_text([160,110,400,50],'^请选择道具')):
            raise FlowError('请先在游戏中选择每日演出报酬，再启动演出任务')
        if self.hit_text([450,280,390,120],'没有达到.*基准|活动点数为0'):
            button=self.hit_text([510,480,260,100],'^关闭$')
            if button:
                self.tap_hit(button)
                return True
        return super().result_modals()

    def navigate_menu(self):
        for _ in range(12):
            self.snap()
            if self.dismiss_talk() or self.result_modals():
                continue
            if self.reco(self.home_node):
                self.back()
                continue
            return super().navigate_menu()
        raise FlowError('返回演出菜单未收敛')

    def prepare_settings(self):
        if not self.requested_song or self.requested_song==CURRENT_SONG:
            return
        self.state('检查选曲')
        self.navigate_menu()
        self.open_page('LV_FreeEntry','LV_SongPage')
        if self.requested_song:
            # Check that the song is unlocked before entering a timed room.
            # Song-picking rooms keep their own selection and filter state.
            requested=resolve_song(self.requested_song)
            self.find_song(requested)
            self.save_frame('coop_song_prepared.png')
        self.navigate_menu()

    def selected_coop_room(self):
        lines=sorted(self.ocr([550,225,200,100]),key=lambda hit:(hit.box[1],hit.box[0]))
        title=normalized(''.join(hit.text for hit in lines))
        matches=[key for key,label in COOP_ROOMS.items() if title==label]
        if len(matches)!=1:
            raise FlowError('无法确认当前选中的协力房间：'+title)
        return matches[0]

    def choose_coop_room(self):
        self.wait('OL_RoomPage')
        group=self.settings.coop_room_group
        label=COOP_ROOM_GROUPS[group]
        button=self.hit_text([955,145,245,55],'^'+label+'$')
        if not button:
            raise FlowError('当前没有所选协力房间类别：'+label)
        self.tap_hit(button)
        self.wait('OL_RoomPage')
        x=983 if group=='normal' else 1105
        if (self.image[160:168,x:x+8].min(2)>235).mean()<.9:
            raise FlowError('未确认协力房间类别：'+label)
        keys=list(COOP_ROOMS)
        for _ in range(len(keys)):
            current=self.selected_coop_room()
            if current==self.settings.coop_room:
                break
            self.tap(975 if keys.index(current)<keys.index(self.settings.coop_room) else 300,330)
            self.wait('OL_RoomPage')
        else:
            raise FlowError('未能选择指定协力房间')
        minimum,power=self._read_coop_room_powers()
        if power<minimum:
            raise FlowError(f'{COOP_ROOMS[current]}需要综合能力{minimum}，当前{power}')
        self.report['coop_room_verified']={'type':current,'group':group,'power':power,'minimum':minimum}
        self.save_frame('coop_room_selected.png')

    def _read_coop_room_powers(self,timeout=4):
        """Read required and current band power on the room page, retrying brief UI settle."""
        deadline=time.monotonic()+timeout
        required=''
        power_text=''
        minimum=None
        while True:
            required=normalized(self.text([550,385,190,70]))
            if required=='无':
                minimum=0
            elif required.isdigit():
                minimum=int(required)
            else:
                minimum=None
            if minimum is not None:
                power_text=normalized(self.text([195,145,135,40]))
                if power_text.isdigit():
                    return minimum,int(power_text)
            if time.monotonic()>=deadline:
                if minimum is None:
                    raise FlowError('无法确认协力房间所需综合能力：'+required)
                raise FlowError('无法确认当前综合能力：'+power_text)
            self.pause(.25)
            self.snap()
            if not self.reco('OL_RoomPage'):
                raise FlowError('协力房间页面已离开，无法确认综合能力')

    def selected_versus_room(self):
        title=normalized(self.text([510,210,290,110]))
        matches=[key for key,label in VERSUS_ROOMS.items() if label in title]
        if len(matches)!=1:
            raise FlowError('无法确认当前选中的竞演房间：'+title)
        return matches[0]

    def choose_versus_room(self):
        self.wait('OL_RoomPage')
        self.require_clear_notification_overlay()
        group=self.settings.versus_room_group
        label=COOP_ROOM_GROUPS[group]
        button=self.hit_text([955,145,245,55],'^'+label+'$')
        if not button:
            raise FlowError('当前没有所选竞演房间类别：'+label)
        self.tap_hit(button)
        self.wait('OL_RoomPage')
        x=button.box[0]+button.box[2]//2
        if (self.image[156:160,x-5:x+5].min(2)>235).mean()<.9:
            raise FlowError('未确认竞演房间类别：'+label)
        requested=self.settings.versus_room
        current=self.selected_versus_room()
        if current!=requested:
            card=self.hit_text([215,210,1030,120],'^'+VERSUS_ROOMS[requested]+'$')
            if not card:
                raise FlowError('当前没有所选竞演房间：'+VERSUS_ROOMS[requested])
            self.tap_hit(card)
            self.wait('OL_RoomPage')
            if self.selected_versus_room()!=requested:
                raise FlowError('竞演房间切换未确认')
        self.report['versus_room_verified']={'type':requested,'group':group}
        self.save_frame('versus_room_selected.png')

    def submit_coop_song(self):
        if self.coop_song_submitted:
            return True
        if self.ready_loading():
            return False
        # The page title can precede both the list and the loading indicator.
        # This common button must be visible before either selection path runs.
        button=self.hit_text([685,605,200,80],'^不指定歌曲$')
        if not button:
            return False
        self.state('提交选曲')
        self.save_frame('coop_song_page.png')
        if self.requested_song:
            song=None
            if self.requested_song!=CURRENT_SONG:
                song=resolve_song(self.requested_song)
                # Check the current song before changing the room's saved filters.
                self.find_song(song,max_steps=8,forward_first=True,quick=True)
            # Current-song mode submits the game's selection without scrolling
            # or list-title OCR. Playback still verifies the final room song.
            if not self.reco('OL_CoopSongPage') or (song is not None and not self.selected_song_matches(song)):
                raise FlowError('联网提交前未确认所选歌曲')
            button=self.hit_text([950,605,250,80],'^确定$')
            if not button or not self.pink(self.image[625:638,980:995]):
                raise FlowError('联网选歌确认按钮不可用')
            self.save_frame('coop_song_submission.png')
        self.tap_hit(button)
        self.coop_song_submitted=True
        self.current_attempt['submitted_song']=self.requested_song or None
        return True

    def configure_menu_fire(self):
        self.inherit_menu_fire()
        if not self.refill_fire(self.settings.fire):
            self.report['status']='insufficient_fire'
            return False
        return True

    def join_room(self):
        self.stop_prewarmed_worker()
        self.navigate_menu()
        if not self.configure_menu_fire():
            return False
        self.open_page(self.entry_node,self.home_node)
        if self.settings.mode=='coop':
            self.choose_coop_room()
        elif self.settings.mode=='versus':
            self.choose_versus_room()
        self.report['attempts']+=1
        self.current_attempt={'attempt':self.report['attempts'],'status':'matching',
                              'songs':[],'fire_before_matching':self.fire_balance()}
        self.report['rounds'].append(self.current_attempt)
        self.state('匹配房间')
        self.room_clock=RoomClock(time.monotonic())
        self.coop_song_submitted=False
        self.tap(1050,648)
        self.room_active=True
        self.left_entry=False
        return True

    def await_final(self):
        unknown_since=None
        song_loading_since=None
        loading_since=None
        seen_random_song=False
        waiting_frame_saved=False
        loops=0
        await_started=time.perf_counter()
        while True:
            loops+=1
            self.snap()
            if self.is_final_page():
                if self.requested_song and not self.coop_song_submitted:
                    raise FlowError('联网选曲已结束，未确认提交指定歌曲')
                if self.current_attempt is not None:
                    self.current_attempt.setdefault('prep_timings_ms',{}).update(
                        await_final=(time.perf_counter()-await_started)*1000,
                        await_final_loops=loops)
                self.state('确认最终歌曲和难度')
                return
            song_page = (self.chooses_song and not seen_random_song
                         and bool(self._match_header('OL_CoopSongPage')))
            if self.settings.mode in ('coop','versus'):
                # "选择中" behind the overlay also matches OL_Matching. It
                # must not reset the deadline for an unconfirmed loading page.
                # While waiting for a recognized song-selection page to finish
                # loading before submission, song_loading_since owns the wait.
                if not (song_page and not self.coop_song_submitted) and self.ready_loading():
                    now=time.monotonic()
                    if loading_since is None:
                        loading_since=now
                    if now-loading_since>=UNCONFIRMED_PAGE_TIMEOUT:
                        raise RoomInterrupted(f'加载遮挡页面超过{int(UNCONFIRMED_PAGE_TIMEOUT)}秒，无法确认开演信息，退出房间')
                else:
                    loading_since=None
            matching_phase = not self.coop_song_submitted and not seen_random_song
            if matching_phase and self.settings.mode in ('coop','versus') and self.hit_text([450,300,400,100],'以[2-5]人开始演出'):
                button=self.hit_text([650,415,250,90],'^开始$')
                if button:
                    self.tap_hit(button)
                    unknown_since=None
                    waiting_frame_saved=False
                    continue
            if song_page:
                if self.submit_coop_song():
                    song_loading_since=None
                    self.prewarm_online_worker()
                else:
                    now=time.monotonic()
                    if song_loading_since is None:
                        song_loading_since=now
                        self.state('等待选曲页面加载')
                        self.save_frame('coop_song_loading.png')
                    if now-song_loading_since>=SONG_LOADING_TIMEOUT:
                        raise RoomInterrupted(f'联网选曲页面{int(SONG_LOADING_TIMEOUT)}秒未加载出操作按钮，退出房间')
                unknown_since=None
                waiting_frame_saved=False
                self.pause(.25)
                continue
            if matching_phase and self.settings.mode in ('coop','versus') and time.monotonic()-self.room_clock.entered>15:
                start=self.hit_text([920,610,275,70],'^立即开始$|^立刻开始$')
                if start and self.pink(self.image[625:638,960:980]):
                    self.tap_hit(start)
                    unknown_since=None
                    waiting_frame_saved=False
                    continue
            if self._match_header('OL_RandomSong'):
                seen_random_song=True
                self.prewarm_online_worker()
                self.state('随机选曲')
                unknown_since=None
                waiting_frame_saved=False
            elif (not seen_random_song and self.reco('OL_Matching')) or self._match_header(self.home_node):
                unknown_since=None
                waiting_frame_saved=False
            else:
                if self.room_active:
                    self._check_room_error(force=True)
                now=time.monotonic()
                if unknown_since is None:
                    unknown_since=now
                if self.settings.mode in ('coop','versus'):
                    if not waiting_frame_saved:
                        self.save_frame('coop_waiting.png')
                        waiting_frame_saved=True
                    if now-unknown_since>=UNCONFIRMED_PAGE_TIMEOUT:
                        raise RoomInterrupted(f'联网房间页面{int(UNCONFIRMED_PAGE_TIMEOUT)}秒无法识别，退出房间')
                elif now-unknown_since>30:
                    raise FlowError('联网房间出现未知页面超过30秒')
            self.pause(.25)

    def _read_final_level(self):
        match=re.search(r'(?:lv\.?)?\s*(\d{1,2})\b',self.text([108,578,95,34]),re.I)
        return int(match.group(1)) if match else None

    def _resolve_ambiguous_final_song(self,title,expected_id=None):
        candidates=final_song_candidates(title)
        if len(candidates)<=1:
            return None,False
        labels=self.ocr([540,550,452,65],'EASY|NORMAL|HARD|EXPERT|SPECIAL')
        centers={hit.text.strip().lower():hit.box[0]+hit.box[2]//2 for hit in labels}
        special_visible=('special' in centers) if centers else None
        current_diff=next((d for d,x in centers.items() if self.difficulty_selected(x)),None)
        level=self._read_final_level()
        try:
            return final_song(title,difficulty=current_diff,level=level,special_visible=special_visible),False
        except ValueError:
            pass
        if expected_id is not None:
            matched=next((s for s in candidates if s['id']==expected_id),None)
            if matched is not None:
                expected_level=(matched.get('difficulties',{}).get(current_diff,{}).get('level')
                                if current_diff else None)
                if expected_level is None or level is None or level==expected_level:
                    return matched,False
            return None,False
        probe=disambiguating_difficulty(candidates,current_diff)
        if not probe or probe not in centers:
            return None,False
        self.quick_tap(centers[probe],self.difficulty_y)
        self.snap()
        if not self.is_final_page():
            raise FlowError('最终确认页面已离开，停止读取旧页面歌曲')
        if not self.difficulty_selected(centers[probe]):
            return None,False
        probe_title=self.text([110,538,454,41])
        probe_level=self._read_final_level()
        try:
            resolved=final_song(probe_title,difficulty=probe,level=probe_level,special_visible=special_visible)
        except ValueError:
            return None,False
        if resolved['id'] not in {s['id'] for s in candidates}:
            return None,False
        return resolved,True

    def read_final_song(self,expected_id=None,*,fresh=True):
        # The header appears before the title finishes its entrance animation.
        deadline=time.monotonic()+5
        previous=None
        previous_stars=None
        self._final_star_pair=None
        collect_stars=getattr(self.settings,'avoid_full_combo',False)==ONLY_UNFC
        error='最终歌曲尚未显示完整'
        reuse_current=not fresh and getattr(self,'image',None) is not None
        while time.monotonic()<deadline:
            if reuse_current:
                # await_final just confirmed this frame without sending input.
                # It is only the first sample, never both stability samples.
                self.check_stop()
                reuse_current=False
            else:
                self.snap()
            if not self.is_final_page():
                raise FlowError('最终确认页面已离开，停止读取旧页面歌曲')
            title=self.text([110,538,454,41])
            probed=False
            try:
                song=final_song(title)
            except ValueError as exc:
                resolved,probed=self._resolve_ambiguous_final_song(title,expected_id=expected_id)
                if resolved is None:
                    previous=None
                    previous_stars=None
                    error=str(exc)
                    self.pause(.2)
                    continue
                song=resolved
            stars=ready_star_row(self.image) if collect_stars else None
            # An already confirmed song needs one fresh matching read;
            # initial discovery and a different title still need stability
            # (probed disambiguation already confirmed title + level on two frames).
            if probed or song['id']==expected_id or previous==song['id']:
                if previous==song['id'] and stars is not None and stars==previous_stars:
                    self._final_star_pair=(self.image,song['id'],stars,
                        getattr(self,'current_attempt',None),time.monotonic())
                return song
            previous=song['id']
            previous_stars=stars
            self.pause(.2)
        raise FlowError(error)

    def _full_combo_sample(self,selection):
        # Share the final identity/selected-difficulty reads on this exact frame.
        # In particular, effects changes must not leave an old page exemption.
        if not self.is_final_page():
            return None
        stars=ready_star_row(self.image)
        if stars is None:
            return None
        title=self.text([110,538,454,41])
        labels=None
        try:
            song=final_song(title)
        except ValueError:
            labels=self.ocr([540,550,452,65],'EASY|NORMAL|HARD|EXPERT|SPECIAL')
            target=next((hit for hit in labels if hit.text.strip().lower()==selection.difficulty),None)
            if target is None or not self.difficulty_selected(target.box[0]+target.box[2]//2):
                return None
            special_visible=any(hit.text.strip().lower()=='special' for hit in labels)
            level=self._read_final_level()
            try:
                song=final_song(title,difficulty=selection.difficulty,level=level,special_visible=special_visible)
            except ValueError:
                return None
        if song['id']!=selection.song_id:
            return None
        if labels is None:
            labels=self.ocr([540,550,452,65],'EASY|NORMAL|HARD|EXPERT|SPECIAL')
            target=next((hit for hit in labels if hit.text.strip().lower()==selection.difficulty),None)
            if target is None or not self.difficulty_selected(target.box[0]+target.box[2]//2):
                return None
        return stars

    def read_full_combo_state(self,selection,*,fresh=True):
        self.check_stop()
        pair=getattr(self,'_final_star_pair',None)
        self._final_star_pair=None  # Only the immediate initial decision may consume it.
        if fresh and pair is not None:
            frame,song_id,stars,attempt,confirmed_at=pair
            age=time.monotonic()-confirmed_at
            if (frame is self.image and song_id==selection.song_id and
                    attempt is getattr(self,'current_attempt',None) and
                    self.selection==selection and 0<=age<=FINAL_STAR_REUSE_SECONDS):
                return stars[1][DIFFICULTIES.index(selection.difficulty)]
        # Downloads that captured again, effects/difficulty input, changed rooms
        # or expired evidence retain the complete independent-sample fallback.
        return super().read_full_combo_state(selection,fresh=fresh)

    def difficulty_selected(self,x):
        area=self.image[self.difficulty_y-20:self.difficulty_y+12,x-15:x+15].astype(float)
        return (area.max(2)-area.min(2)>75).mean()>=.25

    def read_final_selection(self,*,fresh=True):
        song=self.read_final_song(fresh=fresh)
        labels=self.ocr([540,550,452,65],'EASY|NORMAL|HARD|EXPERT|SPECIAL')
        centers={hit.text.strip().lower():hit.box[0]+hit.box[2]//2 for hit in labels}
        special='special' in centers
        selection=final_selection(song,self.settings.difficulties[0],special)
        if selection.difficulty not in centers:
            raise FlowError('未找到目标难度按钮：'+selection.difficulty)
        x=centers[selection.difficulty]
        if not self.difficulty_selected(x):
            self.quick_tap(x,self.difficulty_y)
            self.snap()
            if not self.is_final_page():
                raise FlowError('未能在倒计时内确认难度')
            if not self.difficulty_selected(x):
                raise FlowError('联网难度未选中：'+selection.difficulty)
        self.selection=selection
        return selection

    def prepare_final_chart(self,selection):
        """Fetch only the confirmed chart without blocking room/stop monitoring."""
        self.state('读取最终歌曲谱面（缺失时下载）')
        deadline=time.monotonic()+12
        cancelled=Event()
        future=Future()
        def check_download():
            if cancelled.is_set():
                raise CancelledError('谱面准备已取消')
            if time.monotonic()>=deadline:
                raise TimeoutError('最终歌曲谱面准备超过12秒')
        def download():
            try:
                loaded_at=time.perf_counter()
                chart,metadata=self.store.get(selection,check_download,timeout=3)
                future.set_result((chart,{**metadata,'load_seconds':time.perf_counter()-loaded_at}))
            except Exception as exc:
                future.set_exception(exc)
        # A stalled network read must never hold the game UI or room recovery.
        # The worker has no controller access and checks cancellation before saving.
        worker=Thread(target=download,name='final-song-chart',daemon=True)
        try:
            # Cache validation usually takes milliseconds. No input is sent
            # until verify_chart_start rechecks the current page after setup.
            self.check_stop()
            worker.start()
            while True:
                self.check_stop()
                if time.monotonic()>=deadline:
                    raise FlowError('最终歌曲谱面准备超过12秒，退出房间')
                try:
                    _,metadata=future.result(timeout=.05)
                except FutureTimeout:
                    if future.done():
                        error=future.exception()
                        if error is not None:
                            raise FlowError(f'最终歌曲谱面准备失败：{error}') from error
                        continue
                    # Keep room monitoring while a download really is pending.
                    self.snap()
                    if not self.is_final_page():
                        raise FlowError('谱面准备期间最终确认页面已离开，停止开演')
                    continue
                except Exception as exc:
                    raise FlowError(f'最终歌曲谱面准备失败：{exc}') from exc
                self.check_stop()
                if time.monotonic()>=deadline:
                    raise FlowError('最终歌曲谱面准备超过12秒，退出房间')
                self.charts[(selection.song_id,selection.difficulty)]=metadata
                self.report['cached_charts']=len(self.charts)
                return metadata
        finally:
            cancelled.set()

    def verify_chart_start(self,index,selection,amount):
        for attempt in range(2):
            # Every reread must still belong to the same room/song/difficulty.
            self.verify_final_selection(selection)
            try:
                before,after=self.fire_preview()
                if self.settings.mode in ('coop','versus'):
                    balance=before
                else:
                    balance=self.fire_balance()
                if before-after!=amount or balance<amount:
                    raise FlowError(f'联网开演火数预览不符：预览 {before} → {after}，'
                                    f'顶部 {balance}，要求消耗 {amount}')
                return before
            except FlowError:
                if attempt==1:
                    raise
                self.pause(.25)

    def verify_final_selection(self,selection):
        if self.read_final_song(expected_id=selection.song_id)['id']!=selection.song_id:
            raise FlowError('联网最终歌曲发生变化')
        labels=self.ocr([540,550,452,65],'EASY|NORMAL|HARD|EXPERT|SPECIAL')
        target=next((h for h in labels if h.text.strip().lower()==selection.difficulty),None)
        if target is None:
            raise FlowError('开演前联网难度按钮消失')
        x=target.box[0]+target.box[2]//2
        if not self.difficulty_selected(x):
            raise FlowError('开演前联网难度发生变化')

    def submit_online_ready(self,selection):
        # play_chart has verified song/difficulty/cost and authorized the worker.
        # This is a new wait phase, not evidence that the song has started.
        self.check_stop()
        reuse=getattr(self,'_ready_submit_frame',None)
        self._ready_submit_frame=None
        clock=getattr(self,'room_clock',None)
        if clock is not None:
            clock.begin_ready_wait(time.monotonic())
            if (clock.ready_at is not None and self.current_attempt is not None
                    and 'ready_wait_started_seconds' not in self.current_attempt):
                self.current_attempt['ready_wait_started_seconds']=clock.ready_at-clock.entered
                log('[联网演出] 开演前核验完成，开始独立等待队友准备（最多3分钟）')
        reused=False
        if reuse is not None:
            frame,verified_selection,verified_at=reuse
            age=time.monotonic()-verified_at
            if (frame is getattr(self,'image',None) and verified_selection==selection
                    and 0<=age<=READY_SUBMIT_REUSE_SECONDS):
                reused=True
        if not reused:
            self.snap()
        final=self.reco('OL_FinalConfirm')
        if not final:
            # play_chart has already reverified identity/difficulty/cost and
            # authorized its observer. Never click an overlay or a stage; let
            # that worker catch the room's automatic start instead.
            if self.settings.mode in ('coop','versus') and (
                    self.loading_final_page() or
                    (self.image is not None and stage_state(self.image) is not None)):
                self.state('等待联网自动开演')
                return
            raise FlowError('准备提交前联网确认页面已离开')
        # Coop final confirmation already recognizes this exact ready button.
        ready=final if self.settings.mode in ('coop','versus') else self.hit_text([1010,580,225,105],'^准备完毕[！!]?$')
        if not ready:
            raise FlowError('未找到联网准备完毕按钮')
        self.quick_tap(ready.box[0]+ready.box[2]//2,ready.box[1]+ready.box[3]//2)
        self.state('等待联网开演')

    def monitor_online_worker(self,destination):
        if (destination/'stage_started').exists():
            self.room_clock.started=True
            self.state('谱面代打中')
        if time.monotonic()-self._last_worker_check>=.5:
            self._last_worker_check=time.monotonic()
            if not (destination/'armed').exists() or (destination/'observer_ready').exists():
                # Setup cannot send input, and gets a fresh final check before
                # authorization. During playback the observer owns visual checks.
                self.check_foreground()
                if self.room_clock and self.room_clock.expired(time.monotonic()):
                    raise RoomInterrupted(self.room_clock.timeout_reason)
            else:
                self.snap()

    def handle_online_playback_error(self,playback):
        if playback.get('fatal'):
            raise OnlineFatal(playback.get('observer_error','联网演出无法继续'))
        if playback.get('interrupted'):
            raise RoomInterrupted(playback.get('observer_error','联网演出中断'))
        self.snap()  # A confirmed room exit is retryable; sync/input errors are not.

    def count_result(self,row):
        if not row.get('counted'):
            row['counted']=True
            self.report['completed_rounds']+=1

    def settle_online(self,row):
        self.state('结算')
        state={'confirmed':bool(row.get('counted')),'group_saved':False,'group_seen':False}

        def guard_frame():
            if state['confirmed'] and self.room_disconnected():
                self.recover_room()
                return True
            return False

        def handle_modals():
            if self.result_modals():
                return True
            for node,point in [('LV_RankUp',(640,526)),('LV_RewardModal',(640,602)),
                               ('LV_RankReward',(640,602))]:
                if self.reco(node):
                    self.tap(*point)
                    return True
            return False

        def on_frame():
            if not state['confirmed'] and self.hit_text([680,275,220,220],'GREAT|GOOD|BAD|MISS'):
                self.save_frame(f'judgment_attempt{self.report["attempts"]}.png')
                row['judgment_text']=self.text([680,270,490,220])
                row['status']='result_confirmed'
                state['confirmed']=True
                self.count_result(row)
                self.room_active=False
            if self.settings.mode in ('coop','versus') and not state['group_saved'] and self.reco('OL_CoopGroupResult'):
                state['group_seen']=True
                self.save_frame(f'group_result_attempt{self.report["attempts"]}.png')
                state['group_saved']=True

        def destinations():
            return bool(self.reco(self.home_node) or self.reco('LV_Menu') or self.reco('CU_HomeBand'))

        def after_footer_click():
            if state['confirmed']:
                self.room_active=False

        SettlementNavigator(self, SettlementPolicy(
            label=self.online_label,
            destinations=destinations,
            guard_frame=guard_frame,
            handle_modals=handle_modals,
            handle_talk=self.dismiss_talk,
            on_frame=on_frame,
            can_finish=lambda: state['confirmed'],
            allow_back_now=lambda: (state['confirmed'] or state['group_seen']) and not self.ready_loading() and not destinations(),
            after_footer_click=after_footer_click,
            footer_roi=(940,600,290,105),
            unknown_dialog_grace_s=3.0,
            require_clear_before_destination=False,
            fallback_wait_s=0.4,
            timeout_s=180.0,
            timeout_message='联网演出结算超时，保留现场',
            dialog_box_fn=dialog_box,
            clock=time.monotonic,
        )).run()

    def matching_cancel_button(self, box):
        """Only cancel an identified matchmaking dialog, never its background."""
        x,y,w,h=box
        hits=self.ocr([x+12,y+8,w-24,h-16])
        hits=[hit for hit in hits if x+12 <= hit.box[0] and
              hit.box[0]+hit.box[2] <= x+w-12 and y+8 <= hit.box[1] and
              hit.box[1]+hit.box[3] <= y+h-8]
        title_end=y+min(100,h*.2)
        titles=[hit for hit in hits if hit.box[1] < title_end]
        body=[hit for hit in hits if title_end <= hit.box[1] < y+h-115]
        footer=[hit for hit in hits if hit.box[1] >= y+h-115]
        if (not any(re.fullmatch('匹配中',normalized(hit.text)) for hit in titles) or
                not any(re.fullmatch(r'正在寻找(?:房间|对手)[。.]?',normalized(hit.text))
                        for hit in body) or
                any(re.search('消耗|购买|招募|兑换|是否|重试|恢复',hit.text) for hit in hits) or
                len(footer)!=1 or normalized(footer[0].text)!='取消'):
            return None
        return footer[0]

    def recovery_dialog_button(self,box,action):
        """Bind exit controls to the current foreground panel, never its background."""
        if box is None:
            return None
        x,y,w,h=box
        hits=[hit for hit in self.ocr([x+12,y+8,w-24,h-16])
              if x+12<=hit.box[0] and y+8<=hit.box[1]
              and hit.box[0]+hit.box[2]<=x+w-12 and hit.box[1]+hit.box[3]<=y+h-8]
        text=' '.join(normalized(hit.text) for hit in hits)
        # A normal pause panel may offer resume beside interrupt. Exempt only
        # that exact footer label; spending/resume prompts in the body stay blocked.
        guarded_text=' '.join(normalized(hit.text) for hit in hits
                              if not (action=='pause' and hit.box[1]>y+h*.55
                                      and normalized(hit.text) in ('继续','继续演出','恢复演出')))
        if re.search('购买|消耗|花费|招募|兑换|恢复|继续演出|选择|支付|充值',guarded_text):
            return None
        titles=[normalized(hit.text) for hit in hits if hit.box[1]<y+min(115,h*.3)]
        if action=='pause':
            if titles!=['暂停']:
                return None
            pattern='中断'
        else:
            if (not any(re.search('中断|退出|离开|解散|确认|提示',title) for title in titles)
                    or not re.search('要退出房间|要离开房间|解散.*房间|退出此房间|退出私人房间|'
                                     '即将退出.*房间|确定.*退出|中断.*演出返回主页',text)):
                return None
            pattern='确定|确认|退出|解散|返回主页|中断'
        buttons=[hit for hit in hits if hit.box[1]>y+h*.55
                 and re.fullmatch(pattern,normalized(hit.text))]
        return buttons[0] if len(buttons)==1 else None

    def recovery_pause_button(self):
        """Locate the enabled pink pause bars and pale button on a fresh stage."""
        if not isinstance(self.image,np.ndarray) or self.image.shape!=(720,1280,3):
            return None
        blue,green,red=self.image[10:90,1200:1280].astype(np.int16).transpose(2,0,1)
        pink=(red>180)&(green<140)&(blue>50)&(blue<220)&(red>green+80)
        columns=np.flatnonzero(pink.sum(axis=0)>=18)
        groups=np.split(columns,np.flatnonzero(np.diff(columns)>1)+1)
        if len(groups)!=2 or any(not 4<=len(group)<=14 for group in groups):
            return None
        if not 3<=groups[1][0]-groups[0][-1]-1<=16:
            return None
        rows=np.flatnonzero(pink[:,columns].mean(axis=1)>.85)
        if not 20<=len(rows)<=42 or rows[-1]-rows[0]+1!=len(rows):
            return None
        x,y=1200+int(columns[0])-12,10+int(rows[0])-14
        w,h=int(columns[-1]-columns[0])+25,len(rows)+28
        if x<1200 or y<10 or x+w>1280 or y+h>90:
            return None
        if float(np.mean(self.image[y:y+h,x:x+w].min(axis=2)>200))<.5:
            return None
        return (x,y,w,h)

    def recover_room(self):
        self.stop_prewarmed_worker()
        self.room_active=False
        self.selection=None
        self.room_clock=None
        self.state('退出并重新匹配')
        foreground=self.foreground_package()
        backgrounded=False
        back_attempted=False
        if foreground and foreground!='com.bilibili.star.bili':
            self.resume_game()
            backgrounded=True
        # Only navigate from recognized pages/dialogs; never send stale ready taps.
        recovery_started=time.monotonic()
        deadline=recovery_started+30
        connection_clicks=0
        matching_clicks=0
        matching_clicked_at=None
        matching_target=None
        navigation_target=None
        navigation_clicks={}
        navigation_clicked_at={}

        def navigate(action, target):
            nonlocal navigation_target
            navigation_target=(action,tuple(target))
            stable=(previous_navigation_target is not None
                    and previous_navigation_target[0]==action
                    and all(abs(a-b)<=4 for a,b in zip(target,previous_navigation_target[1])))
            now=time.monotonic()
            if (not stable or now-navigation_clicked_at.get(action,float('-inf'))<RECOVERY_CLICK_WAIT):
                return
            count=navigation_clicks.get(action,0)
            if count>=RECOVERY_CLICK_LIMIT:
                raise FlowError(f'{action}点击3次后仍未确认页面变化，保留现场')
            self.check_stop()
            if self.foreground_package()!='com.bilibili.star.bili':
                raise FlowError('退出恢复时游戏不在前台，停止点击并保留现场')
            reason=('已确认当前按钮，执行退出恢复' if count==0 else
                    f'等待后同一按钮仍存在，第 {count}/2 次补点')
            log(f'[联网演出] {action}：{reason}',level='warn')
            x,y,w,h=target
            self.tap(x+w//2,y+h//2)
            navigation_clicks[action]=count+1
            navigation_clicked_at[action]=time.monotonic()
            navigation_target=None
            if self.current_attempt is not None:
                self.current_attempt.setdefault('recovery_clicks',[]).append(
                    dict(action=action,attempt=count+1,reason=reason,box=list(target)))

        while time.monotonic()<deadline:
            self.check_stop()
            self.snap()
            previous_navigation_target=navigation_target
            navigation_target=None
            box=dialog_box(self.image)
            # Modal text takes precedence over a still-visible background header.
            if self.reco('OL_LeaveConfirm'):
                button=self.recovery_dialog_button(box,'leave')
                if button:
                    navigate('确认退出',button.box)
                self.pause(.25)
                continue
            if self.room_disconnected():
                if box is not None:
                    # Leave a failed room rather than resubmitting its request.
                    # Read the whole footer: the left Cancel label can be clipped
                    # by the old centered ROI and misread as an affirmative button.
                    x,y,w,h=box
                    hits=self.ocr([x+12,y+h-115,w-24,105])
                    footer=[hit for hit in hits if
                            x+12 <= hit.box[0] and hit.box[0]+hit.box[2] <= x+w-12 and
                            y+h-115 <= hit.box[1] and hit.box[1]+hit.box[3] <= y+h-10]
                    cancel=[hit for hit in footer if hit.text.strip()=='取消']
                    retry=[hit for hit in footer if hit.text.strip()=='重试']
                    interrupt=[hit for hit in footer if hit.text.strip()=='中断']
                    resume=[hit for hit in footer if hit.text.strip()=='继续']
                    button=None
                    if (len(cancel)==len(retry)==1 and len(footer)==2 and
                            cancel[0].box[0]+cancel[0].box[2] < retry[0].box[0]):
                        button=cancel[0]
                    elif (len(interrupt)==len(resume)==1 and len(footer)==2 and
                            interrupt[0].box[0]+interrupt[0].box[2] < resume[0].box[0]):
                        button=interrupt[0]
                    elif len(footer)==1 and footer[0].text.strip() in (
                            '中断','确定','确认','关闭','OK','返回标题'):
                        button=footer[0]
                    if button is not None:
                        if connection_clicks>=3:
                            raise FlowError('连接错误弹窗操作后未消失，保留现场')
                        reason=('已确认连接错误弹窗按钮，执行退出恢复' if connection_clicks==0 else
                                f'等待后连接错误弹窗仍存在，第 {connection_clicks}/2 次补点')
                        log(f'[联网演出] 关闭连接错误弹窗（{button.text.strip()}）：{reason}',level='warn')
                        self.tap_hit(button)
                        connection_clicks+=1
                        continue
                    self.pause(.5)
                    continue
                interrupt=self.hit_text([380,400,260,100],'^中断$')
                if interrupt:
                    self.tap_hit(interrupt)
                    continue
                button=self.hit_text([350,390,580,230],'^确定$|^确认$|^关闭$|^OK$|^返回标题$')
                if button:
                    self.tap_hit(button)
                    continue
                # An unhandled disconnect must not succeed via its background.
                self.pause(.5)
                continue
            interrupt=self.recovery_dialog_button(box,'pause')
            if interrupt is not None:
                navigate('中断演出',interrupt.box)
                self.pause(.25)
                continue
            if box is not None:
                cancel=self.matching_cancel_button(box)
                if cancel is not None:
                    target=tuple(box)+tuple(cancel.box)
                    stable=(matching_target is not None and
                            all(abs(a-b)<=4 for a,b in zip(target,matching_target)))
                    matching_target=target
                    # Observe a fresh, stable target and allow delayed cancellation
                    # to finish before considering another click on this dialog.
                    if (stable and (matching_clicked_at is None or
                            time.monotonic()-matching_clicked_at>=MATCHING_CANCEL_WAIT)):
                        if matching_clicks>=3:
                            raise FlowError('匹配取消点击3次后弹窗仍未消失，保留现场')
                        reason=('匹配超时，取消当前匹配' if matching_clicks==0 else
                                f'等待后同一匹配弹窗仍存在，第 {matching_clicks}/2 次补点取消')
                        log(f'[联网演出] {reason}',level='warn')
                        self.tap_hit(cancel)
                        matching_clicks+=1
                        matching_clicked_at=time.monotonic()
                        matching_target=None
                        if self.current_attempt is not None:
                            self.current_attempt['matching_cancel_clicks']=matching_clicks
                    self.pause(.25)
                    continue
                matching_target=None
                # Unknown choices remain owned by their task. Neither background
                # headers nor Back/focus-loss prove that this overlay is gone.
                self.pause(.5)
                continue
            matching_target=None
            cancel=self.hit_text([490,470,300,110],'^取消$')
            if cancel:
                self.tap_hit(cancel)
                continue
            if self.reco('CU_HomeBand') or self.reco('LV_Menu'):
                return
            if self.reco(self.home_node):
                self.back()
                continue
            if self.image is not None and stage_state(self.image) is not None:
                # The stopped worker cannot resume. Wait for the loading cover
                # to clear, then open Pause and verify its menu on a fresh frame.
                # Never spend a pause attempt on the disabled waiting screen or
                # fall through to focus loss while a delayed menu is opening.
                covered=bool(self.reco('OL_WaitingMembers') or self.reco('OL_Loading')
                             or self.ready_loading())
                target=None if covered else self.recovery_pause_button()
                if target is not None:
                    navigate('打开暂停菜单',target)
                self.pause(.25)
                continue
            waiting=any(self.reco(node) for node in
                        ('OL_Matching','OL_FinalConfirm','OL_Loading','OL_WaitingMembers',
                         'OL_CoopSongPage','OL_RandomSong'))
            if not waiting and self.settings.mode in ('coop','versus'):
                waiting=bool(self.ready_loading())
            if waiting and back_attempted and not backgrounded:
                self.background_room()
                backgrounded=True
                continue
            if self.reco('CU_Back'):
                self.back()
                back_attempted=True
                continue
            if not backgrounded and waiting:
                self.background_room()
                backgrounded=True
                continue
            if (self.settings.mode in ('coop','versus') and not backgrounded and
                    self.current_attempt is not None and
                    time.monotonic()-recovery_started>=3):
                # We joined this room, but cannot trust any game coordinates.
                # Use the existing focus-loss exit once, then confirm the exit.
                self.background_room()
                backgrounded=True
                continue
            self.pause(.5)
        raise FlowError('无法确认退出房间的安全入口，保留现场')

    def run(self):
        self.report['cached_charts']=0
        self.prepare_settings()
        failures=0
        try:
            while self.settings.max_rounds is None or self.report['completed_rounds']<self.settings.max_rounds:
                if not self.join_room():
                    self.home()
                    return
                try:
                    self.await_final()
                    selection_started=time.perf_counter()
                    selection=self.read_final_selection(fresh=False)
                    selection_ms=(time.perf_counter()-selection_started)*1000
                    song={**asdict(selection),'requested_difficulty':self.settings.difficulties[0],
                          'fire':self.settings.fire,
                          'prep_timings_ms':{'read_final_selection':selection_ms}}
                    self.current_attempt['songs'].append(song)
                    self.save_frame(f'final_attempt{self.report["attempts"]}.png')
                    started=time.monotonic()
                    metadata=self.prepare_final_chart(selection)
                    prepare_seconds=time.monotonic()-started
                    song['chart']={**metadata,'prepare_seconds':prepare_seconds}
                    song['prep_timings_ms']['prepare_final_chart']=prepare_seconds*1000
                    self.play_chart(1,selection,metadata,self.settings.fire,song)
                    self.settle_online(song)
                    self.current_attempt['status']='finished'
                    self.count_result(song)
                    log(f'[联网演出] 结果已确认，累计完成 {self.report["completed_rounds"]} 轮')
                    failures=0
                    self.room_active=False
                    self.home()
                    self.current_attempt=None
                except RoomInterrupted as exc:
                    self.stop_prewarmed_worker()
                    self.room_active=False
                    self.current_attempt.update(status='interrupted',reason=str(exc),
                        room_elapsed_seconds=time.monotonic()-self.room_clock.entered if self.room_clock else None)
                    self.save_error_frame(f'interrupted_attempt{self.report["attempts"]}.png')
                    failures+=1
                    delay=retry_delay(failures)
                    self.report['retries'].append({'attempt':self.report['attempts'],'reason':str(exc),'delay':delay})
                    log(f'[联网演出] 房间中断：{exc}；第 {failures} 次重试，退出后等待 {delay} 秒', level='warn')
                    self.recover_room()
                    self.pause(delay)
                except (FlowError,ValueError) as exc:
                    self.stop_prewarmed_worker()
                    self.current_attempt.update(status='failed',reason=str(exc))
                    # A failed final confirmation must not leave a timed room to auto-start.
                    self.save_error_frame(f'failed_attempt{self.report["attempts"]}.png')
                    if self.room_active and not self.ctx.tasker.stopping and not isinstance(exc,OnlineFatal):
                        try:
                            self.recover_room()
                        except Exception as recovery_error:
                            self.current_attempt['recovery_error']=str(recovery_error)
                    raise
            self.report['status']='max_rounds_reached'
            self.state('完成')
        finally:
            self.stop_prewarmed_worker()
            self.flush_saved_frames()
