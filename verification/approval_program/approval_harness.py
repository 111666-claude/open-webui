"""Hermetic end-to-end harness for the scoped program-approval kernel.

It drives the *real* production module
``backend/open_webui/utils/program_approval.py`` (loaded by path; the kernel is
stdlib-only) with two concrete side-effecting tools:

* ``read_record``  -- reads a file inside the sandbox ``notes/`` prefix (read);
* ``append_audit`` -- appends one JSON audit line inside the sandbox ``audit/``
  prefix (write).

The recorded program sequence is ``recorded_program.json``.  Every scenario
writes, under ``recordings/<scenario>/``:

* ``trace.jsonl``          -- kernel decision/execution events (append-only);
* ``tool_invocations.jsonl`` -- rows written by the tool implementations
  themselves, independent of the executor trace;
* ``sandbox/``             -- the tools' real filesystem side effects;
* ``report.json``          -- the executor's honest RunReport.

The ``verify_*`` checks read those artifacts back from disk and assert the
exact-once contract: every approved action executes exactly once, out-of-scope
calls are re-asked and either narrowly approved once or rejected with zero
side effects, cancellation/expiry invalidate the grant immediately, and a
later chat/turn starts with no reusable grant.

Used by ``verification/scripts/run_acceptance.py`` (bare ``python3``) and by
``backend/tests/test_program_approval.py``-style checks.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

HARNESS_DIR = Path(__file__).resolve().parent
VERIFICATION_DIR = HARNESS_DIR.parent
REPO_ROOT = VERIFICATION_DIR.parent
KERNEL_PATH = REPO_ROOT / 'backend' / 'open_webui' / 'utils' / 'program_approval.py'
RECORDED_PROGRAM_PATH = HARNESS_DIR / 'recorded_program.json'
RECORDINGS_DIR = HARNESS_DIR / 'recordings'

_KERNEL: Any = None


def load_kernel() -> Any:
    """Load the real production kernel module by file path (no package deps)."""
    global _KERNEL
    if _KERNEL is None:
        spec = importlib.util.spec_from_file_location('program_approval_kernel_under_test', KERNEL_PATH)
        if spec is None or spec.loader is None:  # pragma: no cover - defensive
            raise RuntimeError(f'cannot load kernel from {KERNEL_PATH}')
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module  # dataclasses resolve annotations via sys.modules
        spec.loader.exec_module(module)
        _KERNEL = module
    return _KERNEL


K = load_kernel()


# ---------------------------------------------------------------------------
# Independent tool-side ledger and sandbox
# ---------------------------------------------------------------------------


class FileToolLedger:
    """Thread-safe JSONL ledger written from inside the tool implementations."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._seq = 0

    def record(self, **row: Any) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            row = {'ledger_seq': self._seq, 'ts': time.time(), **row}
            with self.path.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(row, ensure_ascii=False, default=str) + '\n')
            return row

    @staticmethod
    def read(path: Path) -> list[dict[str, Any]]:
        return K.Trace.read_jsonl(path)


class Sandbox:
    """Per-scenario filesystem root for the two tools' real side effects."""

    def __init__(self, root: Path):
        self.root = Path(root)
        (self.root / 'notes').mkdir(parents=True, exist_ok=True)
        (self.root / 'audit').mkdir(parents=True, exist_ok=True)
        (self.root / 'notes' / 'welcome.txt').write_text(
            'WELCOME-MARKER approval-gate uid9\n', encoding='utf-8')
        (self.root / 'notes' / 'other.txt').write_text(
            'OTHER-MARKER approval-gate uid9\n', encoding='utf-8')


def _assert_resolved_under(target: Path, allowed_root: Path, raw: str) -> None:
    resolved = target.resolve()
    allowed = allowed_root.resolve()
    if resolved != allowed and allowed not in resolved.parents:
        raise PermissionError(f'path {raw!r} resolves outside {allowed}')


class ReadRecordTool:
    """Tool #1: read a record under the sandbox notes/ prefix."""

    name = 'read_record'

    def __init__(self, sandbox: Sandbox, ledger: FileToolLedger):
        self.sandbox = sandbox
        self.ledger = ledger
        self.rule = K.ParamRule(
            tool=self.name,
            path_arg='path',
            path_prefix='notes',
            required_keys=frozenset({'path'}),
            allowed_keys=frozenset({'path'}),
        )

    def invoke(self, call: K.Call, ctx: K.ExecutionContext) -> dict[str, Any]:
        raw = call.args['path']
        target = self.sandbox.root / raw
        _assert_resolved_under(target, self.sandbox.root / 'notes', raw)
        if not target.is_file():
            self.ledger.record(tool=self.name, call_id=call.id, fingerprint=call.fingerprint,
                               args=call.args, ok=False, turn_id=ctx.turn_id, run_id=ctx.run_id,
                               error='file not found')
            raise FileNotFoundError(raw)
        text = target.read_text(encoding='utf-8')
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]
        self.ledger.record(
            tool=self.name, call_id=call.id, fingerprint=call.fingerprint, args=call.args,
            ok=True, turn_id=ctx.turn_id, run_id=ctx.run_id,
            detail={'bytes': len(text.encode('utf-8')), 'content_sha256': digest,
                    'preview': text[:60]},
        )
        return {'path': raw, 'text': text, 'content_sha256': digest}


