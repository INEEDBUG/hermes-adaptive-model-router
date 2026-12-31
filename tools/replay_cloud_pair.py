#!/usr/bin/env python3
"""Replay synthetic Flash and reviewer decisions offline.

Read UTF-8 JSONL with positive integer IDs, expected routes, and two decisions
per row. A decision is a score and milliseconds, or null for a failure. Only
aggregate counts are printed.
"""

import argparse
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from decimal import Decimal, DecimalException, localcontext
import json
from pathlib import Path
import sys


_DEADLINE_MS = Decimal(3000)
# The fast score must pass both its confidence gate and its lead over 1 - score.
_MIN_FAST = max(Decimal('0.65'), (1 + Decimal('0.15')) / 2)
_ENGINES = ('flash', 'reviewer', 'pair')
_POLICIES = ('raw', 'deadline')


class InvalidInput(Exception):
    """Invalid input with a content-free error message."""


@dataclass(frozen=True)
class Decision:
    score: Decimal
    ms: Decimal

    @property
    def fast(self):
        return self.score >= _MIN_FAST


@dataclass
class Counts:
    hit: int = 0
    under: int = 0
    over: int = 0
    fast: int = 0
    reviews: int = 0
    late: int = 0
    failures: int = 0

    def add(self, expected_fast, chose_fast, *, review=False, late=False, failed=False):
        self.hit += chose_fast == expected_fast
        self.under += chose_fast and not expected_fast
        self.over += expected_fast and not chose_fast
        self.fast += chose_fast
        self.reviews += review
        self.late += late
        self.failures += failed


def _unique_fields(fields):
    obj = dict(fields)
    if len(obj) != len(fields):
        raise InvalidInput('duplicate field')
    return obj


def _nonfinite(_):
    raise InvalidInput('non-finite number')


def _number(value):
    if type(value) not in (int, Decimal):
        raise InvalidInput('expected a number')
    number = Decimal(value)
    if not number.is_finite():
        raise InvalidInput('non-finite number')
    return number


def _decision(value):
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() != {'score', 'ms'}:
        raise InvalidInput('expected a score and ms, or null')
    score = _number(value['score'])
    ms = _number(value['ms'])
    if not 0 <= score <= 1 or ms < 0:
        raise InvalidInput('score or ms out of range')
    return Decision(score, ms)


def _row(line):
    try:
        obj = json.loads(line.decode('utf-8'), parse_float=Decimal,
                         parse_constant=_nonfinite, object_pairs_hook=_unique_fields)
    except (ValueError, DecimalException, RecursionError):
        raise InvalidInput('invalid JSON') from None
    if not isinstance(obj, dict) or obj.keys() != {'id', 'expected', 'flash', 'reviewer'}:
        raise InvalidInput('unexpected row fields')
    if type(obj['id']) is not int or obj['id'] < 1:
        raise InvalidInput('expected a positive integer id')
    if obj['expected'] not in ('fast', 'strong'):
        raise InvalidInput('expected route must be fast or strong')
    return obj['id'], obj['expected'] == 'fast', _decision(obj['flash']), _decision(obj['reviewer'])


def _within_combined_deadline(first, second):
    larger, smaller = max(first, second), min(first, second)
    if larger > _DEADLINE_MS:
        return False
    if larger <= _DEADLINE_MS / 2:
        return True
    # A bounded subtraction preserves the exact boundary even with tiny decimals.
    with localcontext() as ctx:
        ctx.prec = max(4, len(larger.as_tuple().digits))
        return smaller <= _DEADLINE_MS - larger


def _record(counts, expected_fast, flash, reviewer, *, deadline):
    flash_late = flash is not None and deadline and flash.ms > _DEADLINE_MS
    reviewer_late = reviewer is not None and deadline and reviewer.ms > _DEADLINE_MS
    flash_fast = flash is not None and flash.fast and not flash_late
    reviewer_fast = reviewer is not None and reviewer.fast and not reviewer_late
    counts['flash'].add(expected_fast, flash_fast, late=flash_late, failed=flash is None)
    counts['reviewer'].add(expected_fast, reviewer_fast, late=reviewer_late, failed=reviewer is None)

    reviewed = flash_fast
    pair_late = flash_late or (reviewed and reviewer is not None and deadline
                               and not _within_combined_deadline(flash.ms, reviewer.ms))
    pair_failed = flash is None or (reviewed and reviewer is None)
    pair_fast = reviewed and reviewer_fast and not pair_late
    counts['pair'].add(expected_fast, pair_fast, review=reviewed, late=pair_late, failed=pair_failed)


