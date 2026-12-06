"""Scoped, turn-bound approval for a programmatic sequence of tool calls.

The failure this module closes
------------------------------
An assistant runner asks the user to approve a whole *program* -- an ordered
sequence of tool calls -- but the decision is only carried as a coarse
"approved" envelope.  Every call inside the program then re-enters the ordinary
per-call approval gate and comes back as ``needs approval`` (pending) or is
rejected.  The runner treats those responses as ordinary tool results, so the
turn finishes looking successful while the approved side effects never happen
(or the same action is executed more than once).

The fix is to compile the user's decision into an in-memory :class:`Grant`
that the executor enforces *inside the same program run*:

* an explicit tool allow-list and per-tool parameter bounds (:class:`ParamRule`),
  so "approve the program" is never a blank check;
* the exact approved program actions bound by a canonical fingerprint;
* a lifetime (TTL deadline) and a cancel token -- cancellation and expiry
  invalidate the grant immediately, before any further call is executed;
* an atomic exactly-once claim per action fingerprint, so a redelivered or
  retried call is suppressed instead of running twice;
* a challenge hook for calls outside the granted scope: the caller asks the
  human again (the answer may mint a one-shot supplemental grant bound to that
  exact fingerprint) or denies;
* no persistence and no global registry -- a grant lives in one
  :class:`ApprovalSession` (one chat turn) and is never visible to a later
  chat or turn.

The module is stdlib-only so the same kernel is imported by the Open WebUI
test suite and loaded directly by the hermetic verification harness in
``verification/approval_program/`` without the heavy application dependency
tree.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Protocol

__all__ = [
    'ApprovalDecision',
    'ApprovalRequest',
    'ApprovalSession',
    'Call',
    'ChallengeAnswer',
    'ExecutionContext',
    'Grant',
    'GrantState',
    'ParamRule',
    'ProgramExecutor',
    'RunReport',
    'CallOutcome',
    'Trace',
    'Tool',
    'Verdict',
    'call_fingerprint',
    'canonical_json',
    'new_id',
    'path_within_prefix',
]


# ---------------------------------------------------------------------------
# Canonical identity of a tool action
# ---------------------------------------------------------------------------


def canonical_json(value: Any) -> str:
    """Deterministic JSON encoding used for fingerprints and scope digests."""
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)


def call_fingerprint(tool: str, args: dict[str, Any]) -> str:
    """Stable identity of one exact tool action (tool name + exact arguments)."""
    return hashlib.sha256(canonical_json({'tool': tool, 'args': args}).encode('utf-8')).hexdigest()


def new_id(prefix: str) -> str:
    return f'{prefix}_{uuid.uuid4().hex[:12]}'


def path_within_prefix(prefix: str, raw_path: str) -> str | None:
    """Lexically check that a sandbox-relative path stays under ``prefix``.

    No filesystem access: this classifies a call at approval time, before the
    tool runs.  Returns the normalized path when contained, else ``None``.
    Absolute paths and NUL bytes are always rejected; ``a/../b`` is normalized
    and therefore cannot escape through ``..``.
    """
    if not isinstance(raw_path, str) or not raw_path or '\x00' in raw_path or '\x00' in prefix:
        return None
    allowed = posixpath.normpath(prefix).strip('/')
    target = posixpath.normpath(raw_path)
    if not allowed or target.startswith('/'):
        return None
    if target == allowed or target.startswith(allowed + '/'):
        return target
    return None


# ---------------------------------------------------------------------------
# Declarative parameter scope
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParamRule:
    """Parameter bounds for one tool in an approved program scope.

    A tool present in ``Grant.scope_rules`` is on the allow-list; every call
    must additionally satisfy its rule.  The tool implementation repeats
    filesystem containment checks against resolved paths as defense in depth.
    """

    tool: str
    path_arg: str | None = 'path'
    path_prefix: str | None = None
    max_lengths: dict[str, int] = field(default_factory=dict)
    required_keys: frozenset[str] = frozenset()
    allowed_keys: frozenset[str] | None = None
    enums: dict[str, tuple[Any, ...]] = field(default_factory=dict)

    def violations(self, args: Any) -> list[str]:
        if not isinstance(args, dict):
            return ['arguments must be a JSON object']
        problems: list[str] = []
        for key in sorted(self.required_keys):
            if key not in args:
                problems.append(f'missing required argument {key!r}')
        if self.allowed_keys is not None:
            extra = sorted(set(args) - set(self.allowed_keys))
            if extra:
                problems.append(f'unexpected arguments not in allow-list: {extra}')
        for key, limit in sorted(self.max_lengths.items()):
            value = args.get(key)
            if isinstance(value, str) and len(value) > limit:
                problems.append(f'argument {key!r} exceeds max length {limit} (got {len(value)})')
        for key, choices in sorted(self.enums.items()):
            if key in args and args[key] not in choices:
                problems.append(f'argument {key!r} must be one of {[c for c in choices]}')
        if self.path_prefix is not None and self.path_arg is not None:
            raw = args.get(self.path_arg)
            if not isinstance(raw, str) or not raw:
                problems.append(f"argument {self.path_arg!r} must be a non-empty path string")
            elif path_within_prefix(self.path_prefix, raw) is None:
                problems.append(
                    f"{self.path_arg}={raw!r} is outside the allowed parameter range "
                    f"(prefix {self.path_prefix!r})"
                )
        return problems

    def to_dict(self) -> dict[str, Any]:
        return {
            'tool': self.tool,
            'path_arg': self.path_arg,
            'path_prefix': self.path_prefix,
            'max_lengths': dict(self.max_lengths),
            'required_keys': sorted(self.required_keys),
            'allowed_keys': None if self.allowed_keys is None else sorted(self.allowed_keys),
            'enums': {k: list(v) for k, v in self.enums.items()},
        }


@dataclass(frozen=True)
class Call:
    """One recorded program step."""

    id: str
    tool: str
    args: dict[str, Any]
    index: int | None = None

    @property
    def fingerprint(self) -> str:
        return call_fingerprint(self.tool, self.args)

    def public(self) -> dict[str, Any]:
        return {'id': self.id, 'tool': self.tool, 'args': self.args, 'index': self.index,
                'fingerprint': self.fingerprint}


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


class Trace:
    """Append-only JSONL event log, plus an in-memory event list.

    Every decision the kernel makes is recorded here so a run can be audited
    and cross-checked against the tool-side invocation ledger.  Thread-safe.
    """

    def __init__(self, path: str | Any | None = None):
        self.path = None
        if path is not None:
            from pathlib import Path

            self.path = Path(path)
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._seq = 0
        self.events: list[dict[str, Any]] = []

    def record(self, kind: str, **data: Any) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            event = {'seq': self._seq, 'ts': time.time(), 'kind': kind, **data}
            self.events.append(event)
            if self.path is not None:
                with self.path.open('a', encoding='utf-8') as handle:
                    handle.write(json.dumps(event, ensure_ascii=False, default=str) + '\n')
            return event

    def kinds(self) -> list[str]:
        return [event['kind'] for event in self.events]

    @staticmethod
    def read_jsonl(path: str | Any) -> list[dict[str, Any]]:
        from pathlib import Path

        rows: list[dict[str, Any]] = []
        with Path(path).open('r', encoding='utf-8') as handle:
            for line in handle:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        return rows


# ---------------------------------------------------------------------------
# Verdicts, answers and grants
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """Classification of one call against the current grant.

    kind is one of ``allow``, ``challenge``, ``duplicate``, ``deny``.
    """

    kind: str
    reason: str
    violations: tuple[str, ...] = ()
    first_call_id: str | None = None


@dataclass(frozen=True)
class ChallengeAnswer:
    """The human's decision when a call escapes the approved scope."""

    approve: bool
    note: str = ''
    approver: str = 'user'


