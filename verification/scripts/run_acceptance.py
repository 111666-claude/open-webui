#!/usr/bin/env python3
"""Standalone acceptance runner for the scoped program-approval gate.

Runs every recorded scenario in
``verification/approval_program/approval_harness.py`` against the REAL kernel
``backend/open_webui/utils/program_approval.py`` (loaded by path; stdlib-only,
so the full Open WebUI dependency tree is not required), using the two
verification tools (``read_record``, ``append_audit``) and the recorded program
sequence ``verification/approval_program/recorded_program.json``.

Each scenario re-reads its JSONL trace and tool-side ledger from disk and
asserts the exact-once approval contract.  The aggregated result is written to
``verification/check-results.json``.

Usage:
    python3 verification/scripts/run_acceptance.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS_DIR = REPO_ROOT / 'verification' / 'approval_program'
sys.path.insert(0, str(HARNESS_DIR))

import approval_harness as harness  # noqa: E402


def main() -> int:
    results = harness.all_scenarios()
    payload = []
    all_passed = True

    for result in results:
        all_passed = all_passed and result.passed
        print(f'[{"PASS" if result.passed else "FAIL"}] {result.name} — {result.summary}')
        for check in result.checks:
            print(f'    [{"ok" if check.ok else "XX"}] {check.name} — {check.detail}')
        if result.error:
            print(result.error)
        payload.append(result.to_dict())

    summary = {
        'task': 'scoped program approval within one turn',
        'all_passed': all_passed,
        'kernel': str(harness.KERNEL_PATH.relative_to(REPO_ROOT)),
        'recorded_program': str(harness.RECORDED_PROGRAM_PATH.relative_to(REPO_ROOT)),
        'scenario_count': len(results),
        'passed_scenarios': sum(1 for result in results if result.passed),
        'check_count': sum(len(result.checks) for result in results),
        'passed_checks': sum(sum(1 for check in result.checks if check.ok) for result in results),
        'results': payload,
    }
    output_path = REPO_ROOT / 'verification' / 'check-results.json'
    output_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(
        f'\n{summary["passed_scenarios"]}/{summary["scenario_count"]} scenarios passed; '
        f'{summary["passed_checks"]}/{summary["check_count"]} checks passed'
    )
    print(f'report written to {output_path}')
    print('ACCEPTANCE OK' if all_passed else 'ACCEPTANCE FAILED')
    return 0 if all_passed else 1


if __name__ == '__main__':
    sys.exit(main())
