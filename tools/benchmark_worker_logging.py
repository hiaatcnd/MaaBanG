"""Analyze or schedule interleaved file-vs-off native logging A/B runs for chart_worker.

Usage (analyze existing run directories containing playback.json):
    uv run --project agent python -X utf8 tools/benchmark_worker_logging.py \\
        --analyze debug/ab/run1 debug/ab/run2 --output debug/benchmarks/worker-logging-ab.json

Usage (generate interleaved config matrix for paired real-device runs):
    uv run --project agent python -X utf8 tools/benchmark_worker_logging.py \\
        --plan-pairs 3 --seed 2026 --first file
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'agent'))

from playback_timer import summarize_event_timings


def interleaved_schedule(pairs, *, first='file'):
    """Build an alternating ABAB... sequence to cancel thermal/session drift."""
    if type(pairs) is not int or pairs < 1:
        raise ValueError('pairs 必须是正整数')
    if first not in ('file', 'off'):
        raise ValueError('first 必须是 file 或 off')
    second = 'off' if first == 'file' else 'file'
    schedule = []
    for pair_index in range(1, pairs + 1):
        schedule.append({'run': len(schedule) + 1, 'pair': pair_index, 'native_logging': first})
        schedule.append({'run': len(schedule) + 1, 'pair': pair_index, 'native_logging': second})
    return schedule


def load_run_summary(path):
    """Load one playback.json (or its directory) and verify native log isolation evidence."""
    target = Path(path)
    report_path = target / 'playback.json' if target.is_dir() else target
    report = json.loads(report_path.read_text(encoding='utf8'))
    backend = report.get('backend') or {}
    mode = backend.get('native_logging_mode')
    if mode not in ('file', 'off'):
        raise ValueError(f'{report_path} 缺少有效的 backend.native_logging_mode')
    log_present = bool(backend.get('native_log_file_present', False))
    log_bytes = int(backend.get('native_log_bytes', 0))
    log_isolation_valid = (not log_present and log_bytes == 0) if mode == 'off' else (log_present and log_bytes > 0)
    events = report.get('events') or []
    summary = report.get('timing_summary') or summarize_event_timings(events)
    return {
        'path': str(report_path),
        'status': report.get('status'),
        'mode': mode,
        'seed': report.get('seed'),
        'chart_id': (report.get('chart') or {}).get('song_id'),
        'difficulty': (report.get('chart') or {}).get('difficulty'),
        'timer': report.get('timer'),
        'log_file_present': log_present,
        'log_bytes': log_bytes,
        'log_isolation_valid': log_isolation_valid,
        'recoveries': len(report.get('recoveries') or []),
        'startup_timings_ms': report.get('startup_timings_ms') or {},
        'timing_summary': summary,
        'events': events,
    }


def summarize_ab_runs(run_summaries):
    """Aggregate paired file-vs-off runs separately and check A/B validity."""
    groups = {'file': [], 'off': []}
    for row in run_summaries:
        mode = row['mode']
        if mode not in groups:
            raise ValueError(f'未知日志模式：{mode!r}')
        groups[mode].append(row)

    result = {'groups': {}, 'warnings': []}
    for mode, rows in groups.items():
        all_events = [event for row in rows for event in row.get('events', [])]
        invalid = [row['path'] for row in rows if not row.get('log_isolation_valid')]
        if invalid:
            result['warnings'].append(f'{mode} 组存在日志文件校验未通过的样本：{invalid}')
        result['groups'][mode] = {
            'runs': len(rows),
            'completed_runs': sum(1 for row in rows if row.get('status') == 'input_complete'),
            'recoveries_total': sum(int(row.get('recoveries', 0)) for row in rows),
            'log_isolation_all_valid': not invalid,
            'pooled_timing': summarize_event_timings(all_events),
            'per_run': [
                {k: v for k, v in row.items() if k != 'events'}
                for row in rows
            ],
        }

    file_metrics = result['groups']['file']['pooled_timing']['metrics']
    off_metrics = result['groups']['off']['pooled_timing']['metrics']
    deltas = {}
    for metric in ('submit_ms', 'wait_ms', 'api_ms', 'late_ms'):
        deltas[metric] = {}
        for stat in ('p50', 'p95', 'p99', 'max'):
            a, b = file_metrics[metric][stat], off_metrics[metric][stat]
            deltas[metric][stat] = None if a is None or b is None else round(b - a, 3)
        deltas[metric]['over_30ms'] = off_metrics[metric]['over_30ms'] - file_metrics[metric]['over_30ms']
        deltas[metric]['over_150ms'] = off_metrics[metric]['over_150ms'] - file_metrics[metric]['over_150ms']
    result['delta_off_minus_file'] = deltas
    return result


def format_markdown_table(summary):
    lines = [
        '| 指标 | 统计 | file (ms/次) | off (ms/次) | off - file |',
        '| --- | --- | ---: | ---: | ---: |',
    ]
    a_metrics = summary['groups']['file']['pooled_timing']['metrics']
    b_metrics = summary['groups']['off']['pooled_timing']['metrics']
    deltas = summary['delta_off_minus_file']
    for metric in ('submit_ms', 'wait_ms', 'api_ms', 'late_ms'):
        for stat in ('p50', 'p95', 'p99', 'max', 'over_30ms', 'over_150ms'):
            lines.append(
                f'| {metric} | {stat} | {a_metrics[metric][stat]} | '
                f'{b_metrics[metric][stat]} | {deltas[metric][stat]} |'
            )
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description='chart_worker 原生日志 file/off A/B 工具')
    parser.add_argument('--plan-pairs', type=int, help='输出交错 ABAB 实验轮次计划')
    parser.add_argument('--first', choices=('file', 'off'), default='file', help='首轮模式')
    parser.add_argument('--analyze', nargs='+', help='分析若干轮 playback.json 或目录')
    parser.add_argument('--output', type=Path, help='保存 JSON 汇总路径')
    args = parser.parse_args(argv)

    if args.plan_pairs:
        plan = interleaved_schedule(args.plan_pairs, first=args.first)
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    if not args.analyze:
        parser.error('请指定 --plan-pairs 或 --analyze')
    rows = [load_run_summary(path) for path in args.analyze]
    summary = summarize_ab_runs(rows)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf8')
    print(format_markdown_table(summary))
    for warning in summary['warnings']:
        print('WARN:', warning, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
