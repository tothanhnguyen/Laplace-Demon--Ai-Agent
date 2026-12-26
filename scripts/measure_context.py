#!/usr/bin/env python3
"""Đo ký tự từng tầng của system message cho các case harness (offline, không mạng).

Usage: python scripts/measure_context.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from laplace.evals.cases import load_cases  # noqa: E402
from laplace.prompts import SYSTEM_PROMPT, system_message  # noqa: E402
from laplace.services.chat import (  # noqa: E402
    REMINDER_TOOLS,
    WEB_TOOLS,
    _authorized_effects,
)
from laplace.tools.base import load_builtin_tools  # noqa: E402


def offered_for(case) -> frozenset[str]:
    offered = set(WEB_TOOLS)
    if _authorized_effects(case.input.text, case.input.transport, True):
        offered |= REMINDER_TOOLS
    if case.input.attachments:
        offered.add("read_document")
    return frozenset(offered)


def main() -> int:
    load_builtin_tools()
    full = len(system_message({})["content"])
    print(f"System prompt: {len(SYSTEM_PROMPT)} ký tự; system + đủ tool block: {full} ký tự")
    print("| Case | Tool được đưa vào | Ký tự system (C1) | Tiết kiệm |")
    print("|---|---|---|---|")
    total_saved = 0
    cases = load_cases()
    for case in cases:
        offered = offered_for(case)
        size = len(system_message({}, tool_names=offered)["content"])
        total_saved += full - size
        print(f"| {case.id} | {', '.join(sorted(offered))} | {size} | {full - size} |")
    print(f"\nTrung bình tiết kiệm {total_saved / len(cases):.0f} ký tự/lời gọi mô hình.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
