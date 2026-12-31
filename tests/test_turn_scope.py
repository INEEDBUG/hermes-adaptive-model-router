"""Offline tests for the prototype turn-scope rehearsal."""

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
import unittest


TOOL = Path(__file__).resolve().parents[1] / 'tools' / 'rehearse_turn_scope.py'
REHEARSAL = ModuleType('rehearse_turn_scope')
REHEARSAL.__file__ = str(TOOL)
sys.modules[REHEARSAL.__name__] = REHEARSAL
exec(compile(TOOL.read_bytes(), str(TOOL), 'exec'), vars(REHEARSAL))


class TurnScopeTest(unittest.TestCase):
    def test_cli_runs_the_fixture_and_does_not_claim_real_g3(self):
        run = subprocess.run([sys.executable, '-B', str(TOOL)], capture_output=True,
                             check=False, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(result['scope'], 'synthetic_fixture')
        self.assertEqual(result['design'], 'draft')
        self.assertFalse(result['auto_implemented'])
        self.assertFalse(result['hermes_g3_verified'])
        self.assertLess(result['final_fixture_bytes'], 2 * 1024 * 1024)
        self.assertEqual(set(result['passed']), {
            'isolated_concurrent_sessions', 'same_session_serialization',
            'kill_denies_new_switches', 'restore_on_error_interruption_and_cancel',
            'stale_generation_rejected', 'approval_lease_heartbeat_and_breaker',
            'consecutive_challenger_and_cooldown', 'provenance_context_and_reasoning_gates',
        })

    def test_optimized_python_cannot_report_unchecked_success(self):
        run = subprocess.run([sys.executable, '-O', '-B', str(TOOL)], capture_output=True,
                             check=False, timeout=20)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(run.stdout, b'')
        self.assertIn(b'fixture checks require Python assertions', run.stderr)


class TurnPolicyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = self.enterContext(TemporaryDirectory(prefix='test-turn-scope-'))
        self.control = REHEARSAL.FixtureMode(Path(scratch))
        self.session = REHEARSAL.Session('baseline')
        self.high = REHEARSAL.Challenge()

    async def turn(self, challenge):
        async with REHEARSAL.fixture_turn(self.control, self.session, challenge) as decision:
            return decision

    async def test_rejected_mode_never_extends_a_challenge_streak(self):
        self.control.approved = True
        self.assertEqual((await self.turn(self.high)).reason, 'challenger')
        self.control.approved = False
        rejected = await self.turn(self.high)
        self.assertEqual((rejected.route, rejected.reason), ('baseline', 'approval'))
        self.control.approved = True
        self.assertEqual((await self.turn(self.high)).reason, 'challenger')
        self.assertEqual((await self.turn(self.high)).reason, 'switched')
        self.assertEqual(self.session.route, 'baseline')

    async def test_switch_requires_changed_task_and_known_safe_context(self):
        self.control.approved = True
        for fields in ({'task_class': 'routine'}, {'context_tokens': True},
                       {'reasoning_artifacts': None}, {'origin': 'internal_notification'}):
            with self.subTest(fields=fields):
                self.assertEqual((await self.turn(self.high)).route, 'baseline')
                blocked = await self.turn(replace(self.high, **fields))
                self.assertEqual((blocked.route, blocked.reason), ('baseline', 'ineligible'))
        boundary = replace(self.high, context_tokens=19_999)
        self.assertEqual((await self.turn(boundary)).reason, 'challenger')
        self.assertEqual((await self.turn(boundary)).reason, 'switched')


if __name__ == '__main__':
    unittest.main()
