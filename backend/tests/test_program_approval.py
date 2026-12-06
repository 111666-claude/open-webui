"""Tests for the scoped, turn-bound program-approval kernel.

The kernel is ``backend/open_webui/utils/program_approval.py`` (stdlib-only).
It is loaded by path here so the suite runs both inside the full Open WebUI
environment (``pytest backend/tests/test_program_approval.py``) and in a bare
interpreter (``python3 backend/tests/test_program_approval.py``) without the
application dependency tree.  The recorded two-tool end-to-end check lives in
``verification/approval_program/approval_harness.py`` and is driven by
``verification/scripts/run_acceptance.py``.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any

KERNEL_PATH = Path(__file__).resolve().parents[1] / 'open_webui' / 'utils' / 'program_approval.py'

_spec = importlib.util.spec_from_file_location('program_approval_kernel_tests', KERNEL_PATH)
K = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
sys.modules[_spec.name] = K  # dataclasses resolve module-global annotations via sys.modules
_spec.loader.exec_module(K)  # type: ignore[union-attr]


class FakeClock:
    def __init__(self, start: float = 0.0):
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class CountingTool:
    """Minimal tool that counts real handler invocations."""

    def __init__(self, name: str = 'do_thing', rule: K.ParamRule | None = None,
                 fail: bool = False):
        self.name = name
        self.rule = rule or K.ParamRule(tool=name)
        self.fail = fail
        self.invocations = 0
        self.lock = threading.Lock()
        self.calls: list[K.Call] = []

    def invoke(self, call: K.Call, ctx: K.ExecutionContext) -> dict[str, Any]:
        with self.lock:
            self.invocations += 1
            self.calls.append(call)
        if self.fail:
            raise RuntimeError('tool boom')
        return {'ok': True, 'n': self.invocations}


def approved_session(calls: list[K.Call], rules: list[K.ParamRule] | None = None,
                     trace: K.Trace | None = None, clock=None, ttl: float | None = 600.0,
                     chat_id='chat-test', turn_id='turn-test') -> tuple[K.ApprovalSession, K.Grant]:
    session = K.ApprovalSession(chat_id=chat_id, turn_id=turn_id, trace=trace,
                                clock=clock or time.monotonic)
    session.submit(K.ApprovalRequest(
        program_id='prog-test', turn_id=turn_id, chat_id=chat_id, calls=calls,
        rules=rules if rules is not None else [K.ParamRule(tool=c.tool) for c in calls],
        ttl_seconds=ttl))
    grant = session.decide(K.ApprovalDecision(approved=True))
    assert grant is not None
    return session, grant


class TestFingerprintAndRules(unittest.TestCase):
    def test_fingerprint_is_order_insensitive_and_binds_identity(self) -> None:
        fp_a = K.call_fingerprint('read_record', {'path': 'a', 'n': 1})
        fp_b = K.call_fingerprint('read_record', {'n': 1, 'path': 'a'})
        self.assertEqual(fp_a, fp_b)
        self.assertNotEqual(fp_a, K.call_fingerprint('append_audit', {'path': 'a', 'n': 1}))
        self.assertNotEqual(fp_a, K.call_fingerprint('read_record', {'path': 'b', 'n': 1}))
        self.assertEqual(len(fp_a), 64)

    def test_path_within_prefix_blocks_traversal_and_absolute_paths(self) -> None:
        self.assertEqual(K.path_within_prefix('notes', 'notes/welcome.txt'), 'notes/welcome.txt')
        self.assertEqual(K.path_within_prefix('audit', 'audit/sub/../ledger.jsonl'),
                         'audit/ledger.jsonl')
        self.assertIsNone(K.path_within_prefix('audit', 'audit/../escape.txt'))
        self.assertIsNone(K.path_within_prefix('audit', '/etc/passwd'))
        self.assertIsNone(K.path_within_prefix('notes', '../notes/x'))
        self.assertIsNone(K.path_within_prefix('notes', 'notes/\x00evil'))
        self.assertIsNone(K.path_within_prefix('notes', ''))

    def test_param_rule_reports_all_bound_violations(self) -> None:
        rule = K.ParamRule(
            tool='append_audit', path_prefix='audit', max_lengths={'entry': 10},
            required_keys=frozenset({'path', 'entry'}),
            allowed_keys=frozenset({'path', 'entry'}),
            enums={'mode': ('append', 'replace')})
        problems = rule.violations({'path': 'audit/../x', 'entry': 'x' * 20, 'mode': 'delete',
                                     'extra': 1})
        joined = ' | '.join(problems)
        self.assertIn('outside the allowed parameter range', joined)
        self.assertIn('max length 10', joined)
        self.assertIn("must be one of ['append', 'replace']", joined)
        self.assertIn('unexpected arguments', joined)
        self.assertEqual(
            rule.violations({'path': 'audit/ok.jsonl', 'entry': 'short'}), [])

    def test_missing_required_key_is_reported(self) -> None:
        rule = K.ParamRule(tool='t', required_keys=frozenset({'path', 'entry'}))
        problems = rule.violations({'path': 'notes/x'})
        self.assertIn("missing required argument 'entry'", problems)

    def test_rule_requires_object_arguments(self) -> None:
        self.assertTrue(K.ParamRule(tool='t').violations(['not', 'an', 'object']))


class TestGrantLifecycle(unittest.TestCase):
    def test_rejected_approval_creates_no_grant(self) -> None:
        trace = K.Trace()
        session = K.ApprovalSession('c1', 't1', trace=trace)
        call = K.Call('a', 'tool', {})
        session.submit(K.ApprovalRequest('p', 't1', [call], [K.ParamRule(tool='tool')]))
        grant = session.decide(K.ApprovalDecision(approved=False, note='no'))
        self.assertIsNone(grant)
        self.assertIsNone(session.grant)
        self.assertTrue(any(e['kind'] == 'approval_decision' and e['approved'] is False
                            for e in trace.events))

    def test_approval_records_scoped_decision(self) -> None:
        trace = K.Trace()
        call = K.Call('a', 'read_record', {'path': 'notes/x.txt'})
        _, grant = approved_session([call], [K.ParamRule(tool='read_record', path_prefix='notes')],
                                     trace=trace)
        self.assertTrue(grant.is_valid())
        self.assertEqual(grant.plan_fingerprints, frozenset({call.fingerprint}))
        decision = next(e for e in trace.events if e['kind'] == 'approval_decision')
        self.assertTrue(decision['approved'])
        self.assertEqual(decision['scope_tools'], ['read_record'])

    def test_cancel_invalidates_immediately_and_is_idempotent(self) -> None:
        call = K.Call('a', 'tool', {})
        _, grant = approved_session([call])
        self.assertTrue(grant.cancel('stop'))
        self.assertFalse(grant.cancel('again'))
        self.assertIs(grant.state(), K.GrantState.CANCELLED)
        verdict = grant.evaluate(call)
        self.assertEqual(verdict.kind, 'deny')
        self.assertEqual(verdict.reason, 'grant_cancelled')

    def test_ttl_expiry_uses_injected_clock(self) -> None:
        clock = FakeClock()
        call = K.Call('a', 'tool', {})
        _, grant = approved_session([call], clock=clock, ttl=10.0)
        self.assertTrue(grant.is_valid())
        clock.advance(10.01)
        self.assertIs(grant.state(), K.GrantState.EXPIRED)
        self.assertEqual(grant.evaluate(call).reason, 'grant_expired')

    def test_approval_does_not_carry_between_sessions_or_turns(self) -> None:
        call = K.Call('a', 'tool', {})
        _, grant_a = approved_session([call], chat_id='chat-a', turn_id='turn-1')
        session_b = K.ApprovalSession('chat-b', 'turn-9')
        self.assertIsNone(session_b.grant)
        # The old grant is not reachable from the new session.
        self.assertIsNot(grant_a, session_b.grant)
        self.assertIsNone(getattr(K, 'GRANT_REGISTRY', None))


class TestExecutorExactlyOnce(unittest.TestCase):
    def _executor(self, tool: CountingTool, challenger=None, trace=None):
        trace = trace or K.Trace()
        return K.ProgramExecutor({'do_thing': tool}, trace, challenger=challenger), trace

    def test_sequential_redelivery_executes_action_once(self) -> None:
        tool = CountingTool()
        call = K.Call('c1', 'do_thing', {'q': 'x'})
        _, grant = approved_session([call], [tool.rule])
        executor, trace = self._executor(tool)
        report = executor.run([call, call], grant, run_id='r1')
        self.assertEqual(tool.invocations, 1)
        self.assertEqual(report.counts['executed'], 1)
        self.assertEqual(report.counts['duplicate_suppressed'], 1)
        self.assertEqual(len([e for e in trace.events if e['kind'] == 'tool_executed']), 1)

    def test_same_fingerprint_new_call_id_is_deduplicated(self) -> None:
        tool = CountingTool()
        first = K.Call('c1', 'do_thing', {'q': 'x'})
        retry = K.Call('c2', 'do_thing', {'q': 'x'})
        _, grant = approved_session([first, retry], [tool.rule])
        executor, _ = self._executor(tool)
        report = executor.run([first, retry], grant)
        self.assertEqual(tool.invocations, 1)
        self.assertEqual(report.counts['duplicate_suppressed'], 1)

    def test_concurrent_submissions_execute_once(self) -> None:
        tool = CountingTool()
        call = K.Call('c1', 'do_thing', {'q': 'x'})
        _, grant = approved_session([call], [tool.rule])
        executor, trace = self._executor(tool)
        ctx = K.ExecutionContext(run_id='conc', trace=trace)
        outcomes: list[K.CallOutcome] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(12)

        def worker() -> None:
            barrier.wait()
            try:
                outcomes.append(executor.execute_call(call, grant, ctx))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertFalse(errors)
        self.assertEqual(len(outcomes), 12)
        self.assertEqual(sum(o.status == 'executed' for o in outcomes), 1)
        self.assertEqual(sum(o.status == 'duplicate_suppressed' for o in outcomes), 11)
        self.assertEqual(tool.invocations, 1)

    def test_out_of_scope_call_is_rejected_by_challenger(self) -> None:
        rule = K.ParamRule(tool='do_thing', path_prefix='allowed')
        tool = CountingTool(rule=rule)
        good = K.Call('g1', 'do_thing', {'path': 'allowed/f.txt'})
        bad = K.Call('b1', 'do_thing', {'path': 'forbidden/f.txt'})
        _, grant = approved_session([good, bad], [rule])
        challenger = lambda call, verdict: K.ChallengeAnswer(False)  # noqa: E731
        executor, trace = self._executor(tool, challenger=challenger)
        report = executor.run([good, bad], grant)
        self.assertEqual(tool.invocations, 1)  # only the in-scope good call
        self.assertEqual(report.counts['denied'], 1)
        denied = [e for e in trace.events if e['kind'] == 'call_denied']
        self.assertEqual(denied[0]['reason'], 'challenge_rejected')

    def test_reask_approval_mints_one_shot_supplemental_grant(self) -> None:
        rule = K.ParamRule(tool='do_thing', max_lengths={'entry': 5})
        tool = CountingTool(rule=rule)
        call = K.Call('o1', 'do_thing', {'entry': 'too long indeed'})
        _, grant = approved_session([call], [rule])
        challenger = lambda c, v: K.ChallengeAnswer(True, note='user widens for this exact call')  # noqa: E731
        executor, trace = self._executor(tool, challenger=challenger)
        report = executor.run([call, call], grant)
        self.assertEqual(tool.invocations, 1)
        self.assertEqual(report.counts['executed'], 1)
        self.assertEqual(report.counts['duplicate_suppressed'], 1)
        authorized = [e for e in trace.events if e['kind'] == 'call_authorized']
        self.assertEqual(authorized[0]['grant_reason'], 'supplemental_grant')

    def test_tool_failure_is_reported_not_swallowed(self) -> None:
        tool = CountingTool(fail=True)
        call = K.Call('c1', 'do_thing', {})
        _, grant = approved_session([call], [tool.rule])
        executor, trace = self._executor(tool)
        report = executor.run([call], grant)
        self.assertEqual(report.status, 'failed')
        self.assertEqual(report.counts['failed'], 1)
        self.assertEqual(tool.invocations, 1)
        self.assertTrue(any(e['kind'] == 'tool_failed' for e in trace.events))

    def test_run_without_grant_goes_to_gate_and_denies(self) -> None:
        tool = CountingTool()
        call = K.Call('c1', 'do_thing', {})
        challenger = lambda c, v: K.ChallengeAnswer(False)  # noqa: E731
        executor, _ = self._executor(tool, challenger=challenger)
        report = executor.run([call], None)
        self.assertEqual(tool.invocations, 0)
        self.assertEqual(report.counts['denied'], 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