class GrantState(str, Enum):
    ACTIVE = 'active'
    CANCELLED = 'cancelled'
    EXPIRED = 'expired'


@dataclass
class Grant:
    """A single scoped authorization for one program run in one chat turn.

    The grant is an in-memory object only.  It has no serialization or
    persistence method: an approval must not survive the turn that produced
    it or be reused by a later chat.
    """

    id: str
    turn_id: str
    scope_rules: dict[str, ParamRule]
    plan_fingerprints: frozenset[str]
    chat_id: str | None = None
    ttl_seconds: float | None = None
    clock: Callable[[], float] = time.monotonic
    created_at: float | None = None
    decision_note: str = ''
    cancel_listener: Callable[['Grant', str], None] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _state: GrantState = GrantState.ACTIVE
    cancel_reason: str | None = None
    # fingerprint -> first call id that claimed the one execution
    _executed: dict[str, str] = field(default_factory=dict, repr=False)
    # fingerprints approved individually through a re-ask (one-shot)
    _supplemental: set[str] = field(default_factory=set, repr=False)

    def __post_init__(self) -> None:
        if self.created_at is None:
            self.created_at = self.clock()

    def state(self) -> GrantState:
        with self._lock:
            if self._state is GrantState.ACTIVE and self.ttl_seconds is not None:
                created = self.created_at if self.created_at is not None else self.clock()
                if self.clock() - created > self.ttl_seconds:
                    self._state = GrantState.EXPIRED
            return self._state

    def is_valid(self) -> bool:
        return self.state() is GrantState.ACTIVE

    def cancel(self, reason: str = 'cancelled by user') -> bool:
        """Immediately invalidate the grant. Idempotent; returns whether it changed."""
        with self._lock:
            if self._state is not GrantState.ACTIVE:
                return False
            self._state = GrantState.CANCELLED
            self.cancel_reason = reason
            listener = self.cancel_listener
        if listener is not None:
            listener(self, reason)
        return True

    def rule_for(self, tool: str) -> ParamRule | None:
        return self.scope_rules.get(tool)

    def evaluate(self, call: Call) -> Verdict:
        """Classify a call without consuming its execution claim."""
        state = self.state()
        if state is GrantState.CANCELLED:
            return Verdict('deny', 'grant_cancelled', (self.cancel_reason or 'cancelled',))
        if state is GrantState.EXPIRED:
            return Verdict('deny', 'grant_expired', ('ttl deadline reached',))
        fingerprint = call.fingerprint
        with self._lock:
            first = self._executed.get(fingerprint)
            supplemental = fingerprint in self._supplemental
        if first is not None:
            return Verdict('duplicate', 'already_executed', first_call_id=first)
        # A supplemental grant is the user's explicit, exact-fingerprint
        # authorization after a re-ask; it knowingly overrides the ordinary
        # parameter bounds for this one action.
        if supplemental:
            return Verdict('allow', 'supplemental_grant')
        rule = self.scope_rules.get(call.tool)
        if rule is None:
            return Verdict(
                'challenge',
                'tool_not_allowed',
                (f'tool {call.tool!r} is not in the approved tool allow-list',),
            )
        problems = tuple(rule.violations(call.args))
        if problems:
            return Verdict('challenge', 'parameter_out_of_range', problems)
        if fingerprint in self.plan_fingerprints:
            return Verdict('allow', 'program_grant')
        return Verdict('challenge', 'not_in_approved_program',
                       ('call fingerprint is not part of the approved program',))

    def claim(self, call: Call) -> tuple[bool, str | None]:
        """Atomically reserve the single execution for this fingerprint.

        Returns ``(won, first_call_id)``.  The winning claim is the one and
        only execution permitted for the action.
        """
        fingerprint = call.fingerprint
        with self._lock:
            if self._state is not GrantState.ACTIVE:
                return False, 'grant_invalid'
            first = self._executed.get(fingerprint)
            if first is not None:
                return False, first
            self._executed[fingerprint] = call.id
            return True, None

    def grant_supplemental(self, call: Call) -> None:
        """Mint a one-shot grant for one exact fingerprint after a re-ask."""
        with self._lock:
            self._supplemental.add(call.fingerprint)

    def executed_count(self) -> int:
        with self._lock:
            return len(self._executed)

    def public_dict(self) -> dict[str, Any]:
        state = self.state()
        return {
            'grant_id': self.id,
            'chat_id': self.chat_id,
            'turn_id': self.turn_id,
            'state': state.value,
            'ttl_seconds': self.ttl_seconds,
            'scope_tools': sorted(self.scope_rules),
            'approved_action_count': len(self.plan_fingerprints),
            'supplemental_count': len(self._supplemental),
            'executed_action_count': len(self._executed),
        }