class AppendAuditTool:
    """Tool #2: append one JSON audit line under the sandbox audit/ prefix."""

    name = 'append_audit'

    def __init__(self, sandbox: Sandbox, ledger: FileToolLedger, max_entry_len: int = 120):
        self.sandbox = sandbox
        self.ledger = ledger
        self.max_entry_len = max_entry_len
        self.rule = K.ParamRule(
            tool=self.name,
            path_arg='path',
            path_prefix='audit',
            max_lengths={'entry': max_entry_len},
            required_keys=frozenset({'path', 'entry'}),
            allowed_keys=frozenset({'path', 'entry'}),
        )

    def invoke(self, call: K.Call, ctx: K.ExecutionContext) -> dict[str, Any]:
        raw = call.args['path']
        entry = call.args['entry']
        target = self.sandbox.root / raw
        _assert_resolved_under(target, self.sandbox.root / 'audit', raw)
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({'ts': time.time(), 'entry': entry}, ensure_ascii=False)
        with target.open('a', encoding='utf-8') as handle:
            handle.write(line + '\n')
        line_count = sum(1 for _ in target.open('r', encoding='utf-8'))
        self.ledger.record(
            tool=self.name, call_id=call.id, fingerprint=call.fingerprint, args=call.args,
            ok=True, turn_id=ctx.turn_id, run_id=ctx.run_id,
            detail={'file': raw, 'line': line_count, 'entry_len': len(entry)},
        )
        return {'file': raw, 'line': line_count, 'entry_len': len(entry)}


class ScriptedChallenger:
    """Deterministic stand-in for the human re-ask decision in a recorded run."""

    def __init__(self, decisions: dict[str, bool] | None = None, default: bool = False,
                 approver: str = 'scripted-user'):
        self.decisions = dict(decisions or {})
        self.default = default
        self.approver = approver
        self.asks: list[dict[str, Any]] = []

    def __call__(self, call: K.Call, verdict: K.Verdict) -> K.ChallengeAnswer:
        approve = self.decisions.get(call.id, self.default)
        self.asks.append({'call_id': call.id, 'reason': verdict.reason,
                          'violations': list(verdict.violations), 'approve': approve})
        return K.ChallengeAnswer(
            approve=approve,
            note='scripted human decision captured by the verification harness',
            approver=self.approver,
        )


class FakeClock:
    """Deterministic monotonic clock for TTL/timeout scenarios."""

    def __init__(self, start: float = 1000.0):
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


# ---------------------------------------------------------------------------
# Scenario reporting and disk-backed cross-checks
# ---------------------------------------------------------------------------


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ''


@dataclass
class ScenarioResult:
    name: str
    passed: bool
    checks: list[Check] = field(default_factory=list)
    summary: str = ''
    error: str | None = None
    artifacts: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            'scenario': self.name,
            'passed': self.passed,
            'summary': self.summary,
            'error': self.error,
            'checks': [{'name': c.name, 'ok': c.ok, 'detail': c.detail} for c in self.checks],
            'artifacts': self.artifacts,
        }


def _events(trace_rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [row for row in trace_rows if row.get('kind') == kind]


def _ledger_for(ledger_rows: list[dict[str, Any]], fingerprint: str) -> list[dict[str, Any]]:
    return [row for row in ledger_rows if row.get('fingerprint') == fingerprint]


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + '\n',
                    encoding='utf-8')


def _fresh_scenario_dir(name: str) -> Path:
    sdir = RECORDINGS_DIR / name
    if sdir.exists():
        shutil.rmtree(sdir)
    sdir.mkdir(parents=True)
    return sdir


def _load_recorded_program() -> dict[str, Any]:
    return json.loads(RECORDED_PROGRAM_PATH.read_text(encoding='utf-8'))


# ---------------------------------------------------------------------------
# Scenario 1: main two-tool recorded program with rejection + duplicates
# ---------------------------------------------------------------------------


