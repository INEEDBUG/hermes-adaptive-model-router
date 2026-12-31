#!/usr/bin/env python3
"""Exercise the automatic-routing design draft on synthetic sessions only.

The isolated fixture runs the repository's mode resolver against temporary
state. Its routes are labels, its requests are coroutines, and it never changes
AUTO_IMPLEMENTED. This is not a Hermes integration test or a real G3 pass.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType


_STATE_SOURCE = Path(__file__).resolve().parents[1] / 'router' / 'state.py'
_FIXTURE_ROUTES = ('candidate-a', 'candidate-b')
_FIXTURE_BREAKER_LIMIT = 2


class FixtureMode:
    def __init__(self, directory):
        self.directory = directory
        self.now = 1000
        self.approved = False
        self.failures = 0

        # Bind both seams before executing the resolver. No environment or .env
        # lookup is needed, even when the fixture reaches the approval check.
        self.state = ModuleType('turn_scope_fixture_state')
        exec(compile(_STATE_SOURCE.read_bytes(), str(_STATE_SOURCE), 'exec'), vars(self.state))
        self.state.state_dir = lambda: self.directory
        self.state._approved = lambda: self.approved
        assert self.state.AUTO_IMPLEMENTED is False
        self.set_mode()

    def set_mode(self, **overrides):
        self.intent = {'auto_until': self.now + 3600, 'heartbeat': self.now} | overrides
        self.state.write_state('auto', **self.intent)

    def resolve(self):
        return self.state.resolve(now=self.now)

    def kill(self):
        (self.directory / self.state.KILL_NAME).touch()

    def record_router_result(self, *, succeeded):
        self.failures = 0 if succeeded else self.failures + 1
        if self.failures == _FIXTURE_BREAKER_LIMIT:
            self.intent['tripped'] = True
            self.state.write_state('auto', **self.intent)


@dataclass(frozen=True)
class Challenge:
    route: str = 'candidate-a'
    task_class: str = 'coding'
    confidence: float = .75
    margin: float = .30
    context_tokens: int | None = 1000
    reasoning_artifacts: bool | None = False
    platform: str = 'feishu'
    origin: str | None = 'user'

    def eligible(self, route, task_class):
        return (self.platform == 'feishu' and self.origin == 'user'
                and type(self.context_tokens) is int and 0 <= self.context_tokens < 20_000
                and self.reasoning_artifacts is False and self.task_class != task_class
                and self.route in _FIXTURE_ROUTES and self.route != route
                and .75 <= self.confidence <= 1 and .30 <= self.margin <= 1)


@dataclass
class Session:
    route: str
    task_class: str = 'routine'
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    turn_count: int = 0
    challenger: str | None = None
    wins: int = 0
    last_switch: tuple[int, int] | None = None
    active: int | None = None

    def reset_challenge(self):
        self.challenger, self.wins = None, 0

    def cooldown_done(self, now):
        if self.last_switch is None:
            return True
        turn, when = self.last_switch
        return self.turn_count - turn >= 5 or now - when >= 600

    def restore(self, generation, previous_route):
        if self.active != generation:
            return False
        self.route, self.active = previous_route, None
        return True


@dataclass(frozen=True)
class Turn:
    route: str
    generation: int
    reason: str


@asynccontextmanager
async def fixture_turn(mode, session, challenge):
    async with session.lock:
        session.turn_count += 1
        generation = session.active = session.turn_count
        previous_route = session.route
        try:
            resolved = mode.resolve()
            reason = resolved['source']
            if resolved['mode'] != 'auto' or not challenge.eligible(previous_route, session.task_class):
                session.reset_challenge()
                if resolved['mode'] == 'auto':
                    reason = 'ineligible'
            else:
                session.wins = session.wins + 1 if session.challenger == challenge.route else 1
                session.challenger = challenge.route
                reason = 'challenger'
                if session.wins >= 2:
                    reason = 'cooldown'
                    if session.cooldown_done(mode.now):
                        session.route = challenge.route
                        session.last_switch = generation, mode.now
                        session.reset_challenge()
                        reason = 'switched'
            yield Turn(session.route, generation, reason)
        finally:
            if not session.restore(generation, previous_route):
                raise AssertionError('turn lost its own fixture lease')


async def _one_turn(mode, session, challenge=Challenge()):
    async with fixture_turn(mode, session, challenge) as turn:
        return turn


def _check_mode_gates(mode):
    assert mode.resolve()['source'] == 'approval'
    mode.approved = True
    for fields, expected in (
        ({'auto_until': mode.now}, ('shadow', 'expiry')),
        ({'heartbeat': mode.now - 121}, ('shadow', 'heartbeat')),
        ({'heartbeat': mode.now - 120}, ('auto', 'file')),
    ):
        mode.set_mode(**fields)
        actual = mode.resolve()
        assert (actual['mode'], actual['source']) == expected
    mode.set_mode()
    mode.record_router_result(succeeded=False)
    assert mode.resolve()['mode'] == 'auto'
    mode.record_router_result(succeeded=True)
    mode.record_router_result(succeeded=False)
    assert mode.resolve()['mode'] == 'auto'
    mode.record_router_result(succeeded=False)
    actual = mode.resolve()
    assert (actual['mode'], actual['source']) == ('off', 'breaker')


async def _check_concurrent_kill(mode):
    mode.approved = True
    first, second, late = Session('baseline-a'), Session('baseline-b'), Session('baseline-late')
    a, b = Challenge(), Challenge(route='candidate-b')
    for session, challenge in ((first, a), (second, b), (late, a)):
        assert (await _one_turn(mode, session, challenge)).reason == 'challenger'

    ready_a, ready_b = asyncio.Event(), asyncio.Event()
    queued, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold(session, challenge, ready):
        async with fixture_turn(mode, session, challenge) as turn:
            assert turn.route == challenge.route and turn.reason == 'switched'
            ready.set()
            await release.wait()

    async def queued_turn():
        queued.set()
        async with fixture_turn(mode, first, a) as turn:
            entered.set()
            return turn

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(hold(first, a, ready_a))
        tasks.create_task(hold(second, b, ready_b))
        await ready_a.wait()
        await ready_b.wait()
        assert (first.route, second.route) == ('candidate-a', 'candidate-b')
        queued_task = tasks.create_task(queued_turn())
        await queued.wait()
        assert first.lock.locked() and not entered.is_set()

        mode.kill()
        assert mode.resolve()['source'] == 'kill_file'
        rejected = await _one_turn(mode, late, a)
        assert (rejected.route, rejected.reason) == ('baseline-late', 'kill_file')
        assert (first.route, second.route) == ('candidate-a', 'candidate-b')
        release.set()

    assert entered.is_set()
    assert (queued_task.result().route, queued_task.result().reason) == ('baseline-a', 'kill_file')
    assert (first.route, second.route) == ('baseline-a', 'baseline-b')
    assert first.active is None and second.active is None and late.active is None


async def _check_restoration(mode):
    mode.approved = True
    for error in (RuntimeError, InterruptedError):
        session = Session('baseline')
        previous = await _one_turn(mode, session)
        try:
            async with fixture_turn(mode, session, Challenge()) as turn:
                assert turn.reason == 'switched'
                assert not session.restore(previous.generation, 'stale-route')
                assert session.route == 'candidate-a'
                raise error('fixture interruption')
        except error:
            pass
        assert session.route == 'baseline' and session.active is None

    session = Session('baseline')
    await _one_turn(mode, session)
    entered = asyncio.Event()

    async def cancelled_turn():
        async with fixture_turn(mode, session, Challenge()) as turn:
            assert turn.reason == 'switched'
            entered.set()
            await asyncio.Future()

    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(cancelled_turn())
        await entered.wait()
        task.cancel()
    assert task.cancelled()
    assert session.route == 'baseline' and session.active is None and not session.lock.locked()


async def _check_sticky_rules(mode):
    mode.approved = True
    a, b = Challenge(), Challenge(route='candidate-b')
    for bad in (
        {'context_tokens': None}, {'context_tokens': 20_000}, {'reasoning_artifacts': True},
        {'reasoning_artifacts': None}, {'task_class': 'routine'}, {'confidence': .74},
        {'margin': .29}, {'origin': None}, {'origin': 'subagent'}, {'platform': 'unapproved'},
    ):
        session = Session('baseline')
        assert (await _one_turn(mode, session, a)).reason == 'challenger'
        assert (await _one_turn(mode, session, replace(a, **bad))).reason == 'ineligible'
        assert (await _one_turn(mode, session, a)).reason == 'challenger'
        assert session.route == 'baseline'

    session = Session('baseline')
    assert (await _one_turn(mode, session, a)).reason == 'challenger'
    assert (await _one_turn(mode, session, b)).reason == 'challenger'
    assert (await _one_turn(mode, session, b)).reason == 'switched'
    for expected in ('challenger', 'cooldown', 'cooldown', 'cooldown', 'switched'):
        assert (await _one_turn(mode, session, b)).reason == expected
    mode.now += 599
    mode.set_mode()
    assert (await _one_turn(mode, session, b)).reason == 'challenger'
    assert (await _one_turn(mode, session, b)).reason == 'cooldown'
    mode.now += 1
    assert (await _one_turn(mode, session, b)).reason == 'switched'
    assert session.route == 'baseline'


async def _rehearse():
    with TemporaryDirectory(prefix='router-turn-scope-fixture-') as scratch:
        directory = Path(scratch)
        _check_mode_gates(FixtureMode(directory / 'modes'))
        await _check_concurrent_kill(FixtureMode(directory / 'concurrency'))
        await _check_restoration(FixtureMode(directory / 'recovery'))
        await _check_sticky_rules(FixtureMode(directory / 'sticky'))
        sizes = sum(path.stat().st_size for path in directory.rglob('*') if path.is_file())
        assert sizes < 2 * 1024 * 1024
    return {
        'scope': 'synthetic_fixture',
        'design': 'draft',
        'auto_implemented': False,
        'hermes_g3_verified': False,
        'passed': [
            'isolated_concurrent_sessions', 'same_session_serialization',
            'kill_denies_new_switches', 'restore_on_error_interruption_and_cancel',
            'stale_generation_rejected', 'approval_lease_heartbeat_and_breaker',
            'consecutive_challenger_and_cooldown', 'provenance_context_and_reasoning_gates',
        ],
        'final_fixture_bytes': sizes,
    }


def run_rehearsal():
    if not __debug__:
        raise RuntimeError('fixture checks require Python assertions')
    return asyncio.run(asyncio.wait_for(_rehearse(), 10))


def main():
    try:
        summary = run_rehearsal()
    except RuntimeError as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
