"""Local low-latency playback worker. The UI Agent authorizes exactly one start."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from dataclasses import asdict

# Embedded Python can pin sys.path to a different installed app via its _pth
# file. A worker must load the modules beside the script it was asked to run.
sys.path.insert(0,str(Path(__file__).resolve().parent))

from chart_policy import JITTER_PROFILES
from chart_timing import compile_chart, first_anchor, GestureRecovery
from online_errors import room_error
from playback_controller import playback_options
from playback_diagnostics import finalize_playback, timed_touch
from playback_timer import (
    HighResolutionTimer,
    StopSignal,
    configure_worker_native_logging,
    inspect_native_log_file,
    resolve_native_logging_mode,
    summarize_event_timings,
    wait_until,
)


def start_authorized_stage(controller, mode):
    if mode == 'online':
        return
    if mode not in ('click','online_click'):
        raise ValueError('未知开演方式')
    if not controller.post_click(1130,616).wait().succeeded:
        raise RuntimeError('开演输入未确认，不重试')


def check_overlay(tasker):
    # This recognition-only action needs no default 200 ms action delays.
    completed=tasker.post_task('ChartWorkerOverlayCheck',{
        'ChartWorkerOverlayCheck':{'action':'Custom','custom_action':'ChartWorkerOverlayCheck',
                                   'pre_delay':0,'post_delay':0}}).wait()
    if not completed.succeeded:
        raise RuntimeError('演出弹窗检查失败，停止触控')
    return completed


def capture_observer_frame(observer, online):
    if observer.post_screencap().wait().succeeded:
        return observer.cached_image
    if online:
        raise RuntimeError('联网演出监视截图失败，停止触控')
    return None


def prime_phase_recovery(recovery, trace):
    """Reuse only completed captures from this stall, with a fresh final frame."""
    eligible = []
    for row in trace:
        capture = row['capture_ms'] / 1000
        stamp = row['time']
        if (row['positions'] is not None and 0 <= capture < .040 and
                stamp-capture/2 >= recovery.evidence_since and
                stamp+capture/2 <= recovery.started):
            eligible.append(row)
    for index, row in enumerate(eligible):
        # Accumulate the entire batch before deciding. If it ends too early,
        # the observer must supply a new frame before any phase is accepted.
        recovery.observe_positions(row['time'], row['positions'],
                                   evaluate=index == len(eligible)-1,
                                   received_at=recovery.started)
    return len(eligible)


def initialize_playback_backend(controllers, resource, bundle, connection_records=None,
                                *, native_logging_mode='file'):
    """Overlap independent queues, validating every backend before arming."""
    resource_job=resource.post_bundle(bundle)
    pending=[]
    for role,controller in zip(('touch','observer'),controllers):
        controller.set_screenshot_target_short_side(720)
        record={'role':role,'queued_unix':time.time()}
        if connection_records is not None:
            connection_records.append(record)
        connection=controller.post_connection()
        record['job_id']=getattr(connection,'job_id',None)
        # Each controller preserves its own order: capture follows connection.
        capture=controller.post_screencap()
        pending.append((controller,connection,capture,record))
    for controller,connection,capture,record in pending:
        record['connected']=bool(connection.wait().succeeded)
        record['completion_observed_unix']=time.time()
        if not record['connected'] or not capture.wait().succeeded:
            hint = ('（当前已关闭演奏原生文件日志，如需底层连接详情可设置 '
                    'MAABANG_WORKER_NATIVE_LOG=file 后复现）'
                    if native_logging_mode == 'off' else '')
            raise RuntimeError('演奏控制器连接或增强截图失败，请检查当前设备的截图增强和多点触控支持' + hint)
        if controller.cached_image.shape != (720,1280,3):
            raise RuntimeError('演奏画面比例必须为 16:9')
    if not resource_job.wait().succeeded:
        raise RuntimeError('演出弹窗识别资源加载失败')


def has_bright_dialog(frame):
    """Fast check for BanG Dream's bright central modal dialog box."""
    import numpy as np
    return bool(np.mean(np.all(frame[260:385,350:930]>220,axis=2))>.65)