@dataclass
class ApprovalRequest:
    """The program presented to the user for the round's approval."""

    program_id: str
    turn_id: str
    calls: list[Call]
    rules: list[ParamRule]
    chat_id: str | None = None
    ttl_seconds: float | None = 600.0
    summary: str = ''


@dataclass(frozen=True)
class ApprovalDecision:
    """The user's verdict on an :class:`ApprovalRequest`."""

    approved: bool
    approver: str = 'user'
    note: str = ''
    ttl_seconds: float | None = None
    # When set, the decision narrows/replaces the requested parameter scope.
    rules: list[ParamRule] | None = None


class ApprovalSession:
    """One approval interaction bound to one chat turn.

    There is deliberately no module-level registry and no persistence: a new
    ``ApprovalSession`` (a later turn or chat) starts with ``grant is None``
    and cannot reach the previous session's grant.
    """

    def __init__(self, chat_id: str | None, turn_id: str, trace: Trace | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.chat_id = chat_id
        self.turn_id = turn_id
        self.trace = trace
        self.clock = clock
        self.request: ApprovalRequest | None = None
        self.grant: Grant | None = None

    def submit(self, request: ApprovalRequest) -> ApprovalRequest:
        self.request = request
        if self.trace is not None:
            digest = hashlib.sha256(
                canonical_json([c.public() for c in request.calls]).encode('utf-8')
            ).hexdigest()[:16]
            self.trace.record(
                'approval_requested',
                program_id=request.program_id,
                chat_id=request.chat_id,
                turn_id=request.turn_id,
                program_digest=digest,
                call_count=len(request.calls),
                calls=[c.public() for c in request.calls],
                rules=[rule.to_dict() for rule in request.rules],
                ttl_seconds=request.ttl_seconds,
                summary=request.summary,
            )
        return request

    def decide(self, decision: ApprovalDecision) -> Grant | None:
        if self.request is None:
            raise RuntimeError('ApprovalSession.decide() before submit()')
        request = self.request
        if not decision.approved:
            if self.trace is not None:
                self.trace.record(
                    'approval_decision',
                    program_id=request.program_id,
                    chat_id=self.chat_id,
                    turn_id=self.turn_id,
                    approved=False,
                    approver=decision.approver,
                    note=decision.note,
                )
            self.grant = None
            return None
        rules = decision.rules if decision.rules is not None else request.rules
        ttl = request.ttl_seconds if decision.ttl_seconds is None else decision.ttl_seconds
        grant = Grant(
            id=new_id('grant'),
            turn_id=self.turn_id,
            chat_id=self.chat_id,
            scope_rules={rule.tool: rule for rule in rules},
            plan_fingerprints=frozenset(call.fingerprint for call in request.calls),
            ttl_seconds=ttl,
            clock=self.clock,
            created_at=self.clock(),
            decision_note=decision.note,
        )
        self.grant = grant
        if self.trace is not None:
            scope_digest = hashlib.sha256(
                canonical_json([rule.to_dict() for rule in rules]).encode('utf-8')
            ).hexdigest()[:16]
            self.trace.record(
                'approval_decision',
                program_id=request.program_id,
                chat_id=self.chat_id,
                turn_id=self.turn_id,
                approved=True,
                approver=decision.approver,
                note=decision.note,
                grant_id=grant.id,
                scope_digest=scope_digest,
                scope_tools=sorted(grant.scope_rules),
                approved_fingerprints=sorted(grant.plan_fingerprints),
                ttl_seconds=ttl,
            )
        return grant


# ---------------------------------------------------------------------------
# Tools and execution
# ---------------------------------------------------------------------------


@dataclass
class ExecutionContext:
    run_id: str
    trace: Trace
    ledger: Any | None = None
    turn_id: str | None = None
    chat_id: str | None = None


class Tool(Protocol):
    """A callable tool with its declared parameter rule."""

    name: str
    rule: ParamRule

    def invoke(self, call: Call, ctx: ExecutionContext) -> Any: ...


@dataclass
class CallOutcome:
    index: int
    call_id: str
    tool: str
    fingerprint: str
    status: str  # executed | duplicate_suppressed | denied | failed | not_run
    reason: str | None = None
    duration_ms: float | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            'index': self.index,
            'call_id': self.call_id,
            'tool': self.tool,
            'fingerprint': self.fingerprint,
            'status': self.status,
            'reason': self.reason,
            'duration_ms': self.duration_ms,
            'detail': self.detail,
        }


