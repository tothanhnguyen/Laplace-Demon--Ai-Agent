#!/usr/bin/env python3
"""So sánh hai eval run (DB SQLite của harness Sprint 7) theo case và tổng.

Usage: python scripts/compare_eval_runs.py var/evals/<before> var/evals/<after>
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

QUERY = """
select e.case_id, e.passed, e.duration_ms, e.task_id,
  (select count(*) from llm_calls l where l.task_id = e.task_id) as calls,
  (select coalesce(sum(prompt_tokens), 0) from llm_calls l where l.task_id = e.task_id) as ptok,
  (select count(*) from steps s where s.task_id = e.task_id) as steps,
  (select count(*) from llm_calls l where l.task_id = e.task_id and l.purpose = 'schema_retry')
    as retries
from eval_results e join eval_runs r on r.id = e.run_id
order by e.case_id
"""
NULL_LLM = "select count(*), coalesce(sum(prompt_tokens), 0) from llm_calls where task_id is null"
CLAIMS = """
select count(*) from steps where json_extract(detail, '$.action.action') = 'final'
  and json_extract(detail, '$.action.claims') is not null
  and json_array_length(json_extract(detail, '$.action.claims')) > 0
"""


def load(run_dir: Path) -> tuple[dict[str, tuple], dict[str, int]]:
    db = sqlite3.connect(run_dir / "laplace.db")
    rows = {r[0]: r for r in db.execute(QUERY)}
    null_calls, null_tokens = db.execute(NULL_LLM).fetchone()
    totals = {
        "passed": sum(r[1] for r in rows.values()),
        "calls": sum(r[4] for r in rows.values()) + null_calls,
        "ptok": sum(r[5] for r in rows.values()) + null_tokens,
        "steps": sum(r[6] for r in rows.values()),
        "retries": sum(r[7] for r in rows.values()),
        "ms": sum(r[2] for r in rows.values()),
        "claims": db.execute(CLAIMS).fetchone()[0],
    }
    return rows, totals


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    before, after = (load(Path(p)) for p in argv)
    print("| Case | Pass | Calls | Token vào | Bước | ms |")
    print("|---|---|---|---|---|---|")
    for case_id in sorted(set(before[0]) | set(after[0])):
        b, a = before[0].get(case_id), after[0].get(case_id)

        def cell(index: int, fmt=str) -> str:
            left = fmt(b[index]) if b else "-"
            right = fmt(a[index]) if a else "-"
            return f"{left} → {right}" if left != right else left

        print(f"| {case_id} | {cell(1, lambda v: 'P' if v else 'F')} | {cell(4)} | {cell(5)} "
              f"| {cell(6)} | {cell(2)} |")
    print()
    print("| Tổng | Trước | Sau |")
    print("|---|---|---|")
    for key, label in (("passed", "Đạt"), ("calls", "LLM calls (cả không task)"),
                       ("ptok", "Token vào"), ("steps", "Bước"), ("retries", "schema_retry"),
                       ("ms", "Tổng ms"), ("claims", "Final có claims")):
        print(f"| {label} | {before[1][key]} | {after[1][key]} |")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