def scenario_main() -> ScenarioResult:
    name = 'main'
    sdir = _fresh_scenario_dir(name)
    recording = _load_recorded_program()
    calls = [K.Call(id=item['id'], tool=item['tool'], args=item['args'], index=item['index'])
             for item in recording['sequence']]

    trace = K.Trace(sdir / 'trace.jsonl')
    ledger = FileToolLedger(sdir / 'tool_invocations.jsonl')
    sandbox = Sandbox(sdir / 'sandbox')
    tools = {
        'read_record': ReadRecordTool(sandbox, ledger),
        'append_audit': AppendAuditTool(sandbox, ledger),
    }

    session = K.ApprovalSession(chat_id='chat-uid9-main', turn_id='turn-main', trace=trace)
    session.submit(K.ApprovalRequest(
        program_id=recording['program_id'], turn_id='turn-main', chat_id='chat-uid9-main',
        calls=calls, rules=[tool.rule for tool in tools.values()], ttl_seconds=600.0,
        summary='approve the bounded two-tool recorded program'))
    grant = session.decide(K.ApprovalDecision(
        approved=True, approver='user', note='approve tools + parameter ranges shown in the program'))

    challenger = ScriptedChallenger({'call-003': False})
    executor = K.ProgramExecutor(tools, trace, challenger=challenger, ledger=ledger)
    report = executor.run(calls, grant, run_id='run-main', program_id=recording['program_id'])

    _write_json(sdir / 'program.replayed.json', recording)
    _write_json(sdir / 'report.json', report.to_dict())

    # ---- independent cross-check: re-read every recording from disk ----
    trace_rows = K.Trace.read_jsonl(sdir / 'trace.jsonl')
    ledger_rows = FileToolLedger.read(sdir / 'tool_invocations.jsonl')

    fp_read = K.call_fingerprint('read_record', {'path': 'notes/welcome.txt'})
    fp_append = K.call_fingerprint(
        'append_audit', {'path': 'audit/ledger.jsonl', 'entry': 'approved action: append audit line'})
    fp_escape = K.call_fingerprint(
        'append_audit', {'path': 'audit/../escape.txt', 'entry': 'attempted traversal write'})

    exec_events = _events(trace_rows, 'tool_executed')
    dup_events = _events(trace_rows, 'call_duplicate_suppressed')
    challenge_req = _events(trace_rows, 'approval_challenge_requested')
    challenge_ans = _events(trace_rows, 'approval_challenge_answered')
    denied_events = _events(trace_rows, 'call_denied')
    finished = _events(trace_rows, 'run_finished')

    business_ledger = sdir / 'sandbox' / 'audit' / 'ledger.jsonl'
    business_rows = [json.loads(line) for line in business_ledger.read_text(encoding='utf-8').splitlines()
                     if line.strip()] if business_ledger.exists() else []
    escape_file = sdir / 'sandbox' / 'escape.txt'

    checks = [
        Check('recorded_sequence_uses_exactly_two_tools',
              {c.tool for c in calls} == {'read_record', 'append_audit'}
              and set(tools) == {'read_record', 'append_audit'},
              f"tools={sorted({c.tool for c in calls})}"),
        Check('approved_read_action_executed_exactly_once',
              len(_ledger_for(ledger_rows, fp_read)) == 1
              and len([e for e in exec_events if e.get('fingerprint') == fp_read]) == 1,
              f"ledger_rows={len(_ledger_for(ledger_rows, fp_read))} "
              f"exec_events={len([e for e in exec_events if e.get('fingerprint') == fp_read])}"),
        Check('approved_append_action_executed_exactly_once',
              len(_ledger_for(ledger_rows, fp_append)) == 1
              and len([e for e in exec_events if e.get('fingerprint') == fp_append]) == 1
              and len(business_rows) == 1
              and business_rows[0]['entry'] == 'approved action: append audit line',
              f"ledger_rows={len(_ledger_for(ledger_rows, fp_append))} "
              f"business_lines={len(business_rows)}"),
        Check('out_of_range_traversal_was_reasked_and_rejected',
              len(challenge_req) == 1 and challenge_req[0].get('call_id') == 'call-003'
              and challenge_req[0].get('reason') == 'parameter_out_of_range'
              and any('outside the allowed parameter range' in v for v in challenge_req[0].get('violations', []))
              and challenge_ans[0].get('approve') is False
              and any(e.get('call_id') == 'call-003' for e in denied_events)
              and len(_ledger_for(ledger_rows, fp_escape)) == 0
              and not escape_file.exists(),
              f"challenges={[(e['call_id'], e['reason']) for e in challenge_req]} "
              f"escape_ledger={len(_ledger_for(ledger_rows, fp_escape))} "
              f"escape_file_exists={escape_file.exists()}"),
        Check('redelivered_read_action_suppressed_not_reexecuted',
              len(dup_events) == 2
              and {e.get('call_id') for e in dup_events} == {'call-001', 'call-004'}
              and all(e.get('first_call_id') == 'call-001' for e in dup_events)
              and len([r for r in ledger_rows if r.get('tool') == 'read_record']) == 1,
              f"duplicate_events={[(e['call_id'], e.get('first_call_id')) for e in dup_events]} "
              f"read_ledger_rows={len([r for r in ledger_rows if r.get('tool') == 'read_record'])}"),
        Check('trace_and_tool_ledger_correlate_one_to_one',
              all(any(r.get('fingerprint') == e.get('fingerprint') and r.get('ok') is True
                      for r in ledger_rows) for e in exec_events)
              and len(exec_events) == len([r for r in ledger_rows if r.get('ok')]),
              f"exec_events={len(exec_events)} ok_ledger_rows={len([r for r in ledger_rows if r.get('ok')])}"),
        Check('run_report_honestly_reports_denials_instead_of_fake_success',
              report.status == 'completed_with_denials'
              and report.counts == {'executed': 2, 'duplicate_suppressed': 2, 'denied': 1,
                                    'failed': 0, 'not_run': 0}
              and bool(finished) and finished[-1].get('status') == 'completed_with_denials',
              f"report_status={report.status} counts={report.counts}"),
    ]
    passed = all(c.ok for c in checks)
    return ScenarioResult(
        name=name, passed=passed, checks=checks,
        summary=(f"executed={report.counts['executed']} "
                 f"duplicates_suppressed={report.counts['duplicate_suppressed']} "
                 f"denied={report.counts['denied']}"),
        artifacts={'dir': str(sdir), 'trace': str(sdir / 'trace.jsonl'),
                   'tool_ledger': str(sdir / 'tool_invocations.jsonl'),
                   'report': str(sdir / 'report.json'),
                   'program': str(RECORDED_PROGRAM_PATH)},
    )


