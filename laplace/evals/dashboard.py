"""Admin benchmarks: one child process and one private SQLite database per run.

run_suite rebinds the global engine and replaces tool implementations. It must
never execute in the HTTP server or in the bot's process.
"""

import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

from laplace.evals import benchmark
from laplace.evals.cases import DEFAULT_CASES_DIR, load_cases

_RUN_ID = re.compile(r'bench-\d{8}-\d{6}-[0-9a-f]{12}')
_IDLE = dict(state='idle', run_id='', model='', completed=0, total=0,
             passed=0, current='', error='')


def _root() -> Path:
    root = Path(os.environ['LAPLACE_ACCOUNTS_DIR']) / 'evaluations'
    root.mkdir(mode=0o700, exist_ok=True)
    return root


def _publish(path: Path, value: dict) -> None:
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    temporary.replace(path)


@cache
def suite_info() -> tuple[int, str]:
    # Changing a fixture or an expectation makes runs ineligible for comparison.
    digest = hashlib.sha256()
    for path in sorted(DEFAULT_CASES_DIR.rglob('*')):
        if path.is_file():
            digest.update(path.relative_to(DEFAULT_CASES_DIR).as_posix().encode() + b'\0')
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return len(load_cases()), digest.hexdigest()


def _lock(file) -> bool:
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def status() -> dict:
    root = _root()
    with (root / 'worker.lock').open('ab') as lock:
        free = _lock(lock)
        try:
            state = json.loads((root / 'progress.json').read_text(encoding='utf-8'))
        except FileNotFoundError:
            return _IDLE.copy()
        if free and state['state'] == 'running':
            state.update(state='failed', error='Tiến trình bị gián đoạn. Hãy chạy lại.')
        return state


@cache
def benchmark_count() -> int:
    return sum(not case.agenda for case in load_cases()) + 1  # long-history recall


def start(selection: str, mode: str = 'standard') -> bool:
    """Transfer the exclusive lock to the child, including across a viewer restart."""
    if mode not in ('standard', 'tokens'):
        raise ValueError('Invalid evaluation mode')
    total = (benchmark_count() * benchmark.REPEATS * len(benchmark.STRATEGIES)
             if mode == 'tokens' else suite_info()[0])
    root = _root()
    with (root / 'worker.lock').open('ab') as lock:
        if not _lock(lock):
            return False
        run_id = f'bench-{datetime.now(UTC):%Y%m%d-%H%M%S}-{secrets.token_hex(6)}'
        (root / run_id).mkdir(mode=0o700)
        _publish(root / 'progress.json', dict(
            _IDLE, state='running', run_id=run_id, model=selection, total=total, mode=mode,
            current='Đang chuẩn bị bộ đánh giá',
        ))
        env = {key: os.environ[key] for key in (
            'PATH', 'LANG', 'LAPLACE_ACCOUNTS_DIR', 'LAPLACE_AI_CONFIG_DIR',
            'LAPLACE_CHATGPT_DIR', 'LAPLACE_ROUTER9_BASE_URL',
        ) if key in os.environ}
        child = subprocess.Popen(
            [sys.executable, '-m', 'laplace.evals.dashboard', run_id, selection],
            env=env, pass_fds=(lock.fileno(),), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=child.wait, daemon=True).start()
        return True


def describe(text: str) -> str:
    """Use readable names for built-in commands in public scenario descriptions."""
    return (text.replace('/remind_update', 'Lệnh sửa lời nhắc')
            .replace('/remind_cancel', 'Lệnh hủy lời nhắc')
            .replace('/remind', 'lệnh nhắc việc'))


def _metadata(path: Path) -> dict:
    summary = json.loads(path.read_text(encoding='utf-8'))
    for key in ('started_at', 'finished_at'):
        summary[key] = datetime.fromisoformat(summary[key])
    return summary


def token_result(run_id: str) -> dict | None:
    if not _RUN_ID.fullmatch(run_id):
        return None
    directory = _root() / run_id
    if not (directory / 'samples.csv').is_file() or not (directory / 'summary.json').is_file():
        return None
    return {**_metadata(directory / 'summary.json'), 'csv_path': directory / 'samples.csv'}


