"""Chart-driven live task: selection, settings, item refill, playback and tours."""
from task_logging import log, finish, failure
from dataclasses import asdict
import json
import os
from pathlib import Path
from queue import Queue
import re
import secrets
import subprocess
import sys
from threading import Thread
import time
from types import SimpleNamespace

import numpy as np
from maa.custom_action import CustomAction

from auto_live import LiveFlow
from chart_policy import ChartOptions, ChartSelection, OPTION_DEFAULTS, OPTION_NODES, ONLINE_MODES
from chart_store import ChartStore
from costume_unlock import FlowError, normalized
from live_policy import DIFFICULTIES
from full_combo import ONLY_UNFC, ready_star_row
from playback_timer import resolve_native_logging_mode
from settlement import SettlementNavigator, SettlementPolicy, _frame_changed, _frame_thumbnail
from song_catalog import RECOGNITION_BY_ID


from song_navigation import title_key


class ChartLiveFlow(LiveFlow):
    def __init__(self, context, options, output):
        # Reuse navigation and UI primitives without built-in-auto quota policies.
        super().__init__(context,SimpleNamespace(mode='free' if options.mode=='free' else 'tour'))
        self.settings = options
        self.output = Path(output)
        self.output.mkdir(parents=True,exist_ok=True)
        self.store = ChartStore()
        self.report = {'status':'running','options':{k:v for k,v in asdict(options).items() if k not in ('fire','fever')},'rounds':[],
                       'completed_rounds':0,'refills':[]}
        self.selection = None

    def _ensure_frame_saver(self):
        queue = getattr(self, '_frame_save_queue', None)
        if queue is None:
            queue = Queue()
            self._frame_save_queue = queue
            def writer():
                from PIL import Image
                while True:
                    item = queue.get()
                    if item is None:
                        queue.task_done()
                        return
                    path, rgb = item
                    try:
                        Image.fromarray(rgb).save(path)
                    except Exception:
                        pass
                    finally:
                        queue.task_done()
            thread = Thread(target=writer, name='chart-frame-saver', daemon=True)
            thread.start()
            self._frame_save_thread = thread
        return queue

    def save_frame(self, name):
        rgb = self.image[:, :, ::-1].copy()
        self._ensure_frame_saver().put((self.output / name, rgb))

    def flush_saved_frames(self, timeout=5.0, *, close=False):
        queue = getattr(self, '_frame_save_queue', None)
        if queue is None:
            return
        deadline = time.monotonic() + timeout
        while queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        if close:
            thread = getattr(self, '_frame_save_thread', None)
            queue.put(None)
            if thread is not None and thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
            self._frame_save_queue = None
            self._frame_save_thread = None

    def choose_difficulty_exact(self, requested, centers=(714,826,939,1051,1185), y=540):
        if self.selected_difficulty(centers,y)!=requested:
            self.tap(centers[DIFFICULTIES.index(requested)],y)
            self.snap()
        if self.selected_difficulty(centers,y) != requested:
            raise FlowError(f'无法选择 {requested.upper()}；不自动替换为其他难度')

    def select_song(self, selection):
        log(f'[谱面演出] 正在选择 {selection.song["title"]} / {selection.difficulty.upper()}')
        level_filtered=self.find_song(selection.song,difficulty=selection.difficulty)
        if level_filtered and selection.difficulty!='expert':
            self.clear_song_level_filter(selection.song)
        self.choose_difficulty_exact(selection.difficulty)
        if not self.selected_song_matches(selection.song):
            raise FlowError('切换难度后选中歌曲发生变化')
        self.tap(1070,648)

    def fixed_selections(self):
        result=[]
        for i,difficulty in enumerate(self.settings.difficulties):
            text=self.text([30+413*i,345,385,37])
            matches=self.matching_songs(text,RECOGNITION_BY_ID.values())
            if len(matches)!=1:
                raise FlowError(f'课题巡演第 {i+1} 首无法唯一识别：{text}')
            result.append(ChartSelection.from_recognized(matches[0],difficulty))
            centers=tuple(x+413*i for x in (66,143,218,294,377))
            self.choose_difficulty_exact(difficulty,centers,415)
        return tuple(result)

    def prepare_round(self):
        log(f'[谱面演出] 准备第 {self.report["completed_rounds"]+1} 轮，正在读取谱面并选曲')
        self.navigate_menu()
        self.inherit_menu_fire()
        if self.settings.mode=='free':
            selections=self.settings.selections
            charts=[self.store.get(s) for s in selections]
            self.open_page('LV_FreeEntry','LV_SongPage')
            self.select_song(selections[0])
        else:
            self.open_page('LV_TourEntry','LV_TourHome')
            if self.settings.mode=='tour_fixed':
                self.open_page('CL_TourFixedEntry','CL_TourFixedSetup')
                selections=self.fixed_selections()
                charts=[self.store.get(s) for s in selections]
            else:
                selections=self.settings.selections
                charts=[self.store.get(s) for s in selections]
                self.open_page('LV_TourFree','LV_TourSetup')
                for i,selection in enumerate(selections):
                    self.wait('LV_TourSetup')
                    self.tap(324+412*i,256)
                    self.select_song(selection)
                self.wait('LV_TourSetup')
                for i,selection in enumerate(selections):
                    if not self.title_matches(self.text([30+413*i,348,385,36]),selection.song):
                        raise FlowError(f'自由巡演第 {i+1} 首选曲未确认')
            self.tap(1125,640)
        self.wait_ready()
        return selections,charts

    def read_integer(self, roi):
        text=normalized(self.text(roi))
        if not re.fullmatch(r'\d+',text):
            raise FlowError(f'无法确认数量：{text}')
        return int(text)

    def refill_items(self):
        """Bind each supported drink to its visible row, including after depletion."""
        kinds={'小型liveboost饮料':('小型',1),'liveboost饮料':('普通',10)}
        items=[]
        for hit in self.ocr([494,145,220,283]):
            kind=kinds.get(normalized(hit.text).lower())
            if kind is None:
                continue
            name,gain=kind
            # The title anchors the controls and inventory within the same card.
            # Empty cards may disappear, so neither drink has a fixed row.
            y=hit.box[1]+hit.box[3]//2+60
            if not 195<=y<=401:
                continue  # Do not operate a partly clipped card.
            if any(item['gain']==gain for item in items):
                raise FlowError(f'回复道具位置不唯一：{name}')
            inventory=normalized(self.text([406,y+13,86,35]))
            count=re.fullmatch(r'[xX×]?(\d+)',inventory)
            if not count:
                # At native 720p the detector can split "x1" and read only "+".
                # Read the inventory strip directly, without guessing a number.
                hits=self.ocr([406,y+20,83,22],only_rec=True)
                fallback=normalized(hits[0].text) if len(hits)==1 else ''
                count=re.fullmatch(r'[xX×]?(\d+)',fallback)
                if not count or hits[0].score<.9:
                    raise FlowError(f'无法确认{name}饮料库存：{inventory}')
            items.append({'item':name,'gain':gain,'inventory_before':int(count[1]),'y':y})
        return sorted(items,key=lambda item:item['gain'])

    def refill_fire(self, needed, *, fresh=True):
        # Only callers that have just observed the ready page can reuse its
        # balance; every actual refill step keeps its post-input capture.
        if fresh:
            self.snap()
        balance=self.fire_balance()
        if balance>=needed:
            return True
        if self.settings.shortage!='items':
            return False
        self.tap(1150,39)
        self.snap()
        item=self.hit_text([380,418,238,47],'^道具$')
        if not item:
            raise FlowError('未确认道具回复入口')
        self.tap_hit(item)
        self.snap()
        if not self.hit_text([376,75,260,44],'回复量选择'):
            raise FlowError('未打开道具数量页')
        before=self.read_integer([708,471,57,42])
        after=self.read_integer([820,471,69,42])
        if after!=before:
            raise FlowError('道具回复预览初始值不符')
        used=[]
        # Sort identified cards by preference, never by their visible row.
        items=sorted(self.refill_items(),key=lambda item:item['gain'],
                     reverse=self.settings.refill_priority=='large')
        for item in items:
            if after>=needed:
                break
            name,y,gain,available=(item[key] for key in ('item','y','gain','inventory_before'))
            count=min(available,max(0,(needed-after+gain-1)//gain))
            if not count:
                continue
            for _ in range(count):
                self.tap(766,y)
                after+=gain
            used.append({'item':name,'count':count,'gain':gain,'inventory_before':available})
        if after<needed:
            self.tap(506,602)
            return False
        self.snap()
        actual=self.read_integer([820,471,69,42])
        current=self.read_integer([708,471,57,42])
        if actual-current!=sum(item['count']*item['gain'] for item in used):
            raise FlowError('回复道具预览与所选数量不符')
        row={'before':current,'after':actual,'items':used,'status':'confirmation_pending'}
        self.report['refills'].append(row)
        self.tap(770,602)
        self.snap()
        if '将要回复LIVEBOOST' not in normalized(self.text([488,302,306,72])).upper():
            raise FlowError('未确认道具回复确认框，不提交')
        confirmation=self.hit_text([652,415,236,66],'^回复$')
        if not confirmation:
            raise FlowError('未找到道具回复确认按钮')
        row['status']='submitted'
        self.tap_hit(confirmation)  # single, explicitly enabled item consumption; no star path
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            self.snap()
            text=normalized(self.text([440,325,410,53]))
            if '已回复' in text:
                button=self.hit_text([520,415,239,69],'^关闭$')
                if not button:
                    raise FlowError('未找到回复结果关闭按钮')
                self.tap_hit(button)
                row.update(status='confirmed',result_text=text)
                return True
            self.pause(.5)
        raise FlowError('道具回复结果未确认，不重复提交')

    def verify_chart_start(self, index, selection, amount):
        self.wait_ready(index)
        # Long free-live titles extend beyond x=660; stop before the auto button.
        rect=[220,541,570,38] if self.settings.mode=='free' else [111,541,420,38]
        title=self.text(rect)
        if not self.title_matches(title,selection.song):
            raise FlowError(f'开演前歌曲与谱面不一致：识别到 {title!r}，预期 {selection.song["title"]!r}')
        if self.settings.mode=='free':
            if normalized(self.text([113,561,104,33])).lower()!=selection.difficulty:
                raise FlowError('开演前难度与谱面不一致')
        else:
            centers=tuple(x+413*(index-1) for x in (66,143,218,294,377))
            if self.selected_difficulty(centers,376)!=selection.difficulty:
                raise FlowError('巡演当前曲目难度未确认')
        if self.reco('LV_AutoOn'):
            self.tap(883,580)
            self.wait_ready(index)
        if not self.reco('LV_AutoOff'):
            raise FlowError('未确认游戏内置自动已关闭')
        before,after=self.fire_preview()
        balance=self.fire_balance()
        if before-after!=amount or balance<amount:
            raise FlowError('开演前火数预览不符')
        return balance

    def playback_start_mode(self):
        return 'online' if self.settings.mode in ONLINE_MODES else 'click'

    def _full_combo_sample(self, selection):
        stars = ready_star_row(self.image)
        if stars is not None:
            first, _ = stars
            rect = [220,541,570,38] if first == 317 else [111,541,420,38]
            if self.title_matches(self.text(rect), selection.song):
                return stars
        return None

    def read_full_combo_state(self, selection, *, fresh=True):
        # A fresh pair belongs to this song on every attempt; never carry FC
        # status across songs, difficulties, tour slots or room retries.
        previous = None
        reuse_current = not fresh and self.image is not None
        for attempt in range(4):
            if reuse_current:
                self.check_stop()
                reuse_current = False
            else:
                self.snap()
            stars = self._full_combo_sample(selection)
            if stars is not None and stars == previous:
                return stars[1][DIFFICULTIES.index(selection.difficulty)]
            previous = stars
            if attempt < 3:
                self.pause(.12)
        return 'unknown'

    def resolve_avoid_full_combo(self, selection, row):
        policy = self.settings.avoid_full_combo
        if policy != ONLY_UNFC:
            return policy  # Preserve the existing off/on paths without extra reads.
        state = self.read_full_combo_state(selection)
        avoid = state != 'full_combo'
        row['full_combo_check'] = {'song_id': selection.song_id,
            'difficulty': selection.difficulty, 'state': state, 'avoid_full_combo': avoid}
        reason = {'full_combo': '已 FC（红星或彩星），正常演奏',
                  'clear': '尚未 FC，保留避免 FC', 'unplayed': '尚未 FC，保留避免 FC',
                  'unknown': '星标未确认，保留避免 FC'}[state]
        log(f'[谱面演出] {selection.difficulty.upper()}：{reason}')
        return avoid

    def play_chart(self, index, selection, metadata, amount, row):
        preparation_started=time.perf_counter()
        timings=row['startup_timings_ms']={}
        log(f'[谱面演出] {selection.song["title"]} / {selection.difficulty.upper()}：正在准备演奏进程')
        online=self.settings.mode in ONLINE_MODES
        if not online:
            self.wait_ready(index)
        avoid_full_combo = self.settings.avoid_full_combo
        if avoid_full_combo == ONLY_UNFC:
            avoid_full_combo = self.resolve_avoid_full_combo(selection, row)
        start_mode=self.playback_start_mode()
        destination=self.output/(f'attempt{self.report["attempts"]}_playback' if online else
                                 f'round{self.report["completed_rounds"]+1}_song{index}')
        prewarmed=(self._take_prewarmed_worker(destination)
                   if online and hasattr(self,'_take_prewarmed_worker') else None)
        start_token='start'
        if prewarmed is not None:
            process=prewarmed['process']
            worker_log=prewarmed['log']
            start_token=prewarmed['attempt_id']
            job_payload={'chart':metadata,'jitter':self.settings.jitter,
                         'seed':secrets.randbits(32),'avoid_full_combo':avoid_full_combo,
                         'attempt_id':start_token}
            tmp_job=destination/'job.tmp'
            tmp_job.write_text(json.dumps(job_payload),encoding='utf8')
            os.replace(tmp_job,destination/'job.json')
            timings['prewarmed']=True
        else:
            destination.mkdir(exist_ok=True)
            for stale in ('armed','start','stop','standby_ready','job.json','job.tmp'):
                try:
                    (destination/stale).unlink()
                except FileNotFoundError:
                    pass
            config={'controller':self.controller.info,'chart':metadata,
                    'jitter':self.settings.jitter,'seed':secrets.randbits(32),
                    'avoid_full_combo':avoid_full_combo,
                    'start_mode':start_mode,
                    'native_logging':resolve_native_logging_mode(getattr(self.settings,'native_logging',None))}
            (destination/'config.json').write_text(json.dumps(config),encoding='utf8')
            worker_log=(destination/'worker.log').open('w',encoding='utf8')
            process=subprocess.Popen([sys.executable,'-X','utf8',str(Path(__file__).with_name('chart_worker.py')),
                                      str(destination/'config.json')],stdout=worker_log,stderr=subprocess.STDOUT,
                                      creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            timings['prewarmed']=False
        try:
            spawned_at=time.perf_counter()
            timings['before_worker_spawn']=(spawned_at-preparation_started)*1000
            deadline=time.monotonic()+60
            armed_file=destination/'armed'
            while not armed_file.exists():
                self.check_stop()
                if online:
                    self.monitor_online_worker(destination)
                if process.poll() is not None or time.monotonic()>deadline:
                    detail=''
                    try:
                        detail=json.loads((destination/'playback.json').read_text(encoding='utf8')).get('error','')
                    except (OSError,ValueError):
                        pass
                    raise FlowError(f'演奏进程准备失败{("："+detail) if detail else ""}，详见 {destination}/worker.log')
                self.pause(.025)
            if prewarmed is not None:
                armed_token=armed_file.read_text(encoding='utf8').strip()
                if armed_token!=start_token:
                    raise FlowError('预热演奏进程就绪令牌不匹配')
            ready_at=time.perf_counter()
            timings['wait_worker_ready']=(ready_at-spawned_at)*1000
            balance=self.verify_chart_start(index,selection,amount)
            # Every mode uses the same controls on the fresh final-check frame.
            self.disable_mv(fresh=False)
            if self.settings.avoid_full_combo == ONLY_UNFC and not avoid_full_combo:
                # The worker was compiled without an omission. If the page has
                # changed while preparing it, do not authorize those inputs.
                if self.read_full_combo_state(selection, fresh=not online) != 'full_combo':
                    raise FlowError('开演前已 FC 星标发生变化或无法确认，请重新启动任务')
            verified_at=time.perf_counter()
            timings['final_verification']=(verified_at-ready_at)*1000
            if online and hasattr(self,'mark_ready_submit_frame'):
                self.mark_ready_submit_frame(selection)
            if balance is not None:
                row['cp_before' if self.settings.mode=='challenge' else 'fire_before']=balance
            self.save_frame(f'ready_attempt{self.report["attempts"]}.png' if online else
                            f'ready_{self.report["completed_rounds"]+1}_{index}.png')
            self.check_stop()
            clock=getattr(self,'room_clock',None) if online else None
            if clock is not None:
                # The final checks and diagnostic capture must finish within the
                # matching budget. Grant the ready wait before authorizing input.
                clock.begin_ready_wait(time.monotonic())
            (destination/'start').write_text(start_token,encoding='utf8')
            row['status']='submitted'
            authorized_at=time.perf_counter()
            timings['save_and_authorize']=(authorized_at-verified_at)*1000
            timings['total_to_authorize']=(authorized_at-preparation_started)*1000
            log('[谱面演出] 已发送开演指令，等待谱面输入完成')
            if online:
                self.submit_online_ready(selection)
                timings['submit_online_ready']=(time.perf_counter()-authorized_at)*1000
                log(f'[联网演出] 准备耗时：进程 {timings.get("wait_worker_ready", 0):.0f}ms，'
                    f'复核 {timings.get("final_verification", 0):.0f}ms，'
                    f'授权 {timings.get("save_and_authorize", 0):.0f}ms，'
                    f'提交准备 {timings.get("submit_online_ready", 0):.0f}ms'
                    f'（预热={bool(timings.get("prewarmed"))}）')
            deadline=time.monotonic()+metadata['duration']+(270 if start_mode in ('online','online_click') else 90)
            next_progress=time.monotonic()+30
            while process.poll() is None:
                if time.monotonic()>=next_progress:
                    log('[谱面演出] 演奏进程仍在运行，等待谱面输入完成')
                    next_progress=time.monotonic()+30
                self.check_stop()
                if online:
                    self.monitor_online_worker(destination)
                else:
                    self.monitor_chart_worker(destination)
                if time.monotonic()>deadline:
                    raise FlowError('演奏进程超时')
                self.pause(.1)
            playback=json.loads((destination/'playback.json').read_text(encoding='utf8'))
            row['playback']=str(destination/'playback.json')
            if process.returncode!=0 or playback['status']!='input_complete':
                if online:
                    self.handle_online_playback_error(playback)
                raise FlowError(playback.get('error','演奏进程失败'))
            log('[谱面演出] 谱面输入已完成')
        finally:
            if process.poll() is None:
                (destination/'stop').write_text('stop')
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=5)
            worker_log.close()

    def monitor_chart_worker(self, destination):
        """Optional handling of mode-specific confirmations before notes start."""
        pass

    def result_modals(self):
        return self.dismiss_daily_reward()

    def await_chart_result(self, index, row):
        log(f'[谱面演出] 第 {index} 首输入结束，正在等待结果确认')
        deadline=time.monotonic()+90
        while time.monotonic()<deadline:
            self.pause(1)
            self.snap()
            if self.result_modals():
                continue
            if self.hit_text([190,200,350,90],'演出失败'):
                row['status']='game_failed'
                raise FlowError('演出失败，已停止；不会使用星石继续')
            if self.settings.mode in ('tour_free','tour_fixed') and index<3:
                if self.reco('LV_TourHeader') and self.tour_index()==index+1:
                    row['status']='next_song_ready'
                    return
            elif self.hit_text([680,314,170,160],'GREAT|GOOD|BAD|MISS'):
                button=self.hit_text([940,602,274,100],'^下一步$')
                if button:
                    self.save_frame(f'judgment_{self.report["completed_rounds"]+1}_{index}.png')
                    if self.settings.mode in ('free','challenge'):
                        row['status']='result_confirmed'
                        row['judgment_text']=self.text([680,270,250,211])
                    else:
                        # Tour result pages start with song 1 after all three inputs.
                        # Do not attribute that first page's judgments to song 3.
                        row['status']='tour_results_started'
                    self.tap_hit(button)
                    return
            elif self.reco('LV_TourSummary'):
                row['status']='tour_result_confirmed'
                self.save_frame(f'tour_result_{self.report["completed_rounds"]+1}.png')
                return
            elif self.reco('LV_Rewards') or self.hit_text([100,420,145,43],'演出报酬'):
                button=self.hit_text([940,602,274,100],'^下一步$')
                if button:
                    # A reward modal can cover the judgment page before it is
                    # observed. Rewards still prove this submitted live ended.
                    row['status']='result_confirmed'
                    row['result_evidence']='rewards_page'
                    self.save_frame(f'rewards_{self.report["completed_rounds"]+1}_{index}.png')
                    return
        raise FlowError('未确认演出结果，不重新开演')

    def settle_results(self):
        log('[谱面演出] 正在处理结算与奖励')
        state={'page':0,'last_saved_thumb':None}

        def handle_modals():
            if self.result_modals():
                return True
            if self.reco('LV_RankUp'):
                self.tap(640,526)
                return True
            if self.reco('LV_RewardModal') or self.reco('LV_RankReward'):
                self.tap(640,602)
                return True
            return False

        def on_frame():
            if self.hit_text([680,314,170,160],'GREAT|GOOD|BAD|MISS'):
                thumb=_frame_thumbnail(getattr(self,'image',None))
                if thumb is None or _frame_changed(state['last_saved_thumb'],thumb):
                    state['page']+=1
                    state['last_saved_thumb']=thumb
                    self.save_frame(f'result_{self.report["completed_rounds"]+1}_{state["page"]}.png')

        SettlementNavigator(self, SettlementPolicy(
            label='谱面演出',
            destinations=self.settlement_destination,
            handle_modals=handle_modals,
            on_frame=on_frame,
            timeout_s=180.0,
            timeout_message='未识别谱面演出结算页面，保留现场',
            fallback_wait_s=1.0,
        )).run()

    def settlement_destination(self):
        return any(self.reco(n) for n in ('CU_HomeBand','LV_Menu','LV_TourHome','LV_TourSetup','LV_SongPage'))

    def run(self):
        while self.settings.max_rounds is None or self.report['completed_rounds']<self.settings.max_rounds:
            selections,charts=self.prepare_round()
            if not self.refill_fire(self.settings.fire*len(selections), fresh=False):
                self.report['status']='insufficient_fire'
                self.navigate_menu()
                self.home()
                self.report['returned_home']=True
                return
            row={'songs':[],'status':'running'}
            self.report['rounds'].append(row)
            for index,(selection,(_,metadata)) in enumerate(zip(selections,charts),1):
                self.wait_ready(index)
                if not self.refill_fire(self.settings.fire, fresh=False):
                    self.report['status']='insufficient_fire'
                    return
                # play_chart refreshes readiness after any refill dialog has
                # closed, and again after the worker is armed. Do not add a
                # third capture between these two directly adjacent calls.
                song={'index':index,**asdict(selection),'fire':self.settings.fire}
                row['songs'].append(song)
                log(f'[Maa代打演出] 第 {self.report["completed_rounds"]+1} 轮 / 第 {index} 首：'
                      f'{selection.song["title"]} {selection.difficulty.upper()}')
                self.play_chart(index,selection,metadata,self.settings.fire,song)
                self.await_chart_result(index,song)
            self.settle_results()
            row['status']='finished'
            self.report['completed_rounds']+=1
            log(f'[谱面演出] 第 {self.report["completed_rounds"]} 轮结算完成')
        self.report['status']='max_rounds_reached'
        self.home()


class ChartLive(CustomAction):
    option_defaults = OPTION_DEFAULTS
    option_nodes = OPTION_NODES
    report_directory = 'chart_live'

    def create_flow(self, context, values, destination):
        options=ChartOptions.parse(values)
        if options.mode in ONLINE_MODES:
            from online_live import OnlineLiveFlow
            return OnlineLiveFlow(context,options,destination)
        if options.mode == 'challenge':
            from cp_live import CPLiveFlow
            return CPLiveFlow(context,options,destination)
        return ChartLiveFlow(context,options,destination)

    def run(self, context, argv):
        label = getattr(self, 'task_label', 'Maa代打演出')
        log(f'[{label}] 开始执行')
        destination=Path('debug')/self.report_directory/time.strftime('%Y%m%d-%H%M%S')
        destination.mkdir(parents=True,exist_ok=True)
        flow=None
        report={'status':'error'}
        try:
            values={}
            for key,node in self.option_nodes.items():
                data=context.get_node_data(node)
                values[key]=(data or {}).get('attach',{}).get('value',self.option_defaults[key])
            flow=self.create_flow(context,values,destination)
            report=flow.report
            flow.run()
            finish(label, flow.report)
            return True
        except Exception as exc:
            import traceback
            report.update(status='error',error=str(exc),
                          error_type=type(exc).__name__,traceback=traceback.format_exc())
            failure(label, exc, context)
            return False
        finally:
            if flow and hasattr(flow, 'stop_prewarmed_worker'):
                try:
                    flow.stop_prewarmed_worker()
                except Exception:
                    pass
            (destination/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
            if flow and flow.image is not None and report['status']=='error':
                try:
                    flow.snap()
                except Exception:
                    pass
                flow.save_frame('error.png')
            if flow and hasattr(flow, 'flush_saved_frames'):
                try:
                    flow.flush_saved_frames(close=True)
                except Exception:
                    pass