def needs_pre_stage_overlay_check(frame, elapsed, since_last_check, *,
                                  initial_grace_s=1.5, periodic_interval_s=2.0):
    """Gate pre-stage OCR so cold-start DirectML does not contend with Ready tap.

    Centered bright disconnect/fatal dialogs still run immediately (throttled
    to 0.5s). Normal non-dialog frames wait out the short ready-click window
    and then run periodic exit/overlay checks while waiting for teammates.
    """
    if has_bright_dialog(frame):
        return since_last_check >= .5
    if elapsed < initial_grace_s:
        return False
    return since_last_check >= periodic_interval_s


def has_live_pause_button(frame):
    """Detect the top-right live HUD pause icon (intact through holds/skills/fever)."""
    import numpy as np
    roi = frame[22:80,1210:1268]
    blue, green, red = (roi[:,:,i].astype(np.int16) for i in range(3))
    pink = (red > 145) & (red - green > 60) & (red - blue > 30)
    neutral = (np.abs(red - green) < 25) & (np.abs(green - blue) < 25) & (red > 135)
    inner = pink[13:46,16:42]
    return bool(inner[:,:11].mean() > .40 and inner[:,15:].mean() > .40
                and inner[:,11:15].mean() < .08 and neutral.mean() > .40)


def needs_overlay_check(frame, online, *, observer_ready, recovering, stage=None):
    """Gate heavy OCR on modal brightness, initial online handoff, or lost stage."""
    bright = has_bright_dialog(frame)
    if bright:
        return True, True
    if recovering:
        return False, False
    if online and not observer_ready:
        return True, False
    if online:
        if has_live_pause_button(frame):
            return False, False
        if stage is None:
            from chart_sync import stage_state
            stage = stage_state(frame)
        if stage is None:
            return True, False
    return False, False


def _online_exit_node(context, recognize):
    """Check non-stage exit pages, merging identical-ROI OCR header checks."""
    for node in ('CU_HomeBand','LV_Menu'):
        if recognize(node):
            return node
    ocr_nodes=('OL_RoomPage','OL_TeamHome')
    data=[context.get_node_data(name) for name in ocr_nodes]
    if all(node and node.get('enabled',True) and not node.get('inverse',False)
           and node.get('recognition',{}).get('type')=='OCR' for node in data):
        params=[node['recognition']['param'] for node in data]
        shared=[{k:v for k,v in p.items() if k!='expected'} for p in params]
        patterns=[p.get('expected') if isinstance(p.get('expected'),list)
                  else ([p['expected']] if p.get('expected') else [])
                  for p in params]
        if shared[0]==shared[1] and params[0].get('index',0)==0 and all(patterns):
            result=recognize(ocr_nodes[0],expected=patterns[0]+patterns[1])
            if result:
                hits=getattr(result,'filtered_results',None) or []
                for name,group in zip(ocr_nodes,patterns):
                    if any(re.search(pattern,str(hit.text)) for hit in hits for pattern in group):
                        return name
                return ocr_nodes[0]
            return None
    for node in ocr_nodes:
        if recognize(node):
            return node
    return None


def check_playback_overlay(context, frame, report, observer_failed, online, *, check_pause=True):
    """Check one captured frame and stop input on fatal, exit or pause dialogs."""
    def recognize(name, **override):
        result=context.run_recognition(name,frame,{name:override} if override else {})
        return result if result and result.hit else None

    waiting_members=False
    if online:
        error=room_error(context,recognize)
        if error:
            name,text=error
            if name=='OL_Fatal':
                report['fatal']=True
                report['observer_error']='联网演出无法继续：'+text
            else:
                report['interrupted']=True
                report['observer_error']='联网房间退出：'+text
            observer_failed.set()
            return False
        exit_node=_online_exit_node(context,recognize)
        if exit_node:
            report['observer_error']='联网房间退出：'+exit_node
            report['interrupted']=True
            observer_failed.set()
            return False
        # Only the first-note loop consumes this flag; playback never uses it.
        if report['status']=='preparing':
            waiting_members=bool(recognize('OL_WaitingMembers'))
    if check_pause and recognize('ChartWorkerOverlay',recognition='OCR',roi=[190,180,910,230],
                                 expected=(['^暂停$','中断演出返回主页'] if online else
                                           ['演出失败','^暂停$','中断演出返回主页'])):
        report['observer_error']='检测到暂停或演出失败，停止触控'
        observer_failed.set()
    return waiting_members