# ---------------------------------------------------------------------------
# Scenario 2: out-of-range call is re-asked and narrowly approved once
# ---------------------------------------------------------------------------


def scenario_reask_approve() -> ScenarioResult:
    name = 'reask_approve'
    sdir = _fresh_scenario_dir(name)
    overlong_entry = 'z' * 160
    overlong_args = {'path': 'audit/ledger.jsonl', 'entry': overlong_entry}
    calls = [
        K.Call(id='r1', tool='append_audit', index=0, args=dict(overlong_args)),
        # Redelivery of the same call record (same id and exact fingerprint).
        K.Call(id='r1', tool='append_audit', index=1, args=dict(overlong_args)),
    ]

    trace = K.Trace(sdir / 'trace.jsonl')
    ledger = FileToolLedger(sdir / 'tool_invocations.jsonl')
    sandbox = Sandbox(sdir / 'sandbox')
    tools = {'append_audit': AppendAuditTool(sandbox, ledger)}

    session = K.ApprovalSession(chat_id='chat-reask', turn_id='turn-reask', trace=trace)
    session.submit(K.ApprovalRequest(
        program_id='program-reask-approve', turn_id='turn-reask', chat_id='chat-reask',
        calls=calls, rules=[tools['append_audit'].rule], ttl_seconds=600.0))
    grant = session.decide(K.ApprovalDecision(approved=True, note='approve bounded program'))

    challenger = ScriptedChallenger({'r1': True})
    executor = K.ProgramExecutor(tools, trace, challenger=challenger, ledger=ledger)
    report = executor.run(calls, grant, run_id='run-reask', program_id='program-reask-approve')
    _write_json(sdir / 'program.json', [c.public() for c in calls])
    _write_json(sdir / 'report.json', report.to_dict())

    trace_rows = K.Trace.read_jsonl(sdir / 'trace.jsonl')
    ledger_rows = FileToolLedger.read(sdir / 'tool_invocations.jsonl')
    fp = K.call_fingerprint('append_audit', {'path': 'audit/ledger.jsonl', 'entry': overlong_entry})
    challenge_req = _events(trace_rows, 'approval_challenge_requested')
    challenge_ans = _events(trace_rows, 'approval_challenge_answered')
    exec_events = [e for e in _events(trace_rows, 'tool_executed') if e.get('fingerprint') == fp]
    dup_events = [e for e in _events(trace_rows, 'call_duplicate_suppressed') if e.get('fingerprint') == fp]
    business = sdir / 'sandbox' / 'audit' / 'ledger.jsonl'
    business_rows = [json.loads(line) for line in business.read_text(encoding='utf-8').splitlines()
                     if line.strip()] if business.exists() else []

    checks = [
        Check('over_length_argument_triggers_reask_with_range_reason',
              len(challenge_req) == 1 and challenge_req[0]['reason'] == 'parameter_out_of_range'
              and any('max length 120' in v for v in challenge_req[0]['violations']),
              str(challenge_req[0].get('violations') if challenge_req else None)),
        Check('human_approves_exact_call_and_supplemental_grant_is_used',
              challenge_ans[0]['approve'] is True
              and any(e.get('grant_reason') == 'supplemental_grant' for e in _events(trace_rows, 'call_authorized')),
              f"answer={challenge_ans[0]['approve'] if challenge_ans else None}"),
        Check('supplementally_approved_action_runs_exactly_once',
              len(_ledger_for(ledger_rows, fp)) == 1 and len(exec_events) == 1
              and len(business_rows) == 1 and len(business_rows[0]['entry']) == 160,
              f"ledger={len(_ledger_for(ledger_rows, fp))} exec={len(exec_events)} business={len(business_rows)}"),
        Check('redelivery_after_supplemental_approval_is_duplicate',
              len(dup_events) == 1 and report.counts['duplicate_suppressed'] == 1
              and len(_ledger_for(ledger_rows, fp)) == 1,
              f"dup_events={len(dup_events)} counts={report.counts}"),
    ]
    passed = all(c.ok for c in checks)
    return ScenarioResult(name, passed, checks,
                          summary=f"executed={report.counts['executed']} duplicate={report.counts['duplicate_suppressed']}",
                          artifacts={'dir': str(sdir), 'trace': str(sdir / 'trace.jsonl'),
                                     'tool_ledger': str(sdir / 'tool_invocations.jsonl'),
                                     'report': str(sdir / 'report.json')})


