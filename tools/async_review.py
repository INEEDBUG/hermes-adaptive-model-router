"""Isolated replay of post-commit reviews. Never imports the gateway or calls a provider.

The decision belongs to the caller. A review ticket can only report agreement or
raise an audit flag. No result callback can rewrite the committed route.
"""
import asyncio
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class Receipt:
    turn: int
    status: str


class AuditPool:
    """One event loop, bounded work and no queue on the critical path."""

    def __init__(self, capacity, timeout):
        if type(capacity) is not int or capacity < 1:
            raise ValueError('invalid capacity')
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('invalid timeout')
        self.capacity = capacity
        self.timeout = timeout
        self.pending = set()
        self.stopped = False

    async def stop(self):
        self.stopped = True
        pending = tuple(self.pending)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


class AuditSession:
    """One instance per session lifetime, with a monotonic per-session turn counter."""

    def __init__(self, pool):
        self.pool = pool
        self.latest = 0
        self.closed = False
        self._current_receipt = None

    def commit(self, turn, chose_fast, review):
        """Call exactly at commitment. The async callable receives no route handle."""
        if type(turn) is not int or turn < 1 or type(chose_fast) is not bool:
            raise ValueError('invalid turn')
        if self.closed or self.pool.stopped:
            return Receipt(turn, 'stopped')
        if turn <= self.latest:
            return Receipt(turn, 'duplicate_or_old')
        self.latest = turn
        self._current_receipt = None
        if not chose_fast:
            return Receipt(turn, 'skipped')
        if len(self.pool.pending) >= self.pool.capacity:
            return Receipt(turn, 'full')
        deadline = asyncio.get_running_loop().time() + self.pool.timeout
        task = asyncio.create_task(self._audit(turn, review, deadline))
        self.pool.pending.add(task)
        task.add_done_callback(self.pool.pending.discard)
        return task

    async def _audit(self, turn, review, deadline):
        if self.closed or self.pool.stopped or self.latest != turn:
            return Receipt(turn, 'stale')
        loop = asyncio.get_running_loop()
        if loop.time() >= deadline:
            return Receipt(turn, 'timeout')
        try:
            async with asyncio.timeout_at(deadline) as timer:
                agree = await review()
            # A review may return a value after catching CancelledError.
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            if timer.expired() or loop.time() >= deadline:
                status = 'timeout'
            elif type(agree) is not bool:
                status = 'invalid'
            else:
                status = 'agree' if agree else 'flag'
        except TimeoutError:
            status = 'timeout'
        except Exception:
            # Do not put provider messages in receipts. Cancellation propagates.
            status = 'failed'
        if self.closed or self.pool.stopped or self.latest != turn:
            status = 'stale'
        receipt = Receipt(turn, status)
        if status in ('agree', 'flag'):
            self._current_receipt = receipt
        return receipt

    def consume(self, receipt):
        """Accept the exact audit once, even if delivery raced a later admission.

        Each commit represents one message. Object identity binds the reply
        to this session and message without embedding an ID or saving text.
        """
        if (self.closed or self.pool.stopped or receipt is None
                or self._current_receipt is not receipt):
            return False
        self._current_receipt = None
        return True

    def close(self):
        self.closed = True
        self._current_receipt = None