def play(config_path):
    startup_started=time.perf_counter()
    from maa.controller import AdbController, CustomController
    from maa.custom_action import CustomAction
    from maa.resource import Resource
    from maa.tasker import Tasker
    from maa.library import Library
    from maa.define import LoggingLevelEnum, MaaAdbScreencapMethodEnum, MaaAdbInputMethodEnum
    from chart_sync import (FirstNoteLock, locate_note_y, stage_state,
                            ChartPhaseTracker, PhaseReacquirer, SlewedClock)
    import chart_sync
    import numpy as np

    config_path = Path(config_path)
    cfg = json.loads(config_path.read_text(encoding='utf8'))
    online = cfg.get('start_mode') in ('online','online_click')
    output = config_path.parent
    report = {'status':'preparing','events':[], 'phase_updates':[], 'startup_timings_ms':{}}
    report['implementation']={name:{'path':str(path),
        'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
        for name,path in (('worker',Path(__file__).resolve()),
                          ('chart_sync',Path(chart_sync.__file__).resolve()))}
    active = set()
    observer_stop = threading.Event()
    observer_start = threading.Event()
    observer_failed = threading.Event()
    stop_signal = StopSignal(output/'stop', observer_failed,
                             clock=lambda: time.perf_counter(), poll_interval_s=0.025)
    thread = None
    controller = None
    stage_confirmed = False
    lock = None
    first_note_lock_frame = None
    last_start_frame = None
    start_trace = []
    phase_trace = []
    logging_mode = 'file'

    def stopped(allow_io=True):
        reason = stop_signal.reason(allow_io=allow_io)
        if reason == 'stop':
            raise RuntimeError('任务已停止')
        if reason == 'observer':
            raise RuntimeError(report.get('observer_error','演出画面丢失'))

    try:
        standby = bool(cfg.get('standby'))
        logging_mode = resolve_native_logging_mode(cfg.get('native_logging'))
        logging_info = configure_worker_native_logging(
            output, logging_mode, tasker_cls=Tasker, logging_level_cls=LoggingLevelEnum)
        report['backend'] = dict(logging_info)

        avoid_full_combo = False

        def load_chart_job(job_cfg):
            nonlocal avoid_full_combo
            raw = Path(job_cfg['chart']['path']).read_bytes()
            if hashlib.sha256(raw).hexdigest() != job_cfg['chart']['sha256']:
                raise ValueError('开演前谱面校验失败')
            loaded_chart = json.loads(raw)
            jitter, position = JITTER_PROFILES[job_cfg['jitter']]
            avoid_full_combo = job_cfg.get('avoid_full_combo', False)
            compile_started = time.perf_counter()
            compiled_events = compile_chart(
                loaded_chart, seed=job_cfg['seed'], jitter_ms=jitter,
                position_jitter=position, avoid_full_combo=avoid_full_combo)
            loaded_anchor = first_anchor(loaded_chart, online=online)
            report['startup_timings_ms']['chart_compile'] = (time.perf_counter() - compile_started) * 1000
            report.update(
                seed=job_cfg['seed'], jitter_ms=jitter, position_jitter=position,
                avoid_full_combo=avoid_full_combo,
                chart=job_cfg['chart'], anchor=list(loaded_anchor),
                jitter_distribution='truncated_normal', jitter_sigma_divisor=3)
            return loaded_chart, compiled_events, loaded_anchor

        chart = events = None
        anchor_time = lane = color = None
        if not standby:
            chart, events, (anchor_time, lane, color) = load_chart_job(cfg)
        options = playback_options(cfg['controller'])
        extras = options.config.get('extras') if isinstance(options.config, dict) else None
        enabled_extras = sorted(name for name, value in (extras or {}).items()
                                if isinstance(value, dict) and value.get('enable') is True)
        report['backend'].update({
            'allowed_input_methods':options.input_methods,
            'input_source':options.input_source,
            'configured_input_methods':options.configured_input_methods,
            'discovered_input_methods':options.discovered_input_methods,
            'enabled_extras':enabled_extras,
            'active_backend':None,'selection_evidence':'not_exposed_by_framework',
            'runtime_fallback':False,'pid':os.getpid(),
            'framework_version':Library.version(),
            'framework_library':str(Library.framework_libpath),
            'toolkit_library':str(Library.toolkit_libpath),
            'connections':[]})
        controller = AdbController(options.adb_path,options.address,
                                   screencap_methods=MaaAdbScreencapMethodEnum.EmulatorExtras,
                                   input_methods=options.input_methods,config=options.config)
        observer = AdbController(options.adb_path,options.address,
                                 screencap_methods=MaaAdbScreencapMethodEnum.EmulatorExtras,
                                 input_methods=MaaAdbInputMethodEnum.AdbShell,config=options.config)
        # Only recognize actual interruption dialogs. Skill effects can recolor the
        # judgment line for several seconds and must not be treated as a lost stage.
        resource=Resource()
        root=Path(__file__).resolve().parent.parent
        bundle=root/'resource' if (root/'resource').is_dir() else root/'assets/resource'
        backend_started=time.perf_counter()
        try:
            initialize_playback_backend((controller,observer),resource,bundle,
                                        report['backend']['connections'],
                                        native_logging_mode=logging_mode)
        finally:
            report['startup_timings_ms']['controllers_and_resource']=(time.perf_counter()-backend_started)*1000
        popup_frame=None
        popup_bright=None
        waiting_members=False
        class OverlayFrameController(CustomController):
            # Serve the already-captured observer frame to PipelineTask::run so
            # overlay checks never trigger a redundant emulator screencap.
            def connect(self):
                return True
            def request_uuid(self):
                return 'chart-worker-overlay'
            def screencap(self):
                return popup_frame if popup_frame is not None else np.zeros((720,1280,3),dtype=np.uint8)
        class CheckOverlay(CustomAction):
            def run(self,context,argv):
                nonlocal waiting_members
                waiting_members=check_playback_overlay(
                    context,popup_frame,report,observer_failed,online,
                    check_pause=popup_bright is not False)
                return True
        resource.register_custom_action('ChartWorkerOverlayCheck',CheckOverlay())
        popup_controller=OverlayFrameController()
        if not popup_controller.post_connection().wait().succeeded:
            raise RuntimeError('演出弹窗检查控制器初始化失败')
        popup_tasker=Tasker();popup_tasker.bind(resource,popup_controller)
        lock = FirstNoteLock(travel_scale=.245)
        tracker = ChartPhaseTracker(chart) if chart is not None else None
        clock = SlewedClock()
        stage_seen = origin = initial_health = None
        phase_guard = threading.Lock()
        phase_recovery = None
        phase_reset_at = 0.

        def record_observer_frame(frame, before, after):
            stamp = (before+after)/2
            positions = ([(lane,locate_note_y(frame,lane)) for lane in range(7)]
                         if after-before < .040 else None)
            with phase_guard:
                # A capture already in flight when the origin changes
                # cannot contribute to the new phase history.
                if before >= phase_reset_at:
                    phase_trace.append({'time':stamp-origin,
                        'capture_ms':(after-before)*1000, 'positions':positions,
                        'recovering':phase_recovery is not None})
                    del phase_trace[:-64]
                    if positions is not None:
                        if phase_recovery is not None:
                            phase_recovery.observe_positions(stamp-origin,positions,
                                received_at=time.perf_counter()-origin)
                        else:
                            estimate = tracker.observe_positions(stamp-origin,positions,clock.value)
                            if estimate and clock.update(estimate['correction']):
                                report['phase_updates'].append({**estimate,
                                    'observed_at':stamp-origin,
                                    'clock_ms':clock.value*1000})

        def observe():
            nonlocal popup_frame, popup_bright
            last_popup_check=0.
            observer_ready=False
            try:
                # Create the thread before arming. A slow OS thread startup must
                # not consume the short interval between note lock and first input.
                observer_start.wait()
                while not observer_stop.is_set():
                    if stop_signal.poll_file(force=True):
                        return
                    before = time.perf_counter()
                    frame=capture_observer_frame(observer,online)
                    if frame is not None:
                        after = time.perf_counter()
                        with phase_guard:
                            recovering = phase_recovery is not None
                        if after-last_popup_check>.5 or (online and not observer_ready):
                            should_check, bright = needs_overlay_check(
                                frame, online, observer_ready=observer_ready, recovering=recovering)
                        else:
                            should_check, bright = False, False
                        if not bright:
                            record_observer_frame(frame, before, after)
                        if should_check:
                            popup_frame=frame
                            popup_bright=bright
                            last_popup_check=after
                            check_overlay(popup_tasker)
                            if observer_failed.is_set():
                                from PIL import Image
                                Image.fromarray(frame[:,:,::-1]).save(output/'interruption.png')
                                return
                            if online and not observer_ready:
                                # Hand over only after the observer has checked a real frame.
                                (output/'observer_ready').write_text('ready')
                                observer_ready=True
                        if bright:
                            record_observer_frame(frame, before, after)
                    observer_stop.wait(.04 if phase_recovery is not None else .12)
            except Exception as exc:
                report['observer_error'] = str(exc)
                observer_failed.set()

        thread = threading.Thread(target=observe,daemon=True)
        observer_started=time.perf_counter()
        thread.start()
        report['startup_timings_ms']['observer_thread_start']=(time.perf_counter()-observer_started)*1000
        recovery = GestureRecovery()
        report['recoveries'] = []
        recovery_times = []

        expected_start_token = 'start'
        if standby:
            standby_started = time.perf_counter()
            report['startup_timings_ms']['standby_ready'] = (standby_started - startup_started) * 1000
            (output / 'standby_ready').write_text('ready', encoding='utf8')
            standby_deadline = standby_started + 240
            job_path = output / 'job.json'
            while not job_path.exists():
                stopped()
                if time.perf_counter() > standby_deadline:
                    raise RuntimeError('预热演奏进程等待谱面超时')
                time.sleep(.02)
            stopped()
            report['startup_timings_ms']['standby_wait'] = (time.perf_counter() - standby_started) * 1000
            job_cfg = json.loads(job_path.read_text(encoding='utf8'))
            expected_start_token = str(job_cfg.get('attempt_id') or '').strip()
            if not expected_start_token:
                raise ValueError('预热谱面任务缺少有效授权令牌')
            chart, events, (anchor_time, lane, color) = load_chart_job(job_cfg)
            tracker = ChartPhaseTracker(chart)
            report['startup_timings_ms']['ready_total'] = (time.perf_counter() - startup_started) * 1000
            (output / 'armed').write_text(expected_start_token, encoding='utf8')
        else:
            # Total from entering play, including observer startup, before authorization.
            report['startup_timings_ms']['ready_total']=(time.perf_counter()-startup_started)*1000
            (output/'armed').write_text('ready')
        deadline = time.perf_counter()+60
        while not (output/'start').exists():
            stopped()
            if time.perf_counter()>deadline:
                raise RuntimeError('等待开演确认超时')
            time.sleep(.02)
        stopped()
        if standby:
            actual_token = (output / 'start').read_text(encoding='utf8').strip()
            if actual_token != expected_start_token:
                raise RuntimeError('开演授权令牌不匹配，停止触控')
        start = time.perf_counter()
        try:
            start_authorized_stage(controller,cfg.get('start_mode','click'))
        except Exception:
            report['input_failed']=True
            raise
        # Account for songs with a long lead-in; chart time is independent of fall speed.
        last_start_check=start-.5
        while time.perf_counter()-start < (180 if online else max(40,anchor_time+30)):
            stopped()
            before = time.perf_counter()
            if not controller.post_screencap().wait().succeeded:
                raise RuntimeError('首键截图失败')
            after = time.perf_counter()
            frame = controller.cached_image
            last_start_frame = frame
            state = stage_state(frame)
            if online and state is not None and np.mean(np.all(frame[425:525,385:895]>220,axis=2))>.65:
                popup_frame=frame
                check_overlay(popup_tasker)
                if waiting_members:
                    continue
            if state is None:
                if online and needs_pre_stage_overlay_check(frame,after-start,after-last_start_check):
                    popup_frame=frame
                    last_start_check=after
                    check_overlay(popup_tasker)
                continue
            if stage_seen is None:
                stage_seen = after
                stage_confirmed = True
                (output/'stage_started').write_text('started')
            health=frame[36:47,980:1170].astype(float)
            health_ratio=float(np.mean((health[:,:,1]>130) & (health[:,:,1]>health[:,:,2]*1.2)))
            if initial_health is None:
                initial_health=health_ratio
            elif health_ratio<initial_health-.025:
                raise RuntimeError('首键锁定前生命已减少，拒绝把后续音符当成首键')
            # Tour health carries over from the previous song, so it may start below full.
            if after-stage_seen > max(5,anchor_time+2):
                raise RuntimeError('首键识别超时')
            y = locate_note_y(frame,lane,color)
            start_trace.append({'time':(before+after)/2-start,'y':y,
                                'capture_ms':(after-before)*1000})
            if len(start_trace)>512:
                del start_trace[0]
            fitted = lock.observe((before+after)/2-start,y)
            if fitted is not None:
                report['lock'] = fitted
                first_note_lock_frame = frame.copy()
                origin = tracker.origin_from_anchor(start+fitted['crossing'],anchor_time)
                report['initial_touch_lead_ms']=tracker.phase_reference*1000
                break
        if origin is None:
            raise RuntimeError('未锁定首键')
        report['status'] = 'playing'
        observer_start.set()

        def wait_event(event):
            def target_at(now):
                correction = clock.advance(now)
                return origin+event.time+correction, correction
            return wait_until(target_at, check_stop=stopped,
                              clock=lambda: time.perf_counter(),
                              sleeper=lambda seconds: time.sleep(seconds),
                              spin_window_s=0.002, max_sleep_s=0.005, sleep_margin_s=0.0015)

        with HighResolutionTimer(1) as timer:
            report['timer'] = {**timer.status(), 'spin_window_ms': 2.0, 'stop_poll_ms': 25.0}
            for event in events:
                if recovery.skip(event):
                    report['recoveries'][-1]['skipped_events'] += 1
                    continue
                sent,target,correction = wait_event(event)
                if sent-target>.15:
                    missed={'event':asdict(event),'late_ms':(sent-target)*1000,
                            'skipped_events':0,'released_contacts':sorted(active)}
                    report['recoveries'].append(missed)
                    recovery_times = [t for t in recovery_times if sent-t < 10]
                    if sent-target>2 or len(recovery_times)>=3:
                        report['deadline_miss']=missed
                        raise RuntimeError('持续或过长的调度阻塞，无法安全恢复演奏')
                    recovery_times.append(sent)
                    # Release first, then measure whether the game advanced with
                    # the host clock. Neither the stall duration nor stale phase
                    # samples are evidence that it is safe to resume blind input.
                    released = set(active)
                    missed['release_inputs']=[]
                    for contact in sorted(active):
                        stopped()
                        # Never replay an up whose submission/completion is unknown.
                        active.discard(contact)
                        measured={'action':'up','contact':contact}
                        missed['release_inputs'].append(measured)
                        try:
                            if not timed_touch(controller,'up',0,0,contact,measured):
                                raise RuntimeError('恢复时释放触点失败')
                        except Exception:
                            report['input_failed']=True
                            raise
                    with phase_guard:
                        # The independent observer can keep capturing while a touch
                        # blocks. Reuse only this stall's captures, in this origin.
                        requested = time.perf_counter()
                        evidence_since = max(target, phase_reset_at)-origin
                        phase_recovery = PhaseReacquirer(tracker,requested-origin,clock.value,
                                                         sent-target,evidence_since=evidence_since)
                        missed['evidence_since'] = evidence_since
                        missed['seeded_frames'] = prime_phase_recovery(phase_recovery,phase_trace)
                    while True:
                        stopped()
                        with phase_guard:
                            synced = phase_recovery.result
                            if synced is not None:
                                missed['resync'] = {**synced, 'requested_at':requested-origin,
                                    'wait_ms':(time.perf_counter()-requested)*1000}
                                # All contacts are up and past events are discarded.
                                # Rebase once from fresh visual evidence; normal small
                                # corrections retain the original bounded slewed clock.
                                origin += synced['correction']
                                tracker = ChartPhaseTracker(chart)
                                clock = SlewedClock()
                                phase_reset_at = time.perf_counter()
                                phase_trace.clear()  # Cached timestamps belonged to the old origin.
                                phase_recovery = None
                                break
                        if time.perf_counter()-requested > PhaseReacquirer.timeout:
                            raise RuntimeError('卡顿后无法重新确认谱面同步，停止触控并保留现场')
                        time.sleep(.005)
                    now = time.perf_counter()
                    correction = clock.advance(now)
                    recovery.begin(now-origin-correction,released)
                    if recovery.skip(event):
                        missed['skipped_events'] += 1
                        continue
                    sent,target,correction = wait_event(event)
                x,y = round(197+147.7*event.lane+event.dx),round(event.y)
                if event.action=='down':
                    active.add(event.contact)
                elif event.action=='up':
                    active.discard(event.contact)
                measured={**asdict(event),'late_ms':(sent-target)*1000,'phase_ms':correction*1000}
                report['events'].append(measured)
                try:
                    if not timed_touch(controller,event.action,x,y,event.contact,measured):
                        raise RuntimeError('触控输入失败')
                except Exception:
                    report['input_failed']=True
                    raise
                if report['recoveries'] and 'resumed_at' not in report['recoveries'][-1]:
                    report['recoveries'][-1]['resumed_at']=event.time
                    report['recoveries'][-1]['resume_late_ms']=(sent-target)*1000
            # Keep observing through the original chart end even if the omitted
            # final tap/flick leaves no remaining input before the result wait.
            if avoid_full_combo:
                while True:
                    stopped()
                    now = time.perf_counter()
                    remaining = origin+report['chart']['duration']+clock.advance(now)-now
                    if remaining <= 0:
                        break
                    time.sleep(min(remaining,.05))
        report['status']='input_complete'
    except Exception as exc:
        report.update(status='error',error=str(exc))
    finally:
        report['start_trace']=start_trace
        if lock is not None:
            report['start_points']=lock.points
        report['timing_summary'] = summarize_event_timings(report['events'])
        report.setdefault('backend', {}).update(inspect_native_log_file(output))
        observer_stop.set()
        observer_start.set()  # Release an armed observer even if start/lock failed.
        def save_diagnostics():
            if thread:
                thread.join(timeout=3)
            if report['status']=='error' or report.get('recoveries'):
                report['phase_trace'] = phase_trace
            # Defer encoding until all touches are released; image failures must
            # not suppress the report containing the original input failure.
            if last_start_frame is not None and 'lock' not in report:
                from PIL import Image
                Image.fromarray(last_start_frame[:,:,::-1]).save(output/'first_note_failure.png')
            if first_note_lock_frame is not None:
                from PIL import Image
                Image.fromarray(first_note_lock_frame[:,:,::-1]).save(output/'first_note_lock.png')
        finalize_playback(controller,active,report,output/'playback.json',
            allow_pause=stage_confirmed and report['status']=='error'
                        and not observer_failed.is_set() and not online,
            save_diagnostics=save_diagnostics)
    return 0 if report['status']=='input_complete' else 1


if __name__=='__main__':
    sys.exit(play(sys.argv[1]))