@dataclass
class RunReport:
    run_id: str
    program_id: str | None
    outcomes: list[CallOutcome] = field(default_factory=list)
    aborted: bool = False
    abort_reason: str | None = None

    def add(self, outcome: CallOutcome) -> CallOutcome:
        self.outcomes.append(outcome)
        return outcome

    @property
    def counts(self) -> dict[str, int]:
        counts = {
            'executed': 0,
            'duplicate_suppressed': 0,
            'denied': 0,
            'failed': 0,
            'not_run': 0,
        }
        for outcome in self.outcomes:
            counts[outcome.status] = counts.get(outcome.status, 0) + 1
        return counts

    @property
    def status(self) -> str:
        counts = self.counts
        if self.aborted:
            return 'aborted'
        if counts['failed']:
            return 'failed'
        if counts['denied'] or counts['not_run']:
            return 'completed_with_denials'
        return 'completed'

    def to_dict(self) -> dict[str, Any]:
        return {
            'run_id': self.run_id,
            'program_id': self.program_id,
            'status': self.status,
            'aborted': self.aborted,
            'abort_reason': self.abort_reason,
            'counts': self.counts,
            'outcomes': [outcome.to_dict() for outcome in self.outcomes],
        }


ChallengeFn = Callable[[Call, Verdict], ChallengeAnswer]
EventFn = Callable[[dict[str, Any]], None]


