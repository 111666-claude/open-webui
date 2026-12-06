#!/usr/bin/env python3
"""Print a readable timeline of a recorded approval-gate trace.

Usage:
    python3 verification/scripts/show_approval_trace.py \
        verification/approval_program/recordings/main/trace.jsonl
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    path = Path(sys.argv[1])
    if not path.is_file():
        print(f'trace not found: {path}', file=sys.stderr)
        return 2
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        seq = event.get('seq', '?')
        kind = event.get('kind', '?')
        call_id = event.get('call_id') or event.get('program_id') or event.get('run_id') or ''
        extra = []
        for key in ('tool', 'reason', 'approve', 'status', 'counts', 'first_call_id',
                    'grant_id', 'violations', 'duration_ms'):
            if key in event and event[key] not in (None, '', []):
                value = event[key]
                if isinstance(value, (list, dict)):
                    value = json.dumps(value, ensure_ascii=False)
                extra.append(f'{key}={value}')
        print(f'{seq:>3}  {kind:<38} {call_id:<16} {" ".join(extra)}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