# ---------------------------------------------------------------------------
# Scenario 3: user cancel invalidates the grant immediately
# ---------------------------------------------------------------------------


def scenario_cancel() -> ScenarioResult:
    name = 'cancel'
    sdir = _fresh_scenario_dir(name)
    calls = [
        K.Call(id='k1', tool='read_record', index=0, args={'path': 'notes/welcome.txt'}),
        K.Call(id='k2', tool='append_audit', index=1,
               args={'path': 'audit/ledger.jsonl', 'entry': 'cancel scenario append'}),
        K.Call(id='k3', tool='read_record', index=2, args={'path': 'notes/other.txt'}),
    ]
    trace = K.Trace(sdir / 'trace.jsonl')
    ledger = FileToolLedger(sdir / 'tool_invocations.jsonl')
    sandbox = Sandbox(sdir / 'sandbox')
    tools = {'read_record': ReadRecordTool(sandbox, ledger),
             'append_audit': AppendAuditTool(sandbox, ledger)}

    session = K.ApprovalSession(chat_id='chat-cancel', turn_id='turn-cancel', trace=trace)
    session.submit(K.ApprovalRequest(
        program_id='program-cancel', turn_id='turn-cancel', chat_id='chat-cancel',
        calls=calls, rules=[tool.rule for tool in tools.values()], ttl_seconds=600.0))
    grant = session.decide(K.ApprovalDecision(approved=True))

    def on_event(event: dict[str, Any]) -> None:
        # The user hits cancel while the first approved action is finishing.
        if event.get('kind') == 'tool_executed' and event.get('call_id') == 'k1':
            if grant.cancel('user cancelled the program run'):
                trace.record('grant_cancelled', grant_id=grant.id, reason=grant.cancel_reason)

    executor = K.ProgramExecutor(tools, trace, ledger=ledger, on_event=on_event)
    report = executor.run(calls, grant, run_id='run-cancel', program_id='program-cancel')
    _write_json(sdir / 'report.json', report.to_dict())

    trace_rows = K.Trace.read_jsonl(sdir / 'trace.jsonl')
    ledger_rows = FileToolLedger.read(sdir / 'tool_invocations.jsonl')
    fp_k1 = K.call_fingerprint('read_record', {'path': 'notes/welcome.txt'})
    fp_k2 = K.call_fingerprint('append_audit', {'path': 'audit/ledger.jsonl',
                                                'entry': 'cancel scenario append'})
    fp_k3 = K.call_fingerprint('read_record', {'path': 'notes/other.txt'})
    business = sdir / 'sandbox' / 'audit' / 'ledger.jsonl'

    checks = [
        Check('cancel_event_recorded_and_grant_state_cancelled',
              any(e.get('kind') == 'grant_cancelled' for e in trace_rows)
              and grant.state() is K.GrantState.CANCELLED,
              f"grant_state={grant.state().value}"),
        Check('next_call_sees_grant_cancelled_and_run_aborts',
              any(e.get('kind') == 'grant_invalid' and e.get('reason') == 'grant_cancelled'
                  for e in trace_rows)
              and any(e.get('kind') == 'run_aborted' and e.get('reason') == 'grant_cancelled'
                      for e in trace_rows)
              and report.aborted and report.abort_reason == 'grant_cancelled',
              f"report_status={report.status} abort={report.abort_reason}"),
        Check('only_the_action_before_cancel_executed',
              len(_ledger_for(ledger_rows, fp_k1)) == 1
              and len(_ledger_for(ledger_rows, fp_k2)) == 0
              and len(_ledger_for(ledger_rows, fp_k3)) == 0
              and (not business.exists() or business.read_text(encoding='utf-8').strip() == ''),
              f"k1={len(_ledger_for(ledger_rows, fp_k1))} k2={len(_ledger_for(ledger_rows, fp_k2))} "
              f"k3={len(_ledger_for(ledger_rows, fp_k3))}"),
        Check('remaining_steps_marked_not_run',
              {o.call_id: o.status for o in report.outcomes}.get('k3') == 'not_run'
              and {o.call_id: o.status for o in report.outcomes}.get('k2') == 'denied',
              str({o.call_id: o.status for o in report.outcomes})),
    ]
    passed = all(c.ok for c in checks)
    return ScenarioResult(name, passed, checks,
                          summary=f"status={report.status} counts={report.counts}",
                          artifacts={'dir': str(sdir), 'trace': str(sdir / 'trace.jsonl'),
                                     'tool_ledger': str(sdir / 'tool_invocations.jsonl'),
                                     'report': str(sdir / 'report.json')})


