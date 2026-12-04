#!/usr/bin/env python3
"""Standalone acceptance runner for the Mistral OCR batching fix.

Runs every scenario in ``mistral_ocr_batching_harness`` against the real
loader code with recorded OCR responses and the generated 10/31/61/128-page
marker PDFs, prints a per-scenario check report, and writes
``verification/check-results.json``.

This is the workspace verification entry point used when the full Open WebUI
Python dependency tree is not installed; the harness falls back to hermetic
stubs for the loader's package imports while still executing the real
``mistral.py``. The same scenarios run under pytest via
``backend/tests/test_mistral_ocr_batching.py`` in the project environment.

Usage:
    python3 verification/scripts/run_acceptance.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = REPO_ROOT / 'backend' / 'tests'
sys.path.insert(0, str(TESTS_DIR))

import mistral_ocr_batching_harness as harness  # noqa: E402


def main() -> int:
    reports = harness.all_scenarios()
    results = []
    all_passed = True

    for report in reports:
        checks = [{'name': check.name, 'ok': check.ok, 'detail': check.detail} for check in report.checks]
        ok = report.passed
        all_passed = all_passed and ok
        results.append(
            {
                'scenario': report.name,
                'passed': ok,
                'hermetic_import': harness.HERMETIC,
                'error': f'{type(report.error).__name__}: {report.error}' if report.error else None,
                'checks': checks,
            }
        )
        print(f'[{"PASS" if ok else "FAIL"}] {report.name} — {len(checks)} checks')
        if not ok:
            print(report.failure_summary())

    summary = {
        'all_passed': all_passed,
        'hermetic_import': harness.HERMETIC,
        'scenario_count': len(reports),
        'passed_scenarios': sum(1 for report in reports if report.passed),
        'results': results,
    }
    output_path = REPO_ROOT / 'verification' / 'check-results.json'
    output_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'\n{summary["passed_scenarios"]}/{summary["scenario_count"]} scenarios passed')
    print(f'report written to {output_path}')
    print('ACCEPTANCE OK' if all_passed else 'ACCEPTANCE FAILED')
    return 0 if all_passed else 1


if __name__ == '__main__':
    sys.exit(main())
