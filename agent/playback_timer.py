"""Worker native logging isolation, high-resolution timing and stop throttling."""
import math
import os
from pathlib import Path
import sys
import threading
import time


NATIVE_LOGGING_MODES = ('file', 'off')
NATIVE_LOGGING_ENV = 'MAABANG_WORKER_NATIVE_LOG'
DEFAULT_NATIVE_LOGGING_MODE = 'off'
TIMERR_NOERROR = 0


def resolve_native_logging_mode(config_mode=None, *, environ=None):
    """Resolve worker native logging mode: config > env > default ('off')."""
    if config_mode is not None and config_mode != '':
        raw = str(config_mode).strip().lower()
    else:
        env = os.environ if environ is None else environ
        raw = str(env.get(NATIVE_LOGGING_ENV, '')).strip().lower() or DEFAULT_NATIVE_LOGGING_MODE
    if raw not in NATIVE_LOGGING_MODES:
        raise ValueError(f'不支持的演奏原生日志模式：{raw!r}，仅允许 file 或 off')
    return raw


def configure_worker_native_logging(output, mode, *, tasker_cls, logging_level_cls):
    """Configure MaaFramework global logging before creating controllers.

    In 'off' mode, LogDir is never set and Toolkit.init_option is never called,
    so MaaUtils never opens a maafw.log stream in this subprocess.
    """
    mode = resolve_native_logging_mode(mode)
    output = Path(output)
    options_applied = {
        'stdout_level': bool(tasker_cls.set_stdout_level(logging_level_cls.Off)),
        'save_draw': bool(tasker_cls.set_save_draw(False)),
        'save_on_error': bool(tasker_cls.set_save_on_error(False)),
    }
    if mode == 'file':
        log_dir = output / 'debug'
        log_dir.mkdir(parents=True, exist_ok=True)
        options_applied['log_dir'] = bool(tasker_cls.set_log_dir(log_dir))
        native_log = str(log_dir / 'maafw.log')
    else:
        options_applied['log_dir'] = False
        native_log = None
    return {
        'native_logging_mode': mode,
        'native_log': native_log,
        'native_stdout_level': 'off',
        'native_log_dir_configured': mode == 'file' and options_applied['log_dir'],
        'native_logging_options': options_applied,
    }


def inspect_native_log_file(output):
    """Inspect whether debug/maafw.log was created under the worker output dir."""
    log_path = Path(output) / 'debug' / 'maafw.log'
    try:
        if log_path.is_file():
            return {'native_log_file_present': True, 'native_log_bytes': int(log_path.stat().st_size)}
    except OSError:
        return {'native_log_file_present': False, 'native_log_bytes': 0}
    return {'native_log_file_present': False, 'native_log_bytes': 0}


class HighResolutionTimer:
    """Scoped Windows 1 ms timer resolution without altering process priority."""

    def __init__(self, period_ms=1, *, platform=None, winmm=None):
        if type(period_ms) is not int or not 1 <= period_ms <= 16:
            raise ValueError('period_ms 必须是 1..16 的整数')
        self.period_ms = period_ms
        self._platform = sys.platform if platform is None else platform
        self._winmm = winmm
        self.active = False
        self.error = None

    def _load_winmm(self):
        if self._winmm is not None:
            return self._winmm
        import ctypes
        return ctypes.windll.winmm

    def __enter__(self):
        if self._platform != 'win32':
            return self
        try:
            winmm = self._load_winmm()
            result = int(winmm.timeBeginPeriod(self.period_ms))
            if result == TIMERR_NOERROR:
                self.active = True
            else:
                self.error = f'timeBeginPeriod returned {result}'
        except Exception as exc:
            self.error = f'{type(exc).__name__}: {exc}'
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.active:
            self.active = False
            try:
                self._load_winmm().timeEndPeriod(self.period_ms)
            except Exception as cleanup_exc:
                if self.error is None:
                    self.error = f'timeEndPeriod failed: {type(cleanup_exc).__name__}: {cleanup_exc}'
        return False

    def status(self):
        return {
            'platform': self._platform,
            'period_ms': self.period_ms,
            'active': self.active,
            'error': self.error,
        }


class StopSignal:
    """Throttle stop-file stat calls off the sub-millisecond wait hot path."""

    def __init__(self, stop_path, observer_failed, *, clock=time.perf_counter, poll_interval_s=0.025):
        self.stop_path = Path(stop_path)
        self.observer_failed = observer_failed
        self._clock = clock
        self.poll_interval_s = float(poll_interval_s)
        self.requested = threading.Event()
        self._last_poll = float('-inf')
        self._lock = threading.Lock()
        self.file_polls = 0

    def poll_file(self, now=None, *, force=False):
        if self.requested.is_set():
            return True
        current = self._clock() if now is None else now
        with self._lock:
            if self.requested.is_set():
                return True
            if not force and current - self._last_poll < self.poll_interval_s:
                return False
            self._last_poll = current
            self.file_polls += 1
        if self.stop_path.exists():
            self.requested.set()
            return True
        return False

    def reason(self, now=None, *, allow_io=True):
        if self.requested.is_set():
            return 'stop'
        if allow_io and self.poll_file(now):
            return 'stop'
        if self.observer_failed.is_set():
            return 'observer'
        return None


def wait_until(target_fn, *, check_stop, clock=time.perf_counter, sleeper=time.sleep,
               spin_window_s=0.002, max_sleep_s=0.005, sleep_margin_s=0.0015):
    """Two-stage wait: coarse sleep outside spin_window_s, bounded spin inside.

    target_fn(now) -> (target, extra) allows a slewed clock to update smoothly.
    check_stop(allow_io=...) is invoked with allow_io=True on coarse iterations
    and allow_io=False inside the sub-2 ms spin window to avoid disk stat jitter.
    """
    while True:
        check_stop(allow_io=True)
        now = clock()
        target, extra = target_fn(now)
        remaining = target - now
        if remaining <= 0:
            return now, target, extra
        if remaining > spin_window_s:
            sleep_for = min(remaining - sleep_margin_s, max_sleep_s)
            sleeper(max(0.0005, sleep_for))
            continue
        while True:
            check_stop(allow_io=False)
            now = clock()
            target, extra = target_fn(now)
            if now >= target:
                return now, target, extra


def _percentile(ordered, fraction):
    if not ordered:
        return None
    rank = math.ceil(fraction * len(ordered))
    index = min(max(rank, 1) - 1, len(ordered) - 1)
    return float(ordered[index])


def summarize_event_timings(events):
    """Aggregate per-event latency quantiles offline after playback finishes."""
    metrics = {}
    for key in ('late_ms', 'submit_ms', 'wait_ms', 'api_ms'):
        values = sorted(
            float(row[key])
            for row in events
            if isinstance(row, dict) and row.get(key) is not None and math.isfinite(float(row[key]))
        )
        if not values:
            metrics[key] = {'count': 0, 'p50': None, 'p95': None, 'p99': None, 'max': None,
                            'over_30ms': 0, 'over_150ms': 0}
        else:
            metrics[key] = {
                'count': len(values),
                'p50': round(_percentile(values, 0.50), 3),
                'p95': round(_percentile(values, 0.95), 3),
                'p99': round(_percentile(values, 0.99), 3),
                'max': round(values[-1], 3),
                'over_30ms': sum(1 for v in values if v > 30.0),
                'over_150ms': sum(1 for v in values if v > 150.0),
            }
    return {'event_count': len(events), 'metrics': metrics}
