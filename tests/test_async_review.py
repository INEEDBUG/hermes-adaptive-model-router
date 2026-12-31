"""Offline tests for post-commit audit and deadline accounting."""
import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from async_review import AuditPool, AuditSession, Receipt
from rehearse_turn_scope import FixtureMode
from replay_cloud_pair import replay, timing


class DeadlineTest(unittest.TestCase):
    def test_rejections_and_delayed_reviews(self):
        def d(ms, score=.9):
            return {'score': score, 'ms': ms}
        cases = [
            ('strong', d(500), d(2500, .1)),  # on-time veto
            ('strong', d(500), d(2501, .1)),  # only parallel can veto on time
            ('fast', d(500), d(3001)),        # late, not a reviewer veto
            ('strong', d(500), None),
            ('fast', d(500), d(100, .1)),     # false alert
            ('strong', d(500, .1), None),
            ('fast', None, d(400)),
            ('strong', d(3010), d(300)),
            ('fast', d(500), d(2500)),
        ]
        lines = [json.dumps(dict(id=i, expected=e, flash=f, reviewer=r)).encode()
                 for i, (e, f, r) in enumerate(cases, 1)]
        original = replay(lines)
        stats = timing(lines)
        for k, v in original['pair']['deadline'].items():
            self.assertEqual(stats['serial'][k], v)
        for k, v in original['flash']['deadline'].items():
            if k != 'reviews':
                self.assertEqual(stats['background'][k], v)
        a, s, p = (stats[x] for x in ('background', 'serial', 'parallel'))
        self.assertEqual((a['detected_after_commit'], a['false_alerts']), (2, 1))
        self.assertEqual((a['audits_past_deadline'], a['audit_failures']), (2, 1))
        self.assertEqual((a['reviews'], s['reviews'], p['reviews']), (6, 6, 9))
        self.assertEqual((s['blocked_by_review'], s['blocked_by_fallback']), (1, 2))
        self.assertEqual((p['blocked_by_review'], p['blocked_by_fallback']), (2, 1))
        self.assertEqual((p['hit'], p['late'], p['failures']), (6, 2, 2))

    def test_parallel_does_not_wait_on_a_strong_flash_choice(self):
        line = (b'{"id":1,"expected":"strong","flash":{"score":0.1,"ms":400},'
                b'"reviewer":{"score":0.99,"ms":9000}}')
        pair = timing([line])
        self.assertEqual(pair['parallel']['reviews'], 1)
        self.assertEqual(pair['parallel']['late'], 0)
        self.assertEqual(pair['parallel']['hit'], 1)
        self.assertEqual(pair['serial']['reviews'], 0)
        self.assertEqual(pair['background']['reviews'], 0)