def summarize_result(result: Any, limit: int = 200) -> str:
    if isinstance(result, str):
        text = result
    else:
        text = canonical_json(result)
    return text if len(text) <= limit else text[:limit] + '…'


class ProgramExecutor:
    """Replays a recorded program through the scoped approval gate.

    The executor never calls a tool unless the current grant authorizes the
    exact action and the fingerprint has not been claimed before.  Out-of-scope
    calls are handed to ``challenger`` (the interactive re-ask path); a missing
    grant means the ordinary approval gate, which in a bare run is the scripted
    challenger.  Denials and aborts are reported honestly in the
    :class:`RunReport` -- a run with denied calls is never reported as a clean
    success.
    """

    def __init__(
        self,
        tools: dict[str, Tool],
        trace: Trace,
        challenger: ChallengeFn | None = None,
        ledger: Any | None = None,
        on_event: EventFn | None = None,
    ):
        self.tools = tools
        self.trace = trace
        self.challenger = challenger
        self.ledger = ledger
        self.on_event = on_event

    def _emit(self, kind: str, **data: Any) -> dict[str, Any]:
        event = self.trace.record(kind, **data)
        if self.on_event is not None:
            self.on_event(event)
        return event

    def _ask(self, call: Call, verdict: Verdict) -> ChallengeAnswer:
        self._emit(
            'approval_challenge_requested',
            index=call.index,
            call_id=call.id,
            tool=call.tool,
            fingerprint=call.fingerprint,
            reason=verdict.reason,
            violations=list(verdict.violations),
        )
        if self.challenger is None:
            answer = ChallengeAnswer(False, note='no interactive challenger configured')
        else:
            answer = self.challenger(call, verdict)
        self._emit(
            'approval_challenge_answered',
            index=call.index,
            call_id=call.id,
            tool=call.tool,
            fingerprint=call.fingerprint,
            approve=answer.approve,
            approver=answer.approver,
            note=answer.note,
        )
        return answer

    def execute_call(
        self,
        call: Call,
        grant: Grant | None,
        ctx: ExecutionContext | None = None,
    ) -> CallOutcome:
        index = call.index if call.index is not None else 0
        fingerprint = call.fingerprint
        if ctx is None:
            ctx = ExecutionContext(run_id='direct', trace=self.trace, ledger=self.ledger)

        if grant is None:
            verdict = Verdict('challenge', 'no_active_grant')
        else:
            verdict = grant.evaluate(call)

        if verdict.kind == 'duplicate':
            self._emit(
                'call_duplicate_suppressed',
                index=index,
                call_id=call.id,
                tool=call.tool,
                fingerprint=fingerprint,
                first_call_id=verdict.first_call_id,
            )
            return CallOutcome(index, call.id, call.tool, fingerprint, 'duplicate_suppressed',
                               reason=verdict.reason, detail={'first_call_id': verdict.first_call_id})

        if verdict.kind == 'deny':
            self._emit('grant_invalid', index=index, grant_id=grant.id if grant else None,
                       state=verdict.reason.replace('grant_', ''), reason=verdict.reason,
                       detail=list(verdict.violations))
            self._emit('call_denied', index=index, call_id=call.id, tool=call.tool,
                       fingerprint=fingerprint, reason=verdict.reason)
            return CallOutcome(index, call.id, call.tool, fingerprint, 'denied', reason=verdict.reason,
                               detail={'violations': list(verdict.violations)})

        if verdict.kind == 'challenge':
            answer = self._ask(call, verdict)
            if not answer.approve:
                self._emit('call_denied', index=index, call_id=call.id, tool=call.tool,
                           fingerprint=fingerprint, reason='challenge_rejected',
                           challenge_reason=verdict.reason, violations=list(verdict.violations))
                return CallOutcome(index, call.id, call.tool, fingerprint, 'denied',
                                   reason='challenge_rejected',
                                   detail={'challenge_reason': verdict.reason,
                                           'violations': list(verdict.violations)})
            if grant is None:
                # An answer in a turn that never had a program grant cannot
                # become a program-scoped authorization here; refuse rather
                # than execute under an implicit, unscoped grant.
                self._emit('call_denied', index=index, call_id=call.id, tool=call.tool,
                           fingerprint=fingerprint, reason='no_grant_after_challenge_approval')
                return CallOutcome(index, call.id, call.tool, fingerprint, 'denied',
                                   reason='no_grant_after_challenge_approval')
            # The re-ask approval is narrow: this exact fingerprint, one use.
            grant.grant_supplemental(call)
            verdict = grant.evaluate(call)
            if verdict.kind != 'allow':
                self._emit('call_denied', index=index, call_id=call.id, tool=call.tool,
                           fingerprint=fingerprint, reason='supplemental_not_authorized',
                           verdict=verdict.kind)
                return CallOutcome(index, call.id, call.tool, fingerprint, 'denied',
                                   reason='supplemental_not_authorized')

        # verdict.kind == 'allow'
        assert grant is not None
        won, first = grant.claim(call)
        if not won:
            # Lost the atomic once-claim to a concurrent/earlier delivery.
            self._emit('call_duplicate_suppressed', index=index, call_id=call.id, tool=call.tool,
                       fingerprint=fingerprint, first_call_id=first)
            return CallOutcome(index, call.id, call.tool, fingerprint, 'duplicate_suppressed',
                               reason='already_claimed', detail={'first_call_id': first})

        self._emit(
            'call_authorized',
            index=index,
            call_id=call.id,
            tool=call.tool,
            fingerprint=fingerprint,
            grant_id=grant.id,
            grant_reason=verdict.reason,
        )

        tool = self.tools.get(call.tool)
        if tool is None:
            self._emit('tool_failed', index=index, call_id=call.id, tool=call.tool,
                       fingerprint=fingerprint, error=f'unknown tool {call.tool!r}')
            return CallOutcome(index, call.id, call.tool, fingerprint, 'failed',
                               reason='unknown_tool')

        self._emit('tool_execution_started', index=index, call_id=call.id, tool=call.tool,
                   fingerprint=fingerprint)
        started = time.monotonic()
        try:
            result = tool.invoke(call, ctx)
        except Exception as exc:  # noqa: BLE001 - recorded and reported, never swallowed as success
            duration_ms = round((time.monotonic() - started) * 1000, 3)
            self._emit('tool_failed', index=index, call_id=call.id, tool=call.tool,
                       fingerprint=fingerprint, duration_ms=duration_ms,
                       error=f'{type(exc).__name__}: {exc}')
            return CallOutcome(index, call.id, call.tool, fingerprint, 'failed',
                               reason=f'{type(exc).__name__}: {exc}', duration_ms=duration_ms)
        duration_ms = round((time.monotonic() - started) * 1000, 3)
        self._emit(
            'tool_executed',
            index=index,
            call_id=call.id,
            tool=call.tool,
            fingerprint=fingerprint,
            duration_ms=duration_ms,
            result_summary=summarize_result(result),
        )
        return CallOutcome(index, call.id, call.tool, fingerprint, 'executed',
                           duration_ms=duration_ms, detail={'result_summary': summarize_result(result)})

    def run(
        self,
        calls: list[Call],
        grant: Grant | None,
        *,
        run_id: str | None = None,
        program_id: str | None = None,
        ctx: ExecutionContext | None = None,
    ) -> RunReport:
        run_id = run_id or new_id('run')
        report = RunReport(run_id=run_id, program_id=program_id)
        if ctx is None:
            ctx = ExecutionContext(run_id=run_id, trace=self.trace, ledger=self.ledger)
        self._emit('run_started', run_id=run_id, program_id=program_id, call_count=len(calls),
                   grant_id=grant.id if grant else None,
                   grant_state=grant.state().value if grant else None)
        for position, call in enumerate(calls):
            outcome = self.execute_call(call, grant, ctx)
            report.add(outcome)
            if outcome.status == 'denied' and outcome.reason in {'grant_cancelled', 'grant_expired'}:
                report.aborted = True
                report.abort_reason = outcome.reason
                self._emit('run_aborted', run_id=run_id, at_index=call.index, reason=outcome.reason)
                for remaining in calls[position + 1:]:
                    report.add(CallOutcome(
                        index=remaining.index if remaining.index is not None else 0,
                        call_id=remaining.id, tool=remaining.tool, fingerprint=remaining.fingerprint,
                        status='not_run', reason='run_aborted'))
                break
        self._emit('run_finished', run_id=run_id, status=report.status, counts=report.counts,
                   aborted=report.aborted)
        return report
