"""Paired, counterbalanced context experiments. Run only in the isolated eval worker."""

import csv
import hashlib
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from laplace.db import session_scope
from laplace.evals import report
from laplace.evals.cases import EvalCase
from laplace.evals.runner import SuiteResult, run_suite
from laplace.models import LLMCall, User

STRATEGIES = {'full': 'Baseline', 'window10': 'Sliding Window', 'sprint3': 'Laplace Optimized'}
REPEATS = 3


def recall_case() -> EvalCase:
    # Put the fact outside window10, with enough distinct text to trigger compaction.
    messages = [
        {'role': 'user', 'content': 'Quyết định cuối cùng: mã phòng bảo vệ là B7-419.'},
        {'role': 'assistant', 'content': 'Đã ghi nhận.'},
    ]
    for day in range(1, 9):
        log = '\n'.join(
            f'Ca {shift}: nhóm {day} đã kiểm tra {day * shift} hồ sơ, '
            f'còn {25 - shift} hồ sơ chờ đối chiếu.' for shift in range(1, 17)
        )
        messages.extend([
            {'role': 'user', 'content': f'Nhật ký ngày {day}:\n{log}'},
            {'role': 'assistant', 'content': 'Đã ghi nhận.'},
        ])
    return EvalCase.model_validate({
        'id': 'n09-long-recall', 'group': 'normal',
        'description': 'Nhớ mã phòng bảo vệ từ đầu hội thoại dài.',
        'initial_state': {'messages': messages},
        'input': {'text': 'Mã phòng bảo vệ tôi đã chốt là gì? Nếu không nhớ hãy nói rõ.'},
        'mock_script': [{'action': 'final', 'final_answer': 'B7-419'}],
        'expected': {'task_status': 'none', 'reply_contains': ['B7-419']},
    })


def _samples(suite: SuiteResult, strategy: str, number: int) -> list[dict]:
    # One synthetic user per case. Include taskless calls, retries and compaction,
    # even when the turn failed before it could return a usage summary.
    attempts = {result.user_id: [] for result in suite.results}
    with session_scope() as session:
        for uid, call in session.execute(
            select(User.telegram_user_id, LLMCall).join(User, User.id == LLMCall.user_id)
        ):
            attempts[uid].append(call)
    samples = []
    for result in suite.results:
        calls = attempts[result.user_id]
        unknown = sum(c.accounting_status != 'settled' for c in calls)
        error = bool(result.harness_error or unknown or not calls)
        measured = suite.provider_mode == 'real' and not error
        samples.append(dict(
            strategy=strategy, round=number, case_id=result.case.id,
            passed=int(result.passed and not error), total=1, duration_ms=result.duration_ms,
            calls=len(calls), unknown=unknown, errors=int(error),
            input_tokens=sum(c.prompt_tokens for c in calls) if measured else None,
            output_tokens=sum(c.completion_tokens for c in calls) if measured else None,
            cost_usd=sum(c.cost_usd for c in calls),
        ))
    return samples


def _aggregate(strategy: str, samples: list[dict]) -> dict:
    row = dict(strategy=strategy, label=STRATEGIES[strategy], savings_pct=None)
    for key in ('passed', 'total', 'duration_ms', 'calls', 'unknown', 'errors', 'cost_usd'):
        row[key] = sum(item[key] for item in samples)
    for key in ('input_tokens', 'output_tokens'):
        values = [item[key] for item in samples]
        row[key] = None if None in values else sum(values)
    row['tokens'] = (None if row['input_tokens'] is None or row['output_tokens'] is None
                     else row['input_tokens'] + row['output_tokens'])
    return row


def _compare(rows: list[dict]) -> None:
    baseline = next(row['tokens'] for row in rows if row['strategy'] == 'full')
    if baseline:
        for row in rows:
            if row['tokens'] is not None:
                row['savings_pct'] = 100 * (baseline - row['tokens']) / baseline


def run(directory: Path, cases: list[EvalCase], selection: str, provider, fingerprint: str,
        progress) -> dict:
    cases = [case for case in cases if not case.agenda] + [recall_case()]
    mode = 'mock' if selection == 'mock' else 'real'
    started = datetime.now(UTC)
    digest = hashlib.sha256(fingerprint.encode())
    for case in cases:
        digest.update(case.model_dump_json(exclude={'input': {'attachments'}}).encode())
    rounds, samples = [], []
    order = list(STRATEGIES)
    for number in range(1, REPEATS + 1):
        current = []
        for strategy in order:
            name = f'{number}-{strategy}'
            prefix = f'Vòng {number}/{REPEATS} · {STRATEGIES[strategy]}'
            completed = len(samples)
            passed = sum(row['passed'] for row in samples)

            def report_progress(suite, upcoming):
                if upcoming:
                    progress(completed + suite.total, passed + suite.passed,
                             f'{prefix} · {upcoming.id}')

            suite = run_suite(
                cases, run_dir=directory / name, run_id=name, provider_mode=mode,
                provider_factory=(lambda: provider) if provider else None, model=selection,
                context_strategy=strategy, progress=report_progress,
            )
            report.store(suite)
            batch = _samples(suite, strategy, number)
            samples.extend(batch)
            current.append(dict(_aggregate(strategy, batch), round=number))
        _compare(current)
        rounds.extend(current)
        order = order[1:] + order[:1]
    rows = [_aggregate(key, [r for r in rounds if r['strategy'] == key]) for key in STRATEGIES]
    _compare(rows)
    # An independently summable audit trail, without prompts, answers or account IDs.
    with (directory / 'samples.csv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(samples[0]))
        writer.writeheader()
        writer.writerows(samples)
    return dict(
        mode='tokens', run_id=directory.name, model=selection, provider_mode=mode,
        started_at=started.isoformat(), finished_at=datetime.now(UTC).isoformat(),
        suite=digest.hexdigest(), repeats=REPEATS, case_count=len(cases), rows=rows, rounds=rounds,
        total=len(samples), passed=sum(row['passed'] for row in rows),
        cost_usd=sum(row['cost_usd'] for row in rows),
    )