class AsyncCheck(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = AuditPool(2, timeout=2)
        self.a = AuditSession(self.pool)
        self.b = AuditSession(self.pool)
        self.addAsyncCleanup(self.pool.stop)

    async def test_no_wait_on_dispatch_or_route_mutation(self):
        ready, done = asyncio.Event(), asyncio.Event()
        events = []

        async def review():
            ready.set()
            await done.wait()
            return False

        ticket = self.a.commit(1, True, review)
        events.append('fast')
        await asyncio.wait_for(ready.wait(), 1)
        self.assertFalse(ticket.done())
        self.assertEqual(self.a.commit(1, True, review).status, 'duplicate_or_old')
        done.set()
        self.assertEqual(await ticket, Receipt(1, 'flag'))
        self.assertEqual(events, ['fast'])

    async def test_reordering_same_turn_numbers_and_saturation(self):
        gates = [asyncio.Event(), asyncio.Event()]
        async def delayed(i):
            await gates[i].wait()
            return False
        old = self.a.commit(1, True, lambda: delayed(0))
        other = self.b.commit(1, True, lambda: delayed(1))
        await asyncio.sleep(0)
        self.assertEqual(AuditSession(self.pool).commit(1, True, None).status, 'full')
        self.assertEqual(self.a.commit(2, False, None).status, 'skipped')
        gates[1].set()
        self.assertEqual((await other).status, 'flag')
        gates[0].set()
        self.assertEqual((await old).status, 'stale')
        self.assertEqual(self.a.commit(1, True, None).status, 'duplicate_or_old')

    async def test_closed_before_start_and_replaced_session(self):
        ticket = self.a.commit(1, True, None)
        self.a.close()
        self.assertEqual((await ticket).status, 'stale')
        self.assertEqual(self.a.commit(2, True, None).status, 'stopped')
        new = AuditSession(self.pool)
        ok = new.commit(1, True, lambda: asyncio.sleep(0, result=True))
        self.assertEqual((await ok).status, 'agree')

    async def test_delayed_delivery_cannot_cross_sessions_or_be_reused(self):
        async def veto():
            return False
        one = await self.a.commit(1, True, veto)
        two = await self.b.commit(1, True, veto)
        self.assertEqual(one, two)
        self.assertFalse(self.a.consume(two))
        self.assertFalse(self.a.consume(Receipt(1, 'flag')))
        self.assertTrue(self.a.consume(one))
        self.assertFalse(self.a.consume(one))
        self.b.commit(2, False, None)
        self.assertFalse(self.b.consume(two))
        self.assertFalse(self.b.consume(None))

    async def test_kill_retires_completed_and_inflight_audits(self):
        with TemporaryDirectory() as root:
            state = FixtureMode(Path(root))
            state.state.write_state('shadow')
            self.assertEqual(state.resolve()['mode'], 'shadow')
            reply = await self.a.commit(1, True, lambda: asyncio.sleep(0, result=False))
            pending = self.b.commit(1, True, asyncio.Event().wait)
            await asyncio.sleep(0)
            state.kill()
            if state.resolve()['mode'] == 'off':
                await self.pool.stop()
            self.assertTrue(pending.cancelled())
            self.assertFalse(self.a.consume(reply))
            self.assertEqual(self.a.commit(2, True, None).status, 'stopped')

    async def test_failed_timeout_and_shutdown(self):
        async def failure():
            raise RuntimeError('fixture-private-marker')
        bad = self.a.commit(1, True, failure)
        self.assertEqual(await bad, Receipt(1, 'failed'))
        invalid = self.a.commit(2, True, lambda: asyncio.sleep(0, result=1))
        self.assertEqual((await invalid).status, 'invalid')
        self.pool.timeout = .02
        wait = asyncio.Event().wait
        self.assertEqual((await self.a.commit(3, True, wait)).status, 'timeout')
        pending = self.a.commit(4, True, wait)
        await asyncio.sleep(0)
        await self.pool.stop()
        self.assertTrue(pending.cancelled())
        self.assertFalse(self.pool.pending)
        self.assertEqual(self.a.commit(5, True, wait).status, 'stopped')

    async def test_swallowed_cancellation_cannot_produce_a_valid_receipt(self):
        started = asyncio.Event()

        async def suppress_cancel():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return False

        self.pool.timeout = .02
        late = await self.a.commit(1, True, suppress_cancel)
        self.assertEqual(late.status, 'timeout')
        self.assertFalse(self.a.consume(late))

        started.clear()
        self.pool.timeout = 2
        job = self.a.commit(2, True, suppress_cancel)
        await asyncio.wait_for(started.wait(), 1)
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job

    async def test_busy_loop_cannot_outrun_the_timeout_callback(self):
        async def blocked():
            # The loop cannot deliver a timer until this coroutine yields.
            time.sleep(.04)
            return True

        self.pool.timeout = .02
        receipt = await self.a.commit(1, True, blocked)
        self.assertEqual(receipt.status, 'timeout')
        self.assertFalse(self.a.consume(receipt))


if __name__ == '__main__':
    unittest.main()
