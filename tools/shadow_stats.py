#!/usr/bin/env python3
"""Production shadow statistics — read only.

Separates real production turns from everything else
----------------------------------------------------
A record counts as a *real* turn only when the session embedded in ``turn_id``
exists in the Hermes session database with a real messaging platform as its
source. Manual tests (``OFFLINE-TEST-*``, ``KILLTEST-*``), CLI one-shot sessions
and fault-injection runs are grouped into ``excluded`` buckets. Individual
turn IDs are used for classification only.

The reader never writes: telemetry files are read as text and the session
database is opened read-only.

Usage::

    HERMES_HOME=/opt/data python3 tools/shadow_stats.py [--json]
                                     [--group-by-generation] [--generation NAME]
                                     [--engine ENGINE]
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
from collections import Counter, defaultdict

HERMES_HOME = pathlib.Path(os.environ.get('HERMES_HOME') or '/opt/data')
LOGDIR = pathlib.Path(os.environ.get('JEV_LOG_DIR') or (HERMES_HOME / 'logs' / 'router'))
DB = os.environ.get('HERMES_STATE_DB') or str(HERMES_HOME / 'state.db')

# Platform sources that represent a genuine end-user turn.
REAL_SOURCES = {'feishu', 'lark', 'telegram', 'discord', 'slack', 'signal',
                'whatsapp', 'imessage', 'api_server'}
TEST_TURN_PREFIXES = ('OFFLINE-TEST', 'KILLTEST', 'MANUAL-TEST')
_NON_MESSAGING_SOURCES = ('cli', 'oneshot', 'cron', 'subagent')
_ROUTES = ('deepseek_flash', 'mimo_pro')
_PRIVACY_FALLBACK = 'LOCAL_PRIVACY_FALLBACK'
_SCORE_KINDS = {'jev': 'provider', 'deepseek_flash': 'self_report',
                'rules': 'heuristic', 'local': 'self_report'}
_ENGINES = (*_SCORE_KINDS, 'unknown')
_ERROR_LABELS = {
    'timeout', 'connection_error', 'credential_missing', 'invalid_local_config',
    'unknown_engine', 'http_403_organization_deactivated', 'malformed_response',
    'malformed_answer_type', 'malformed_unknown_choice', 'malformed_missing_probabilities',
    'malformed_confidence', 'urlerror_TimeoutError', 'urlerror_gaierror',
    'urlerror_ConnectionRefusedError', 'TimeoutError', 'JSONDecodeError',
    'RuntimeError', 'ValueError', 'OSError',
}
_HTTP_ERROR = re.compile(r'http_[1-5][0-9]{2}')

# Mirrors router.config.GENERATION_LEGACY. Records written before the deployment
# generation key existed carry no value and are reported under this label instead of being
# silently merged into a later generation's figures.
GENERATION_LEGACY = 'legacy_unversioned'
_GENERATION_UNKNOWN = 'unknown_generation'
_GENERATION_TOKEN = re.compile(r'[a-z0-9._-]{1,64}')


def load_records() -> list:
    recs = []
    for p in sorted(LOGDIR.glob('shadow-*.jsonl')):
        for line in p.read_text(errors='replace').splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(r, dict):
                continue
            r['_file'] = p.name
            recs.append(r)
    return recs


def session_sources() -> dict:
    import sqlite3
    try:
        c = sqlite3.connect(f'file:{DB}?mode=ro', uri=True)
        try:
            return {str(i): (s or '') for i, s in c.execute('SELECT id, source FROM sessions')}
        finally:
            c.close()
    except Exception:
        return {}


def classify(rec: dict, sources: dict) -> str:
    tid = rec.get('turn_id')
    if not isinstance(tid, str) or not tid:
        return 'excluded_no_turn_id'
    if tid.startswith(TEST_TURN_PREFIXES):
        return 'excluded_manual_test'
    sid = tid.split(':')[0]
    src = sources.get(sid)
    if src is None:
        return 'excluded_unknown_session'
    if isinstance(src, str) and src in REAL_SOURCES:
        return 'real'
    return f'excluded_source:{src}' if src in _NON_MESSAGING_SOURCES else 'excluded_source:other'


def is_feishu_shadow(rec: dict, sources: dict) -> bool:
    """Require the session store to corroborate the recorded human Feishu source."""
    if (rec.get('platform'), rec.get('turn_origin'), rec.get('mode')) != ('feishu', 'user', 'shadow'):
        return False
    if classify(rec, sources) != 'real':
        return False
    session, sep, turn = rec['turn_id'].partition(':')
    return bool(session and sep and turn.strip() and sources.get(session) in ('feishu', 'lark'))


def pct(vals: list, q: float):
    if not vals:
        return None
    xs = sorted(vals)
    k = max(0, min(len(xs) - 1, int(round(q * (len(xs) - 1)))))
    return xs[k]


def mean(vals: list):
    return round(sum(vals) / len(vals), 4) if vals else None


def dist(vals: list, edges: list) -> dict:
    out = {f'<{edges[0]}': 0}
    for a, b in zip(edges, edges[1:]):
        out[f'{a}-{b}'] = 0
    out[f'>={edges[-1]}'] = 0
    for v in vals:
        if v < edges[0]:
            out[f'<{edges[0]}'] += 1
            continue
        placed = False
        for a, b in zip(edges, edges[1:]):
            if a <= v < b:
                out[f'{a}-{b}'] += 1
                placed = True
                break
        if not placed:
            out[f'>={edges[-1]}'] += 1
    return out


def dossier_size_bucket(v) -> str:
    """Bucket the Routing Dossier token estimate.

    This measures the *routing input* size only. It is not the agent's conversation
    context size and not a prompt-cache size: those are runtime signals a future
    auto release would have to collect separately.
    """
    if v < 100:
        return '<100'
    if v < 150:
        return '100-150'
    if v < 250:
        return '150-250'
    if v < 400:
        return '250-400'
    return '>=400'


def generation_of(rec: dict) -> str:
    """Keep the operator-configured generation label under the same token contract as the writer."""
    value = rec.get('deployment_generation')
    if value is None or (isinstance(value, str) and not value.strip()):
        return GENERATION_LEGACY
    if isinstance(value, str) and _GENERATION_TOKEN.fullmatch(value.strip()):
        return value.strip()
    return _GENERATION_UNKNOWN


def decision_engine(rec: dict) -> str:
    """Pre-engine records used JEV. An explicit malformed value has unknown provenance."""
    value = rec.get('decision_engine', 'jev')
    return value if isinstance(value, str) and value in _SCORE_KINDS else 'unknown'


def _error_label(value) -> str:
    if isinstance(value, str) and (value in _ERROR_LABELS or _HTTP_ERROR.fullmatch(value)):
        return value
    return 'other'


def _route_label(rec: dict) -> str:
    route = rec.get('route')
    if route in _ROUTES or route == _PRIVACY_FALLBACK:
        return route
    if isinstance(route, str) and route.startswith('ERROR:'):
        return 'ERROR:' + _error_label(route.partition(':')[2])
    return 'ERROR'


def _decision_succeeded(rec: dict) -> bool:
    return rec.get('success') is True and rec.get('route') in _ROUTES


def _samples(rows: list, field: str, maximum: int = 2**53 - 1) -> list:
    # Reject non-finite values and bools as well as out-of-range measurements.
    return [value for r in rows if type(value := r.get(field)) in (int, float) and 0 <= value <= maximum]


def _numeric_summary(values: list) -> dict:
    return {'n': len(values), 'mean': mean(values), 'p50': pct(values, 0.5),
            'p95': pct(values, 0.95), 'max': max(values) if values else None}


def _summarize(rows: list) -> dict:
    """Aggregate only structured metadata. Each row describes a single engine evaluation."""
    attempts = [r for r in rows if r.get('route') != _PRIVACY_FALLBACK]
    ok = [r for r in attempts if _decision_succeeded(r)]
    errors = Counter(_error_label(r.get('error')) for r in attempts if not _decision_succeeded(r))
    engines = {decision_engine(r) for r in attempts}
    mixed_engines = len(engines) > 1
    engine = next(iter(engines)) if len(engines) == 1 else None
    score_kind = _SCORE_KINDS.get(engine)
    scored = [r for r in ok if r.get('score_kind', score_kind) == score_kind] if score_kind else []
    conf = _samples(scored, 'confidence', 1)
    margins = [abs(r['p_deepseek'] - r['p_mimo']) for r in scored
               if type(r.get('p_deepseek')) in (int, float) and 0 <= r['p_deepseek'] <= 1
               and type(r.get('p_mimo')) in (int, float) and 0 <= r['p_mimo'] <= 1]
    # A combined time/token figure would describe a blend of different workflows.
    measured = [] if mixed_engines else attempts
    lat = _numeric_summary([int(v) for v in _samples(measured, 'latency_ms')])
    tokens = {}
    for field in ('input_tokens', 'output_tokens'):
        values = [v for v in _samples(measured, field) if type(v) is int]
        tokens[field] = {'total': sum(values), **_numeric_summary(values)}
    routes_ok = Counter(r['route'] for r in ok)
    route_pct = {k: round(100.0 * v / len(ok), 1) for k, v in routes_ok.items()}
    error_pct = round(100.0 * (len(attempts) - len(ok)) / len(attempts), 1) if attempts else 0.0
    would_execute = None
    if len({generation_of(r) for r in rows}) == 1 and (not attempts or score_kind):
        would_execute = dict(Counter(
            r['would_execute'] if r.get('would_execute') in _ROUTES else 'None' for r in attempts))
    return {
        'real_turns': len(rows),
        'real_success': len(ok),
        'real_failure': len(attempts) - len(ok),
        'decision_attempts': len(attempts),
        'no_decision_count': len(rows) - len(attempts),
        'routes': dict(Counter(_route_label(r) for r in rows)),
        'route_counts_success': dict(routes_ok),
        'route_pct': {} if mixed_engines else route_pct,
        'would_execute': would_execute,
        'score_kind': score_kind,
        'confidence_median': pct(conf, 0.5),
        'confidence': {'n': len(conf), 'mean': mean(conf), 'median': pct(conf, 0.5),
                       'p10': pct(conf, 0.10), 'p90': pct(conf, 0.90)},
        'margin': {'n': len(margins), 'mean': mean(margins), 'median': pct(margins, 0.5),
                   'distribution': dist(margins, [0.05, 0.15, 0.3, 0.5])},
        'latency_p50': lat['p50'],
        'latency': lat,
        'tokens': tokens,
        'error_count': sum(errors.values()),
        'errors': dict(errors),
        'error_pct': None if mixed_engines else error_pct,
        'privacy_fallback': len(rows) - len(attempts),
    }


def _by_engine(rows: list) -> dict:
    groups = defaultdict(list)
    for row in rows:
        groups[decision_engine(row)].append(row)
    return {engine: _summarize(groups[engine]) for engine in _ENGINES if engine in groups}


def build(recs: list, sources: dict, generation: str | None = None, engine: str | None = None) -> dict:
    if generation:
        recs = [r for r in recs if generation_of(r) == generation]
    if engine is not None:
        recs = [r for r in recs if decision_engine(r) == engine]
    buckets = defaultdict(list)
    for r in recs:
        buckets[classify(r, sources)].append(r)

    real = buckets.get('real', [])
    ok = [r for r in real if _decision_succeeded(r)]
    cats = ('tool_use', 'shell', 'coding', 'debugging', 'research', 'long_context',
            'destructive_action', 'production_change')
    cat_route = {c: Counter(r['route'] for r in ok if r.get(c) is True) for c in cats}
    tl_route = defaultdict(Counter)
    ctx_route = defaultdict(Counter)
    for r in ok:
        length = r.get('task_length')
        tl_route[length if length in ('short', 'medium', 'long') else 'unknown'][r['route']] += 1
        v = r.get('dossier_token_estimate')
        if type(v) in (int, float) and 0 <= v <= 2**53 - 1:
            ctx_route[dossier_size_bucket(v)][r['route']] += 1

    gen_rows = defaultdict(list)
    for row in real:
        gen_rows[generation_of(row)].append(row)
    gens = sorted(gen_rows)
    by_gen = {g: {**_summarize(gen_rows[g]), 'by_engine': _by_engine(gen_rows[g])} for g in gens}
    by_engine = _by_engine(real)
    mixed_engines = sum(b['decision_attempts'] > 0 for b in by_engine.values()) > 1
    excluded = {k: len(v) for k, v in buckets.items() if k != 'real'}
    summary = _summarize(real)
    if mixed_engines:
        note = 'mixed decision engines: read by_engine or use --engine ENGINE'
    elif len(gens) != 1:
        note = 'would_execute requires a single deployment generation; use --generation NAME'
    elif summary['would_execute'] is None:
        note = 'would_execute requires a known decision engine'
    else:
        note = 'single deployment generation'
    return {
        **summary,
        'generations': gens,
        'mixed_generations': len(gens) > 1,
        'by_generation': by_gen,
        'would_execute_by_generation': {g: by_gen[g]['would_execute'] for g in gens},
        'would_execute_note': note,
        'by_engine': by_engine,
        'mixed_engines': mixed_engines,
        'category_route': {k: dict(v) for k, v in cat_route.items()},
        'task_length_route': {k: dict(v) for k, v in tl_route.items()},
        'dossier_size_bucket_route': {k: dict(v) for k, v in ctx_route.items()},
        'excluded': excluded,
        # Retain the legacy API key. Raw turn identifiers are not report data.
        'excluded_turn_ids': {k: [] for k in excluded},
        'total_records': len(recs),
    }


def render(s: dict) -> str:
    L = []
    L.append('=== Production shadow statistics ===')
    L.append(f"records: {s['total_records']}  |  real records: {s['real_turns']}")
    L.append(f"excluded: {s['excluded']}")
    L.append('')
    L.append('decision engines (each real record represents one evaluation or privacy fallback):')
    for engine, b in s['by_engine'].items():
        L.append(f"  [{engine}] success={b['real_success']} failure={b['real_failure']} "
                 f"privacy_fallback={b['privacy_fallback']}")
        L.append(f"    recommendations={b['route_counts_success']} share_pct={b['route_pct']}")
        L.append(f"    errors={b['errors']} latency_ms={b['latency']}")
        L.append(f"    tokens={b['tokens']}")
        if b['score_kind']:
            L.append(f"    score_kind={b['score_kind']} confidence={b['confidence']} margin={b['margin']}")
    L.append('')
    L.append(f"deployment generations (real turns): {s['generations']}")
    if s['mixed_generations']:
        L.append('  WARNING: more than one deployment generation is present. would_execute /')
        L.append('  routing-policy figures are NOT comparable across generations and are')
        L.append('  therefore reported per generation; the mixed raw totals above are counts')
        L.append('  only and must not be quoted as a canonical routing figure.')
    for g, b in s['by_generation'].items():
        L.append(f"  [{g}] real={b['real_turns']} success={b['real_success']} "
                 f"routes={b['routes']} would_execute={b['would_execute']} "
                 f"conf_median={b['confidence_median']} latency_p50={b['latency_p50']}")
    if not s['mixed_generations'] and not s['mixed_engines']:
        L.append(f"  would_execute: {s['would_execute']}")
    if s['mixed_engines']:
        L.append('  Engines use different score scales. Use --engine ENGINE for single-engine task counts.')
    L.append('')
    L.append('task category x route:')
    for k, v in s['category_route'].items():
        if v:
            L.append(f'  {k}: {v}')
    L.append(f"task_length x route: {s['task_length_route']}")
    L.append('routing-input size proxy — Routing Dossier token-estimate bucket x route')
    L.append('(this is the sanitised dossier size, NOT the agent conversation context'
             ' or prompt-cache size)')
    for k, v in s['dossier_size_bucket_route'].items():
        L.append(f'  {k}: {v}')
    return '\n'.join(L)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Summarize shadow decision records.')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--generation')
    parser.add_argument('--group-by-generation', action='store_true',
                        help='include generation groups (enabled by default)')
    parser.add_argument('--engine', choices=_ENGINES, help='restrict the report to one decision engine')
    args = parser.parse_args(argv)
    s = build(load_records(), session_sources(), generation=args.generation, engine=args.engine)
    if args.json:
        print(json.dumps(s, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print(render(s))
    return 0


if __name__ == '__main__':
    sys.exit(main())