def history() -> tuple[list[dict], list[dict]]:
    runs = []
    latest = {}
    _, fingerprint = suite_info()
    for path in _root().glob('bench-*/summary.json'):
        runs.append(_metadata(path))
    runs.sort(key=lambda row: row['started_at'], reverse=True)
    for run in runs:
        if run.get('mode') != 'tokens' and run['suite'] == fingerprint:
            latest.setdefault(run['model'], {**run, **run['comparison']})
    return runs, list(latest.values())


def completed(run_id: str) -> Path | None:
    if not _RUN_ID.fullmatch(run_id):
        return None
    directory = _root() / run_id
    if (directory / 'summary.json').is_file() and (directory / 'laplace.db').is_file():
        return directory
    return None


def _run(run_id: str, selection: str) -> None:
    from laplace.config import Settings
    from laplace.evals import models, report
    from laplace.evals.faults import DEFAULT_STUB_TEXT, NETWORK_TOOLS
    from laplace.evals.runner import run_suite

    root = _root()
    directory = root / run_id
    state = json.loads((root / 'progress.json').read_text(encoding='utf-8'))
    if state['run_id'] != run_id or state['model'] != selection:
        raise ValueError('Invalid evaluation request')
    try:
        Settings.model_config['env_file'] = None
        provider, cap = models.prepare(selection)
        # Synthetic users never inherit dashboard identity, personal storage,
        # provider fallbacks, or a Telegram token. The selected provider is pinned.
        for key in tuple(os.environ):
            if key.startswith('LAPLACE_'):
                del os.environ[key]
        os.environ['LAPLACE_DATABASE_URL'] = f'sqlite:///{directory}/laplace.db'
        os.environ['LAPLACE_UPLOAD_DIR'] = str(directory / 'uploads')
        if provider is not None:
            os.environ['LAPLACE_LLM_MAX_COMPLETION_TOKENS'] = str(cap)
        cases = load_cases()
        for case in cases:
            if case.agenda:
                continue
            for tool in NETWORK_TOOLS:
                case.stubs.setdefault(tool, DEFAULT_STUB_TEXT)

        if state.get('mode') == 'tokens':
            def update(completed, passed, current):
                state.update(completed=completed, passed=passed, current=current)
                _publish(root / 'progress.json', state)

            result = benchmark.run(directory, cases, selection, provider, suite_info()[1], update)
            _publish(directory / 'summary.json', result)
            state.update(state='done', current='', completed=result['total'],
                         passed=result['passed'])
            _publish(root / 'progress.json', state)
            return

        def progress(suite, upcoming):
            state.update(completed=suite.total, passed=suite.passed,
                         current=describe(upcoming.description) if upcoming else 'Đang lưu báo cáo')
            _publish(root / 'progress.json', state)

        suite = run_suite(
            cases, run_dir=directory, run_id=run_id, progress=progress,
            provider_mode='mock' if selection == 'mock' else 'real',
            model=selection, provider_factory=(lambda: provider) if provider else None,
        )
        report.store(suite)
        measured = [r for r in suite.results if not r.case.agenda]
        _publish(directory / 'summary.json', {
            'run_id': run_id, 'model': selection, 'provider_mode': suite.provider_mode,
            'suite': suite_info()[1], 'started_at': suite.started_at.isoformat(),
            'finished_at': suite.finished_at.isoformat(), 'passed': suite.passed,
            'total': suite.total,
            'comparison': {
                'total': len(measured), 'passed': sum(r.passed for r in measured),
                'avg_ms': sum(r.duration_ms for r in measured) / len(measured),
            },
            'cost_usd': sum(r.cost_usd for r in suite.results),
            'descriptions': {case.id: case.description for case in cases},
        })
        state.update(state='done', current='', completed=suite.total, passed=suite.passed)
    except Exception as exc:
        # Never include exception text, provider responses or credentials in the UI.
        print(f'Evaluation {run_id} failed: {type(exc).__name__}', file=sys.stderr)
        state.update(state='failed', current='', error='Không thể hoàn tất. Kiểm tra kết nối AI.')
    _publish(root / 'progress.json', state)


if __name__ == '__main__':
    os.umask(0o077)
    _run(sys.argv[1], sys.argv[2])
