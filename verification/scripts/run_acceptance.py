#!/usr/bin/env python3
"""Run the Responses reasoning-replay acceptance suite and record results.

The suite under ``backend/open_webui/tests/responses_reasoning_replay`` uses a
fixed local provider recording two tool-call rounds (three Responses streams)
and asserts the exact ``input`` sent on each request plus the persisted chat
output, alongside the model-switch / deletion / invalid-item boundaries.

This runner writes ``verification/check-results.json`` next to this script's
parent directory and exits with the pytest exit code.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / 'backend'
TEST_DIR = BACKEND_DIR / 'open_webui' / 'tests' / 'responses_reasoning_replay'
RESULTS_PATH = REPO_ROOT / 'verification' / 'check-results.json'

VERBOSE_LINE = re.compile(r'(?P<name>\S+)::(?P<node>\S+)\s+(?P<status>PASSED|FAILED|ERROR|SKIPPED)')


def main() -> int:
    cmd = [
        sys.executable,
        '-m',
        'pytest',
        str(TEST_DIR),
        '-v',
        '--tb=short',
        '-p',
        'no:cacheprovider',
    ]
    proc = subprocess.run(cmd, cwd=BACKEND_DIR, capture_output=True, text=True)
    output = proc.stdout + '\n' + proc.stderr

    results = []
    for match in VERBOSE_LINE.finditer(output):
        results.append(
            {
                'node': f'{match.group("name")}::{match.group("node")}',
                'status': match.group('status').lower(),
            }
        )

    passed = [r for r in results if r['status'] == 'passed']
    failed = [r for r in results if r['status'] in ('failed', 'error')]
    all_passed = proc.returncode == 0 and not failed and bool(passed)

    check_results = {
        'all_passed': all_passed,
        'pytest_exit_code': proc.returncode,
        'test_count': len(results),
        'passed_count': len(passed),
        'failed_count': len(failed),
        'scenario': 'responses_api_encrypted_reasoning_two_tool_rounds',
        'coverage': [
            'request #1: user question only',
            'request #2 (tool continuation round 1): rs-paris-1 + call-paris-1 + output',
            'request #3 (tool continuation round 2): rs-paris-1/call-paris-1 + rs-lyon-2/call-lyon-2 in order',
            'persisted chat output contains all reasoning ids with encrypted_content and tool pairs',
            'next user turn rebuilds input from persisted chain with all three reasoning items',
            'Chat Completions api_type strips reasoning_items; Responses api_type replays them',
            'invalid/missing-id/missing-encrypted/duplicate reasoning items are filtered',
            'model switch strips the previous model bound encrypted reasoning',
            'orphaned/deleted tool branch drops its reasoning items',
        ],
        'results': results,
        'pytest_tail': output[-4000:],
    }

    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_PATH.write_text(json.dumps(check_results, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    print(output[-3000:])
    print(f'\n[run_acceptance] wrote {RESULTS_PATH}; all_passed={all_passed}')
    return proc.returncode


if __name__ == '__main__':
    raise SystemExit(main())