def rows(lines):
    """Validate records before handing scores to an offline experiment."""
    seen = set()
    for line_no, line in enumerate(lines, 1):
        try:
            row_id, expected_fast, flash, reviewer = _row(line)
            if row_id in seen:
                raise InvalidInput('duplicate id')
        except InvalidInput as exc:
            raise InvalidInput(f'line {line_no}: {exc}') from None
        seen.add(row_id)
        yield row_id, expected_fast, flash, reviewer
    if not seen:
        raise InvalidInput('empty input')


def replay(lines):
    """Aggregate an iterable of UTF-8 JSONL byte strings."""
    counts = {policy: {engine: Counts() for engine in _ENGINES} for policy in _POLICIES}
    for n, (_, expected_fast, flash, reviewer) in enumerate(rows(lines), 1):
        _record(counts['raw'], expected_fast, flash, reviewer, deadline=False)
        _record(counts['deadline'], expected_fast, flash, reviewer, deadline=True)
    return {
        'n': n,
        **{engine: {policy: asdict(counts[policy][engine]) for policy in _POLICIES}
           for engine in _ENGINES},
    }


@dataclass
class Timing(Counts):
    blocked_by_review: int = 0
    blocked_by_fallback: int = 0
    detected_after_commit: int = 0
    false_alerts: int = 0
    audits_past_deadline: int = 0
    audit_failures: int = 0


def timing(lines):
    """Compare identical decisions at different points in a turn.

    A background review observes a committed Flash choice. A parallel
    review starts on every row, but is awaited only on a Flash-fast choice.
    Nulls are failures with unknown latency, never evidence of a correction.
    """
    totals = {k: Timing() for k in ('background', 'serial', 'parallel')}
    for n, (_, expected, flash, reviewer) in enumerate(rows(lines), 1):
        flash_late = flash is not None and flash.ms > _DEADLINE_MS
        eligible = flash is not None and flash.fast and not flash_late
        audit = totals['background']
        audit.add(expected, eligible, review=eligible, late=flash_late, failed=flash is None)
        if not eligible:
            for name in ('serial', 'parallel'):
                totals[name].add(expected, False, review=name == 'parallel',
                                 late=flash_late, failed=flash is None)
            continue

        failed = reviewer is None
        serial_late = not failed and not _within_combined_deadline(flash.ms, reviewer.ms)
        parallel_late = not failed and reviewer.ms > _DEADLINE_MS
        audit.audits_past_deadline += serial_late
        audit.audit_failures += failed
        if not failed and not reviewer.fast:
            audit.detected_after_commit += not expected
            audit.false_alerts += expected
        for name, late in (('serial', serial_late), ('parallel', parallel_late)):
            outcome = totals[name]
            fast = not failed and not late and reviewer.fast
            outcome.add(expected, fast, review=True, late=late, failed=failed)
            if not expected and not fast:
                if late or failed:
                    outcome.blocked_by_fallback += 1
                else:
                    outcome.blocked_by_review += 1
    return {'n': n, **{k: asdict(v) for k, v in totals.items()}}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog='Under means fast on a strong case. Over means strong on a fast case. '
               'Reviews counts pair consultations only. Raw ignores latency, so raw late is zero. '
               'Failures count only stages reached by each replay.',
        allow_abbrev=False,
    )
    parser.add_argument('input', nargs='?', default='-', metavar='JSONL',
                        help='input file, or - for stdin (the default)')
    parser.add_argument('--timing', action='store_true',
                        help='compare post-commit audit, serial gate and parallel gate')
    args, extra = parser.parse_known_args(argv)
    if extra:
        print('error: expected one JSONL input file or stdin', file=sys.stderr)
        return 2
    try:
        with (nullcontext(sys.stdin.buffer) if args.input == '-' else Path(args.input).open('rb')) as source:
            summary = timing(source) if args.timing else replay(source)
    except InvalidInput as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2
    except (OSError, ValueError):
        print('error: unable to read JSONL input', file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