# ---------------------------------------------------------------------------
# Scenario 4: TTL expiry invalidates the grant (deterministic fake clock)
# ---------------------------------------------------------------------------


def scenario_timeout() -> ScenarioResult:
    name = 'timeout'
    sdir = _fresh_scenario_dir(name)
    clock = FakeClock(start=1000.0)
    calls = [
        K.Call(id='t1', tool='read_record', index=0, args={'path': 'notes/welcome.txt'}),
        K.Call(id='t2', tool='append_audit', index=1,
               args={'path': 'audit/ledger.jsonl', 'entry': 'after ttl expiry'}),
    ]
    trace = K.Trace(sdir / 'trace.jsonl')
    ledger = FileToolLedger(sdir / 'tool_invocations.jsonl')
    sandbox = Sandbox(sdir / 'sandbox')
    tools = {'read_record': ReadRecordTool(sandbox, ledger),
             'append_audit': AppendAuditTool(sandbox, ledger)}

    session = K.ApprovalSession(chat_id='chat-timeout', turn_id='turn-timeout',
                                trace=trace, clock=clock)
    session.submit(K.ApprovalRequest(
        program_id='program-timeout', turn_id='turn-timeout', chat_id='chat-timeout',
        calls=calls, rules=[tool.rule for tool in tools.values()], ttl_seconds=10.0))
    grant = session.decide(K.ApprovalDecision(approved=True))

    def on_event(event: dict[str, Any]) -> None:
        if event.get('kind') == 'tool_executed' and event.get('call_id') == 't1':
            clock.advance(11.0)  # beyond the 10s TTL before the next call
            trace.record('clock_advanced', seconds=11.0, now=clock.value)

    executor = K.ProgramExecutor(tools, trace, ledger=ledger, on_event=on_event)
    report = executor.run(calls, grant, run_id='run-timeout', program_id='program-timeout')
    _write_json(sdir / 'report.json', report.to_dict())

    trace_rows = K.Trace.read_jsonl(sdir / 'trace.jsonl')
    ledger_rows = FileToolLedger.read(sdir / 'tool_invocations.jsonl')
    fp_t1 = K.call_fingerprint('read_record', {'path': 'notes/welcome.txt'})
    fp_t2 = K.call_fingerprint('append_audit', {'path': 'audit/ledger.jsonl',
                                                'entry': 'after ttl expiry'})
    business = sdir / 'sandbox' / 'audit' / 'ledger.jsonl'

    checks = [
        Check('expiry_transitions_grant_to_expired',
              grant.state() is K.GrantState.EXPIRED, f"grant_state={grant.state().value}"),
        Check('call_after_ttl_is_denied_and_run_aborts',
              any(e.get('kind') == 'grant_invalid' and e.get('reason') == 'grant_expired'
                  for e in trace_rows)
              and any(e.get('kind') == 'run_aborted' and e.get('reason') == 'grant_expired'
                      for e in trace_rows)
              and report.aborted and report.abort_reason == 'grant_expired',
              f"status={report.status}"),
        Check('no_action_executes_after_timeout',
              len(_ledger_for(ledger_rows, fp_t1)) == 1
              and len(_ledger_for(ledger_rows, fp_t2)) == 0
              and (not business.exists() or business.read_text(encoding='utf-8').strip() == ''),
              f"t1={len(_ledger_for(ledger_rows, fp_t1))} t2={len(_ledger_for(ledger_rows, fp_t2))}"),
    ]
    passed = all(c.ok for c in checks)
    return ScenarioResult(name, passed, checks,
                          summary=f"status={report.status} counts={report.counts}",
                          artifacts={'dir': str(sdir), 'trace': str(sdir / 'trace.jsonl'),
                                     'tool_ledger': str(sdir / 'tool_invocations.jsonl'),
                                     'report': str(sdir / 'report.json')})


# ---------------------------------------------------------------------------
# Scenario 5: approval never extends to a later chat/turn
# ---------------------------------------------------------------------------


def scenario_turn_scope() -> ScenarioResult:
    name = 'turn_scope'
    sdir = _fresh_scenario_dir(name)
    trace_a = K.Trace(sdir / 'trace_turn_a.jsonl')
    trace_b = K.Trace(sdir / 'trace_turn_b.jsonl')
    ledger = FileToolLedger(sdir / 'tool_invocations.jsonl')
    sandbox = Sandbox(sdir / 'sandbox')
    tools = {'read_record': ReadRecordTool(sandbox, ledger),
             'append_audit': AppendAuditTool(sandbox, ledger)}

    shared_calls = [
        K.Call(id='s1', tool='read_record', index=0, args={'path': 'notes/welcome.txt'}),
        K.Call(id='s2', tool='append_audit', index=1,
               args={'path': 'audit/ledger.jsonl', 'entry': 'turn-1 approved append'}),
    ]

    # Turn 1 in chat A: explicit program approval.
    session_a = K.ApprovalSession(chat_id='chat-scope-a', turn_id='turn-1', trace=trace_a)
    session_a.submit(K.ApprovalRequest(
        program_id='program-scope', turn_id='turn-1', chat_id='chat-scope-a',
        calls=shared_calls, rules=[tool.rule for tool in tools.values()], ttl_seconds=600.0))
    grant_a = session_a.decide(K.ApprovalDecision(approved=True, note='approval in chat A turn 1'))
    executor_a = K.ProgramExecutor(tools, trace_a, ledger=ledger)
    report_a = executor_a.run(
        shared_calls, grant_a, run_id='scope-a', program_id='program-scope',
        ctx=K.ExecutionContext(run_id='scope-a', trace=trace_a, ledger=ledger,
                               turn_id='turn-1', chat_id='chat-scope-a'))
    _write_json(sdir / 'report_turn_a.json', report_a.to_dict())

    # A later chat (different chat id, different turn): no approval exists.
    session_b = K.ApprovalSession(chat_id='chat-later', turn_id='turn-9', trace=trace_b)
    challenger_b = ScriptedChallenger({}, default=False)  # the new-chat user declines
    executor_b = K.ProgramExecutor(tools, trace_b, challenger=challenger_b, ledger=ledger)
    report_b = executor_b.run(
        shared_calls, None, run_id='scope-b', program_id='program-scope',
        ctx=K.ExecutionContext(run_id='scope-b', trace=trace_b, ledger=ledger,
                               turn_id='turn-9', chat_id='chat-later'))
    _write_json(sdir / 'report_turn_b.json', report_b.to_dict())

    rows_a = K.Trace.read_jsonl(sdir / 'trace_turn_a.jsonl')
    rows_b = K.Trace.read_jsonl(sdir / 'trace_turn_b.jsonl')
    ledger_rows = FileToolLedger.read(sdir / 'tool_invocations.jsonl')
    rows_turn1 = [r for r in ledger_rows if r.get('turn_id') == 'turn-1']
    rows_turn9 = [r for r in ledger_rows if r.get('turn_id') == 'turn-9']

    checks = [
        Check('first_chat_turn_executes_both_approved_actions',
              report_a.status == 'completed' and report_a.counts['executed'] == 2
              and len(rows_turn1) == 2
              and any(e.get('kind') == 'approval_decision' and e.get('approved') is True
                      for e in rows_a),
              f"report_a={report_a.status} ledger_turn1={len(rows_turn1)}"),
        Check('later_chat_has_no_grant_and_does_not_reuse_the_old_one',
              session_b.grant is None and session_a.grant is not None
              and session_a.grant.id != (session_b.grant.id if session_b.grant else None)
              and not any(e.get('kind') == 'approval_decision' for e in rows_b),
              f"session_b_grant={session_b.grant} grant_a={session_a.grant.id if session_a.grant else None}"),
        Check('later_chat_calls_go_through_approval_gate_and_are_denied',
              len(_events(rows_b, 'approval_challenge_requested')) == 2
              and all(e.get('reason') == 'no_active_grant'
                      for e in _events(rows_b, 'approval_challenge_requested'))
              and all(e.get('approve') is False for e in _events(rows_b, 'approval_challenge_answered'))
              and report_b.counts['denied'] == 2 and report_b.counts['executed'] == 0,
              f"report_b={report_b.status} counts={report_b.counts}"),
        Check('no_tool_execution_is_attributed_to_the_later_chat',
              len(rows_turn9) == 0 and len(ledger_rows) == 2,
              f"ledger_turn9={len(rows_turn9)} total_ledger={len(ledger_rows)}"),
    ]
    passed = all(c.ok for c in checks)
    return ScenarioResult(name, passed, checks,
                          summary=f"turn1 executed={report_a.counts['executed']}; "
                                  f"later-chat executed={report_b.counts['executed']} denied={report_b.counts['denied']}",
                          artifacts={'dir': str(sdir), 'trace_a': str(sdir / 'trace_turn_a.jsonl'),
                                     'trace_b': str(sdir / 'trace_turn_b.jsonl'),
                                     'tool_ledger': str(sdir / 'tool_invocations.jsonl')})


# ---------------------------------------------------------------------------
# Scenario 6: concurrent duplicate submissions still execute the action once
# ---------------------------------------------------------------------------


def scenario_concurrency() -> ScenarioResult:
    name = 'concurrency'
    sdir = _fresh_scenario_dir(name)
    trace = K.Trace(sdir / 'trace_concurrency.jsonl')
    ledger = FileToolLedger(sdir / 'tool_invocations.jsonl')
    sandbox = Sandbox(sdir / 'sandbox')
    read_tool = ReadRecordTool(sandbox, ledger)
    tools = {'read_record': read_tool}

    call = K.Call(id='cc1', tool='read_record', index=0, args={'path': 'notes/welcome.txt'})
    session = K.ApprovalSession(chat_id='chat-conc', turn_id='turn-conc', trace=trace)
    session.submit(K.ApprovalRequest(
        program_id='program-conc', turn_id='turn-conc', chat_id='chat-conc',
        calls=[call], rules=[read_tool.rule], ttl_seconds=600.0))
    grant = session.decide(K.ApprovalDecision(approved=True))

    executor = K.ProgramExecutor(tools, trace, ledger=ledger)
    ctx = K.ExecutionContext(run_id='run-conc', trace=trace, ledger=ledger,
                             turn_id='turn-conc', chat_id='chat-conc')
    outcomes: list[K.CallOutcome] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    barrier = threading.Barrier(16)

    def worker() -> None:
        barrier.wait()
        try:
            outcome = executor.execute_call(call, grant, ctx)
            with lock:
                outcomes.append(outcome)
        except BaseException as exc:  # noqa: BLE001 - captured for the check
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    _write_json(sdir / 'concurrency_outcomes.json',
                [o.to_dict() for o in sorted(outcomes, key=lambda o: o.call_id)])
    trace_rows = K.Trace.read_jsonl(sdir / 'trace_concurrency.jsonl')
    ledger_rows = FileToolLedger.read(sdir / 'tool_invocations.jsonl')
    fp = call.fingerprint
    executed = [o for o in outcomes if o.status == 'executed']
    duplicates = [o for o in outcomes if o.status == 'duplicate_suppressed']

    checks = [
        Check('all_16_threads_returned_without_error', len(errors) == 0 and len(outcomes) == 16,
              f"outcomes={len(outcomes)} errors={[type(e).__name__ for e in errors]}"),
        Check('exactly_one_thread_executes_the_approved_action',
              len(executed) == 1 and len(_ledger_for(ledger_rows, fp)) == 1
              and len([e for e in _events(trace_rows, 'tool_executed') if e.get('fingerprint') == fp]) == 1
              and grant.executed_count() == 1,
              f"executed_outcomes={len(executed)} ledger_rows={len(_ledger_for(ledger_rows, fp))} "
              f"grant_executed={grant.executed_count()}"),
        Check('remaining_concurrent_deliveries_are_deduplicated',
              len(duplicates) == 15, f"duplicate_outcomes={len(duplicates)}"),
    ]
    passed = all(c.ok for c in checks)
    return ScenarioResult(name, passed, checks,
                          summary=f"executed=1 duplicate_suppressed={len(duplicates)} threads=16",
                          error='; '.join(f'{type(e).__name__}: {e}' for e in errors) or None,
                          artifacts={'dir': str(sdir), 'trace': str(sdir / 'trace_concurrency.jsonl'),
                                     'tool_ledger': str(sdir / 'tool_invocations.jsonl'),
                                     'outcomes': str(sdir / 'concurrency_outcomes.json')})


SCENARIOS: list[Callable[[], ScenarioResult]] = [
    scenario_main,
    scenario_reask_approve,
    scenario_cancel,
    scenario_timeout,
    scenario_turn_scope,
    scenario_concurrency,
]


def all_scenarios() -> list[ScenarioResult]:
    results: list[ScenarioResult] = []
    for factory in SCENARIOS:
        try:
            results.append(factory())
        except Exception as exc:  # noqa: BLE001 - report harness failures as scenario failures
            sdir = RECORDINGS_DIR / factory.__name__
            results.append(ScenarioResult(
                name=factory.__name__, passed=False,
                checks=[Check('scenario_executed', False, f'{type(exc).__name__}: {exc}')],
                summary='scenario raised',
                error=traceback.format_exc(),
                artifacts={'dir': str(sdir)}))
    return results


if __name__ == '__main__':
    results = all_scenarios()
    for result in results:
        print(f'[{"PASS" if result.passed else "FAIL"}] {result.name} — {result.summary}')
        for check in result.checks:
            print(f'    [{"ok" if check.ok else "XX"}] {check.name}: {check.detail}')
        if result.error:
            print(result.error)
    raise SystemExit(0 if all(r.passed for r in results) else 1)
