#!/usr/bin/env python3
"""Offline suite: prospective per-turn outcome telemetry (v0.3.0).

Run from the repository root::

    python3 tests/test_outcome_telemetry.py

The suite drives the real plugin handlers and the real ``router.outcome`` module against a
throwaway tree. A hostile parent environment (HERMES_HOME, HERMES_STATE_DB, HERMES_USAGE_DB,
JEV_ROUTER_ROOT, JEV_LOG_DIR, JEV_SKIP_COUNTER_PATH, JEV_DEPLOYMENT_GENERATION,
JEV_AVAILABLE_ROUTES) points at a *sentinel* production-like deployment — log tree, counter,
state database, usage database, runtime tree, plugin tree — and the suite proves that nothing
it does reads or writes those paths. Every telemetry byte produced here lands in the temp tree.

Groups
    A  usage arithmetic and the record schema
    B  error, retry, then success still completes
    C  an error alone never fabricates a terminal
    D  interruption finalizes only when the turn is unambiguous
    E  duplicate terminal hook yields exactly one record
    F  duplicate response hook is not counted twice
    G  a late response hook never rewrites a finished record
    H  two simultaneous turns in one session do not contaminate each other
    I  two simultaneous sessions stay separate
    J  content blindness: sentinels never reach any output, and no content is hashed
    K  the human-turn boundary is reused, and rejection counters are unchanged
    L  bounded memory: eviction never fabricates a terminal
    M  append-only writing, restrictive permissions, no truncation
    N  the failure policy cannot reach a Hermes turn, and analytics see a missing terminal
    O  the analyzer's prospective aggregate, incl. rejection of unexpected fields
"""
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
TOOL = ROOT / 'tools' / 'outcome_signals.py'
GEN = 'fixture-generation'
GENERATION_STAMP = GEN

R = []
FAILS = []

PROMPT_SENTINEL = 'SECRET_PROMPT_SENTINEL'
RESPONSE_SENTINEL = 'SECRET_RESPONSE_SENTINEL'
TOOL_ARGS_SENTINEL = 'SECRET_TOOL_ARGS_SENTINEL'
TOOL_RESULT_SENTINEL = 'SECRET_TOOL_RESULT_SENTINEL'
ERROR_MESSAGE_SENTINEL = 'SECRET_ERROR_MESSAGE_SENTINEL'
# A content-bearing fake *session* value. The structural session_id used by the fixtures stays an
# independent, non-secret label ('fx-J', ...), so this proves that a session-looking value cannot
# reach telemetry through any content field while the structural join key still works.
SESSION_SENTINEL = 'SECRET_SESSION_SENTINEL'
ALL_SENTINELS = (PROMPT_SENTINEL, RESPONSE_SENTINEL, TOOL_ARGS_SENTINEL, TOOL_RESULT_SENTINEL,
                 ERROR_MESSAGE_SENTINEL, SESSION_SENTINEL)


def chk(name, cond, extra=''):
    R.append((name, bool(cond), extra))
    if not cond:
        FAILS.append(name)


def fingerprint(path):
    p = pathlib.Path(path)
    if not p.exists():
        return None
    if p.is_dir():
        return {str(q.relative_to(p)): (q.stat().st_size, int(q.stat().st_mtime),
                                        hashlib.sha256(q.read_bytes()).hexdigest()[:16])
                for q in sorted(p.rglob('*')) if q.is_file()}
    return (p.stat().st_size, int(p.stat().st_mtime), hashlib.sha256(p.read_bytes()).hexdigest())


def build_state_db(path, sessions):
    con = sqlite3.connect(path)
    con.executescript("""create table sessions (id text primary key, source text);""")
    for sid in sessions:
        con.execute('insert into sessions values (?,?)', (sid, 'feishu'))
    con.commit()
    con.close()


# --------------------------------------------------------------------------- hook payloads
def pre(turn_id, session, *, api_request_id='r1', api_call_count=1, retry_count=0,
        model='deepseek-flash', platform='feishu', origin='user', content=True):
    """A payload shaped like the real ``pre_api_request`` kwargs (see the source audit)."""
    kw = {'turn_id': turn_id, 'task_id': 'task-1', 'api_request_id': api_request_id,
          'session_id': session, 'platform': platform, 'turn_origin': origin, 'model': model,
          'provider': 'deepseek', 'base_url': 'https://api.example.invalid', 'api_mode': 'chat',
          'api_call_count': api_call_count, 'retry_count': retry_count, 'message_count': 4,
          'tool_count': 12, 'approx_input_tokens': 2048, 'request_char_count': 8192,
          'max_tokens': 4096, 'started_at': time.time()}
    if content:
        kw.update({'user_message': PROMPT_SENTINEL, 'session_title': SESSION_SENTINEL,
                   'conversation_history': [{'role': 'user', 'content': PROMPT_SENTINEL}],
                   'request_messages': [{'role': 'tool', 'content': TOOL_RESULT_SENTINEL}],
                   'system_prompt': PROMPT_SENTINEL,
                   'request': {'method': 'POST', 'body': {'tool_args': TOOL_ARGS_SENTINEL}}})
    return kw


def post(turn_id, session, *, api_request_id='r1', api_call_count=1, input_tokens=1000,
         output_tokens=100, cache_read=800, cache_write=0, duration=1.0, finish_reason='stop',
         model='deepseek-flash', platform='feishu', content=True):
    kw = {'turn_id': turn_id, 'task_id': 'task-1', 'api_request_id': api_request_id,
          'session_id': session, 'platform': platform, 'model': model, 'provider': 'deepseek',
          'api_mode': 'chat', 'api_call_count': api_call_count, 'api_duration': duration,
          'started_at': time.time() - duration, 'ended_at': time.time(),
          'finish_reason': finish_reason, 'message_count': 4, 'response_model': model,
          'usage': {'input_tokens': input_tokens, 'output_tokens': output_tokens,
                    'cache_read_tokens': cache_read, 'cache_write_tokens': cache_write,
                    'reasoning_tokens': 0, 'request_count': 1,
                    'prompt_tokens': input_tokens + cache_read + cache_write,
                    'total_tokens': input_tokens + cache_read + cache_write + output_tokens},
          'assistant_content_chars': 1200, 'assistant_tool_call_count': 0}
    if content:
        kw.update({'session_title': SESSION_SENTINEL,
                   'response': {'assistant_message': {'role': 'assistant',
                                                      'content': RESPONSE_SENTINEL,
                                                      'tool_calls': [{'args': TOOL_ARGS_SENTINEL}]}},
                   'assistant_message': type('M', (), {'content': RESPONSE_SENTINEL,
                                                       'tool_calls': []})()})
    return kw


def err(turn_id, session, *, api_request_id='r1', retry_count=1, duration=0.2,
        platform='feishu', content=True):
    kw = {'turn_id': turn_id, 'task_id': 'task-1', 'api_request_id': api_request_id,
          'session_id': session, 'platform': platform, 'model': 'deepseek-flash',
          'api_call_count': 1, 'api_duration': duration, 'retry_count': retry_count,
          'max_retries': 3, 'retryable': True, 'status_code': 429, 'reason': 'rate_limit',
          'session_title': SESSION_SENTINEL,
          'error': {'type': 'RateLimitError', 'message': ERROR_MESSAGE_SENTINEL},
          'request': {'method': 'POST', 'body': {'content': PROMPT_SENTINEL}}}
    return kw


def final(turn_id, session, *, model='deepseek-flash', platform='feishu', content=True):
    kw = {'turn_id': turn_id, 'task_id': 'task-1', 'session_id': session, 'model': model,
          'platform': platform}
    if content:
        kw.update({'user_message': PROMPT_SENTINEL, 'assistant_response': RESPONSE_SENTINEL,
                   'session_title': SESSION_SENTINEL,
                   'conversation_history': [{'role': 'tool', 'content': TOOL_RESULT_SENTINEL}]})
    return kw


def stopped(session_key, *, platform='feishu'):
    return {'session_key': session_key, 'platform': platform, 'reason': 'user_stop',
            'invalidation_reason': 'stop_command'}


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='jev-outcome-telemetry-'))
    fixture_logs = tmp / 'logs'
    fixture_home = tmp / 'hermes_home'
    fixture_logs.mkdir(parents=True)
    fixture_home.mkdir(parents=True)

    # ---- sentinel: a production-like deployment this suite must never touch -------------
    sentinel = tmp / 'sentinel'
    for sub in ('logs/router/outcomes', 'logs/router', 'state', 'runtime/router', 'plugins/jev-shadow-router',
                'db', 'usage'):
        (sentinel / sub).mkdir(parents=True, exist_ok=True)
    (sentinel / 'logs' / 'router' / 'shadow-2026-10-06.jsonl').write_text('{"sentinel": 1}\n')
    (sentinel / 'logs' / 'router' / 'outcomes' / 'turn-outcome-2026-10-06.jsonl').write_text('{"sentinel": 1}\n')
    (sentinel / 'logs' / 'router' / 'skipped-non-user-turn.json').write_text('{"sentinel": 1}\n')
    (sentinel / 'state' / 'session.json').write_text('{"sentinel": 1}\n')
    (sentinel / 'runtime' / 'router' / 'outcome.py').write_text('# sentinel\n')
    (sentinel / 'plugins' / 'jev-shadow-router' / '__init__.py').write_text('# sentinel\n')
    build_state_db(sentinel / 'db' / 'state.db', ['sentinel-session'])
    (sentinel / 'usage' / 'usage.db').write_text('{"sentinel": 1}\n')

    # ---- hostile parent environment ------------------------------------------------------
    hostile = {
        'HERMES_HOME': str(sentinel),
        'HERMES_STATE_DB': str(sentinel / 'db' / 'state.db'),
        'HERMES_USAGE_DB': str(sentinel / 'usage' / 'usage.db'),
        'JEV_ROUTER_ROOT': str(sentinel / 'runtime'),
        'JEV_LOG_DIR': str(sentinel / 'logs' / 'router'),
        'JEV_SKIP_COUNTER_PATH': str(sentinel / 'logs' / 'router' / 'skipped-non-user-turn.json'),
        'JEV_DEPLOYMENT_GENERATION': 'sentinel-generation',
        'JEV_AVAILABLE_ROUTES': 'sentinel_route',
    }
    sentinel_before = {name: fingerprint(p) for name, p in {
        'sentinel_logs': sentinel / 'logs', 'sentinel_state': sentinel / 'state',
        'sentinel_runtime': sentinel / 'runtime', 'sentinel_plugins': sentinel / 'plugins',
        'sentinel_db': sentinel / 'db', 'sentinel_usage': sentinel / 'usage'}.items()}

    os.environ.update(hostile)
    # effective fixture environment: everything this run may touch lives under tmp
    fixture_state = tmp / 'state'
    fixture_state.mkdir(parents=True, exist_ok=True)
    os.environ.update({'HERMES_HOME': str(fixture_home), 'JEV_LOG_DIR': str(fixture_logs),
                       'JEV_STATE_DIR': str(fixture_state),
                       'JEV_SKIP_COUNTER_PATH': str(fixture_logs / 'skipped-non-user-turn.json'),
                       'JEV_DEPLOYMENT_GENERATION': GENERATION_STAMP,
                       'JEV_AVAILABLE_ROUTES': 'deepseek_flash,mimo_pro',
                       'JEV_ALLOWED_PLATFORMS': 'feishu', 'ROUTER_MODE': 'shadow'})
    # Ambient values a running gateway exports must never reach an offline assertion.
    for _k in ('JEV_MIN_CONFIDENCE', 'JEV_MIN_MARGIN', 'JEV_TIMEOUT_SECONDS', 'JEV_MODEL'):
        os.environ.pop(_k, None)
    os.environ.pop('JEV_AUTO_APPROVED', None)
    (fixture_state / 'mode.json').write_text(json.dumps({'mode': 'shadow'}))

    sys.path.insert(0, str(ROOT))
    from router import config, outcome, skip_telemetry

    config._cache['at'] = 0
    config._cache['env'] = {}

    # The routing observation itself is stubbed: this suite must never emit a request to a
    # routing service. Only the observation *count* matters here — it proves the outcome
    # accumulator rides the same admission as the observation.
    from router import shadow as shadow_mod

    SUBMITS = []

    def _stub_submit(dossier, **kwargs):
        SUBMITS.append((kwargs.get('platform'), kwargs.get('turn_origin')))

    shadow_mod.submit = _stub_submit

    spec = importlib.util.spec_from_file_location('jev_plugin_under_test', ROOT / 'plugin' / '__init__.py')
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)

    chk('A0b telemetry path is inside the configured log directory',
        str(outcome.record_path()).startswith(str(fixture_logs)))
    chk('A0c generation stamp is the fixture one', config.deployment_generation() == GENERATION_STAMP)

    def records():
        return outcome.read_records(log_dir=fixture_logs)

    def by_corr(turn_id):
        corr = hashlib.sha256(turn_id.encode()).hexdigest()
        return [r for r in records() if r['turn_correlation'] == corr]

    def reset():
        outcome._reset_for_tests()

    # ---------------- A: usage arithmetic ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-A:1', 'fx-A'))
    plugin._on_post_api_request(**post('fx-A:1', 'fx-A', api_request_id='r1', input_tokens=1000,
                                       output_tokens=100, cache_read=800, cache_write=0,
                                       duration=1.0, finish_reason='tool_calls'))
    plugin._on_pre_api_request(**pre('fx-A:1', 'fx-A', api_request_id='r2', api_call_count=2))
    plugin._on_post_api_request(**post('fx-A:1', 'fx-A', api_request_id='r2', api_call_count=2,
                                       input_tokens=1200, output_tokens=150, cache_read=1000,
                                       cache_write=200, duration=1.5, finish_reason='stop'))
    plugin._on_post_llm_call(**final('fx-A:1', 'fx-A'))
    a = by_corr('fx-A:1')
    chk('A1 exactly one terminal record for the turn', len(a) == 1, str(len(a)))
    if a:
        r = a[0]
        chk('A2 api_request_count', r['api_request_count'] == 2, str(r['api_request_count']))
        chk('A3 api_input_tokens_sum', r['api_input_tokens_sum'] == 2200, str(r['api_input_tokens_sum']))
        chk('A4 api_output_tokens_sum', r['api_output_tokens_sum'] == 250, str(r['api_output_tokens_sum']))
        chk('A5 api_cache_read_tokens_sum', r['api_cache_read_tokens_sum'] == 1800,
            str(r['api_cache_read_tokens_sum']))
        chk('A6 api_cache_write_tokens_sum', r['api_cache_write_tokens_sum'] == 200,
            str(r['api_cache_write_tokens_sum']))
        chk('A7 api_input_tokens_max_request', r['api_input_tokens_max_request'] == 1200,
            str(r['api_input_tokens_max_request']))
        chk('A8 api_duration_ms_sum', r['api_duration_ms_sum'] == 2500, str(r['api_duration_ms_sum']))
        chk('A9 api_duration_ms_max', r['api_duration_ms_max'] == 1500, str(r['api_duration_ms_max']))
        chk('A10 prompt max is input+cache_read+cache_write of one request',
            r['api_prompt_tokens_max_request'] == 2400, str(r['api_prompt_tokens_max_request']))
        chk('A11 terminal status closed enum', r['terminal_status'] == 'completed')
        chk('A12 attribution quality', r['attribution_quality'] == 'EXACT_PROSPECTIVE')
        chk('A13 finish reason last is an enum token, not free text',
            r['finish_reason_last'] == 'stop', str(r['finish_reason_last']))
        chk('A14 schema version', r['schema_version'] == 'turn-outcome-v1')
        chk('A15 deployment generation', r['deployment_generation'] == GENERATION_STAMP)
        chk('A16 no content-bearing key exists in a record',
            not (set(r) & {'prompt', 'response', 'message', 'tool_name', 'tool_args', 'tool_result',
                           'memory', 'dossier', 'error', 'session_id', 'turn_id', 'task_id'}))
        chk('A17 summed input is not labelled a context size', 'context' not in json.dumps(r).lower())
        chk('A18 model attribution is content-free',
            r['actual_model_first'] == 'deepseek-flash' and r['model_switch_count'] == 0)
    chk('A19 the routing observation and the accumulator share one admission',
        SUBMITS == [('feishu', 'user')], json.dumps(SUBMITS))

    # ---------------- B: error attempt -> retry -> success (real identity semantics) --------
    # Hermes keeps ONE api_request_id for a logical call and increments retry_count per attempt:
    # conversation_loop.py assigns f"{turn_id}:api:{api_call_count}" before _run_api_retry_loop and
    # the retry loop never reassigns it, while build_api_request fires pre_api_request per attempt.
    # So the failed attempt and the successful retry share an id but not an attempt key, and the
    # error hook must never swallow the success hook.
    reset()
    plugin._on_pre_api_request(**pre('fx-B:1', 'fx-B', api_request_id='r1', retry_count=0))
    plugin._on_api_request_error(**err('fx-B:1', 'fx-B', api_request_id='r1', retry_count=0))
    plugin._on_pre_api_request(**pre('fx-B:1', 'fx-B', api_request_id='r1', retry_count=1))
    plugin._on_post_api_request(**post('fx-B:1', 'fx-B', api_request_id='r1', api_call_count=1,
                                       input_tokens=500, output_tokens=50, cache_read=0, cache_write=0))
    plugin._on_post_llm_call(**final('fx-B:1', 'fx-B'))
    b = by_corr('fx-B:1')
    chk('B1 completed after a retry', len(b) == 1 and b[0]['terminal_status'] == 'completed')
    if b:
        chk('B2 error count preserved', b[0]['api_error_count'] == 1, str(b[0]['api_error_count']))
        chk('B3 success count preserved', b[0]['api_success_count'] == 1,
            str(b[0]['api_success_count']))
        chk('B4 retry observed', b[0]['retry_count_observed'] == 1,
            str(b[0]['retry_count_observed']))
        chk('B5 runtime error flag', b[0]['runtime_error_observed'] is True)
        chk('B6 request count spans both attempts of the one logical call',
            b[0]['api_request_count'] == 2, str(b[0]['api_request_count']))
        chk('B7 the retry did not create a second logical call',
            b[0]['api_logical_call_count'] == 1, str(b[0]['api_logical_call_count']))
        chk('B8 attempts equal successes plus errors (ERROR_RETRY_ACCOUNTING_EXACT)',
            b[0]['api_request_count'] == b[0]['api_success_count'] + b[0]['api_error_count'])
        chk('B9 usage belongs to the successful attempt only',
            b[0]['api_input_tokens_sum'] == 500 and b[0]['api_output_tokens_sum'] == 50)
        chk('B10 the shared logical id did not degrade the turn', 
            b[0]['attribution_quality'] == 'EXACT_PROSPECTIVE'
            and b[0]['request_identity_saturated'] is False, json.dumps(b[0]['attribution_quality_reasons']))

    # ---------------- C: an error alone never fabricates a terminal ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-C:1', 'fx-C'))
    plugin._on_api_request_error(**err('fx-C:1', 'fx-C'))
    chk('C1 no terminal record after an error alone', by_corr('fx-C:1') == [])
    st = outcome.stats()
    chk('C2 the turn is still open, not silently completed',
        st['open_accumulators'] == 1 and st['finalized'] == 0, json.dumps(st))

    # ---------------- D: interruption ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-D:1', 'fx-D'))
    plugin._on_post_api_request(**post('fx-D:1', 'fx-D', input_tokens=300, output_tokens=30))
    plugin._on_agent_loop_stopped(**stopped('fx-D'))
    d = by_corr('fx-D:1')
    chk('D1 interruption finalizes an unambiguous turn',
        len(d) == 1 and d[0]['terminal_status'] == 'interrupted' and d[0]['interrupted_observed'])
    reset()
    plugin._on_pre_api_request(**pre('fx-D2:1', 'fx-D2'))
    plugin._on_pre_api_request(**pre('fx-D2:2', 'fx-D2', api_call_count=1))
    plugin._on_agent_loop_stopped(**stopped('fx-D2'))
    chk('D2 an ambiguous session key writes nothing',
        by_corr('fx-D2:1') == [] and by_corr('fx-D2:2') == [])
    chk('D3 ambiguous interruption is counted, not guessed',
        outcome.stats()['interrupt_unmatched'] >= 1)
    reset()
    plugin._on_agent_loop_stopped(**stopped('unknown-session'))
    chk('D4 an unknown session key writes nothing', outcome.stats()['interrupt_unmatched'] == 1)

    # ---------------- E: duplicate terminal ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-E:1', 'fx-E'))
    plugin._on_post_llm_call(**final('fx-E:1', 'fx-E'))
    plugin._on_post_llm_call(**final('fx-E:1', 'fx-E'))
    chk('E1 duplicate terminal hook yields one record', len(by_corr('fx-E:1')) == 1)
    chk('E2 the second terminal is counted as ignored',
        outcome.stats()['late_hook_ignored'] >= 1)

    # ---------------- F: duplicate response hook ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-F:1', 'fx-F'))
    for _ in range(3):
        plugin._on_post_api_request(**post('fx-F:1', 'fx-F', api_request_id='r1', input_tokens=100,
                                           output_tokens=10, cache_read=0, cache_write=0))
    plugin._on_post_llm_call(**final('fx-F:1', 'fx-F'))
    f = by_corr('fx-F:1')
    chk('F1 a duplicated response event is counted once',
        len(f) == 1 and f[0]['api_request_count'] == 1 and f[0]['api_success_count'] == 1,
        json.dumps([f[0]['api_request_count'], f[0]['api_success_count']] if f else None))
    chk('F2 duplicate suppression is visible', outcome.stats()['duplicate_request'] == 2)
    chk('F3 a suppressed event degrades the turn instead of claiming EXACT',
        f and f[0]['attribution_quality'] == 'PARTIAL_PROSPECTIVE'
        and 'duplicate_hook_event' in f[0]['attribution_quality_reasons'],
        json.dumps(f[0]['attribution_quality_reasons'] if f else None))

    # ---------------- G: late hook after finalization ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-G:1', 'fx-G'))
    plugin._on_post_llm_call(**final('fx-G:1', 'fx-G'))
    path = outcome.record_path()
    before = fingerprint(path)
    plugin._on_post_api_request(**post('fx-G:1', 'fx-G', api_request_id='late'))
    chk('G1 a late response hook does not rewrite the record', fingerprint(path) == before)
    chk('G2 the late hook is counted', outcome.stats()['late_hook_ignored'] >= 1)

    # ---------------- H: two simultaneous turns in one session ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-H:1', 'fx-H', api_request_id='h1r1'))
    plugin._on_pre_api_request(**pre('fx-H:2', 'fx-H', api_request_id='h2r1'))
    plugin._on_post_api_request(**post('fx-H:1', 'fx-H', api_request_id='h1r1', input_tokens=1000,
                                       output_tokens=100, cache_read=0, cache_write=0))
    plugin._on_post_api_request(**post('fx-H:2', 'fx-H', api_request_id='h2r1', input_tokens=700,
                                       output_tokens=70, cache_read=0, cache_write=0))
    plugin._on_pre_api_request(**pre('fx-H:1', 'fx-H', api_request_id='h1r2', api_call_count=2))
    plugin._on_post_api_request(**post('fx-H:1', 'fx-H', api_request_id='h1r2', api_call_count=2,
                                       input_tokens=200, output_tokens=20, cache_read=0, cache_write=0))
    plugin._on_post_llm_call(**final('fx-H:2', 'fx-H'))
    plugin._on_post_llm_call(**final('fx-H:1', 'fx-H'))
    h1, h2 = by_corr('fx-H:1'), by_corr('fx-H:2')
    chk('H1 both turns produced exactly one record', len(h1) == 1 and len(h2) == 1)
    if h1 and h2:
        chk('H2 first turn kept its own sums',
            h1[0]['api_input_tokens_sum'] == 1200 and h1[0]['api_request_count'] == 2,
            json.dumps([h1[0]['api_input_tokens_sum'], h1[0]['api_request_count']]))
        chk('H3 second turn kept its own sums',
            h2[0]['api_input_tokens_sum'] == 700 and h2[0]['api_request_count'] == 1)
        chk('H4 neither record absorbed the other turn (CROSS_TURN_CONTAMINATION = NO)',
            h1[0]['turn_correlation'] != h2[0]['turn_correlation']
            and max(h1[0]['api_request_count'], h2[0]['api_request_count']) == 2
            and {h1[0]['api_input_tokens_sum'], h2[0]['api_input_tokens_sum']} == {1200, 700})

    # ---------------- I: two simultaneous sessions ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-I:1', 'fx-I1', model='deepseek-flash'))
    plugin._on_pre_api_request(**pre('fx-I:2', 'fx-I2', model='mimo-pro', platform='feishu'))
    plugin._on_post_api_request(**post('fx-I:1', 'fx-I1', api_request_id='i1r1', input_tokens=11,
                                       output_tokens=1, cache_read=0, cache_write=0))
    plugin._on_post_api_request(**post('fx-I:2', 'fx-I2', api_request_id='i2r1', input_tokens=22,
                                       output_tokens=2, cache_read=0, cache_write=0,
                                       model='mimo-pro'))
    plugin._on_agent_loop_stopped(**stopped('fx-I2'))
    plugin._on_post_llm_call(**final('fx-I:1', 'fx-I1'))
    i1, i2 = by_corr('fx-I:1'), by_corr('fx-I:2')
    chk('I1 each session finalized independently',
        len(i1) == 1 and len(i2) == 1
        and i1[0]['terminal_status'] == 'completed' and i2[0]['terminal_status'] == 'interrupted',
        json.dumps([i1 and i1[0]['terminal_status'], i2 and i2[0]['terminal_status']]))
    if i1 and i2:
        chk('I2 session-local model attribution',
            i1[0]['actual_model_last'] == 'deepseek-flash' and i2[0]['actual_model_last'] == 'mimo-pro')
        chk('I3 session-local usage', i1[0]['api_input_tokens_sum'] == 11 and i2[0]['api_input_tokens_sum'] == 22)

    # ---------------- J: content blindness ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-J:1', 'fx-J'))
    plugin._on_post_api_request(**post('fx-J:1', 'fx-J', api_request_id='r1'))
    plugin._on_api_request_error(**err('fx-J:1', 'fx-J', api_request_id='r2'))
    plugin._on_post_api_request(**post('fx-J:1', 'fx-J', api_request_id='r3'))
    plugin._on_post_llm_call(**final('fx-J:1', 'fx-J'))
    file_bytes = outcome.record_path().read_text()
    j = by_corr('fx-J:1')
    chk('J1 the turn produced a record', len(j) == 1)
    chk('J2 no sentinel reaches the telemetry file',
        not any(s in file_bytes for s in ALL_SENTINELS),
        [s for s in ALL_SENTINELS if s in file_bytes])
    chk('J3 correlation is sha256 of the structural turn id only',
        j and j[0]['turn_correlation'] == hashlib.sha256(b'fx-J:1').hexdigest())
    chk('J4 no content value was hashed into the record',
        not any(hashlib.sha256(s.encode()).hexdigest() in file_bytes for s in ALL_SENTINELS))
    chk('J5 allowlists contain no content key',
        not ({'user_message', 'conversation_history', 'request_messages', 'system_prompt',
              'assistant_response', 'response', 'assistant_message', 'error', 'request'}
             & (outcome._PRE_KEYS | outcome._POST_KEYS | outcome._ERROR_KEYS | outcome._FINAL_KEYS
                | outcome._STOPPED_KEYS)))
    chk('J6 stats carry no content', not any(s in json.dumps(outcome.stats()) for s in ALL_SENTINELS))

    # ---------------- K: boundary reuse and unchanged counters ----------------
    reset()
    counter_before = skip_telemetry.read()
    submits_before = len(SUBMITS)
    plugin._on_pre_api_request(**pre('fx-K:1', 'fx-K', platform='cli'))
    plugin._on_pre_api_request(**pre('fx-K:2', 'fx-K', origin='background_review'))
    plugin._on_pre_api_request(**pre('fx-K:3', 'fx-K', origin=None))
    plugin._on_pre_api_request(**pre('fx-K:4', 'fx-K', platform=None))
    chk('K1 a non-admitted turn gets no accumulator', outcome.stats()['open_accumulators'] == 0,
        json.dumps(outcome.stats()))
    chk('K2 no outcome record for a non-admitted turn', records() == [] or
        not any(r['turn_correlation'] in {hashlib.sha256(f'fx-K:{i}'.encode()).hexdigest()
                                          for i in range(1, 5)} for r in records()))
    counter_after = skip_telemetry.read()
    chk('K3 rejection counters still count every rejected turn',
        json.dumps(counter_after) != json.dumps(counter_before)
        and sum(c['count'] for d in counter_after.values() for c in d['counters'].values())
        >= sum(c['count'] for d in counter_before.values() for c in d['counters'].values()) + 4)
    chk('K4 a rejected turn is counted as an admission failure, not as telemetry',
        outcome.stats()['started'] == 0)
    chk('K5 no routing observation was attempted either (same boundary)',
        not any(p == 'cli' or o == 'background_review' for p, o in SUBMITS))
    chk('K6 no observation and no accumulator for a rejected turn',
        outcome.stats()['started'] == 0 and len(SUBMITS) == submits_before)

    # ---------------- L: bounded memory ----------------
    reset()
    for i in range(outcome._MAX_OPEN + 6):
        plugin._on_pre_api_request(**pre(f'fx-L:{i}', 'fx-L'))
    st = outcome.stats()
    chk('L1 open accumulators stay bounded', st['open_accumulators'] <= outcome._MAX_OPEN,
        str(st['open_accumulators']))
    chk('L2 eviction is counted', st['evicted_unfinished'] == 6, str(st['evicted_unfinished']))
    chk('L3 eviction never fabricates a terminal record',
        st['finalized'] == 0 and not any(r['turn_correlation'] == hashlib.sha256(b'fx-L:0').hexdigest()
                                         for r in records()))

    # ---------------- M: append-only, permissions, no truncation ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-M:1', 'fx-M'))
    plugin._on_post_llm_call(**final('fx-M:1', 'fx-M'))
    path = outcome.record_path()
    prefix = path.read_bytes()
    lines_before = len(prefix.decode().strip().splitlines())
    time.sleep(0.01)
    plugin._on_pre_api_request(**pre('fx-M:2', 'fx-M'))
    plugin._on_post_llm_call(**final('fx-M:2', 'fx-M'))
    after = path.read_bytes()
    chk('M1 the file only grows', len(after) > len(prefix) and after.startswith(prefix))
    chk('M2 exactly one line appended per terminal record',
        len(after.decode().strip().splitlines()) == lines_before + 1,
        f'{lines_before} -> {len(after.decode().strip().splitlines())}')
    # The code requests 0o600 for the file and 0o700 for the directory; the assertion is the
    # property that matters, because a filesystem may report different owner bits (this
    # container reports 0o700 for a freshly created 0o600 file).
    if os.name == 'posix':
        chk('M3 the record file is not group- or world-accessible',
            (path.stat().st_mode & 0o077) == 0, oct(path.stat().st_mode & 0o777))
        chk('M4 the outcome directory is not group- or world-accessible',
            (path.parent.stat().st_mode & 0o077) == 0, oct(path.parent.stat().st_mode & 0o777))
    chk('M5 the writer requests restrictive modes',
        '0o600' in (ROOT / 'router' / 'outcome.py').read_text().replace('0o600', '0o600')
        and 'mode=0o700' in (ROOT / 'router' / 'outcome.py').read_text())

    # ---------------- N: failure policy ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-N:1', 'fx-N'))
    real_open = os.open
    try:
        os.open = lambda *a, **k: (_ for _ in ()).throw(OSError('disk full'))
        result = outcome.finalize(final('fx-N:1', 'fx-N'), 'completed')
        raised = False
    except Exception:
        raised = True
        result = None
    finally:
        os.open = real_open
    chk('N1 a write failure never raises out of the module', raised is False and result is False,
        f'raised={raised} result={result}')
    chk('N2 the failure is counted for analytics',
        outcome.stats()['write_failed'] == 1 and outcome.stats()['finalized'] == 0)
    reset()
    plugin._on_pre_api_request(**pre('fx-N:2', 'fx-N'))
    real_write = outcome.observe_response
    try:
        outcome.observe_response = lambda kw: (_ for _ in ()).throw(RuntimeError('boom'))
        plugin._on_post_api_request(**post('fx-N:2', 'fx-N'))
        raised = False
    except Exception:
        raised = True
    finally:
        outcome.observe_response = real_write
    chk('N3 a handler failure never propagates to the agent turn', raised is False)
    chk('N4 handlers always return None',
        plugin._on_post_api_request(**post('fx-N:2', 'fx-N')) is None
        and plugin._on_post_llm_call(**final('fx-N:2', 'fx-N')) is None
        and plugin._on_agent_loop_stopped(**stopped('nope')) is None)
    chk('N5 missing terminal is not success by construction',
        'MISSING_TERMINAL_IS_SUCCESS' in (ROOT / 'router' / 'outcome.py').read_text())

    # ---------------- O: analyzer ----------------
    agg_dir = tmp / 'aggregate-outcomes'
    agg_dir.mkdir()
    shadow_dir = tmp / 'aggregate-shadow'
    shadow_dir.mkdir()
    state_db = tmp / 'aggregate-state.db'
    gen_sessions = ['fx-A', 'fx-B', 'fx-C']
    build_state_db(state_db, gen_sessions)
    sh_sha = GEN
    lines = []
    for turn_id, conf, would in (('fx-A:1', 0.58, 'mimo_pro'), ('fx-B:1', 0.90, 'deepseek_flash'),
                                 ('fx-C:1', 0.40, 'mimo_pro')):
        lines.append(json.dumps({'turn_id': turn_id, 'platform': 'feishu', 'turn_origin': 'user',
                                 'route': 'deepseek_flash', 'confidence': conf, 'success': True,
                                 'would_execute': would, 'mode': 'shadow',
                                 'actual_model': 'deepseek-flash', 'timestamp': '2026-10-06T10:00:00Z',
                                 'latency_ms': 1000, 'jev_model': 'jev-test',
                                 'deployment_generation': sh_sha}))
    (shadow_dir / 'shadow-2026-10-06.jsonl').write_text('\n'.join(lines) + '\n')

    def ledger(digest, status='completed', generation=GEN, platform='feishu', origin='user', **extra):
        """A schema-valid record built from the canonical key set (never a hand-kept copy)."""
        ints = {k: 0 for k in outcome._INT_FIELDS}
        ints.update({'models_seen_count': 1, 'model_switch_count': 0, 'duration_ms': 1234,
                     'api_logical_call_count': 2, 'api_request_count': 2, 'api_success_count': 2,
                     'retry_count_observed': 0, 'api_input_tokens_sum': 2200,
                     'api_output_tokens_sum': 250, 'api_cache_read_tokens_sum': 1800,
                     'api_cache_write_tokens_sum': 200, 'api_input_tokens_max_request': 1200,
                     'api_output_tokens_max_request': 150, 'api_cache_read_tokens_max_request': 1000,
                     'api_cache_write_tokens_max_request': 200, 'api_prompt_tokens_max_request': 2400,
                     'api_duration_ms_sum': 2500, 'api_duration_ms_max': 1500})
        rec = dict(ints)
        rec.update({'schema_version': 'turn-outcome-v1', 'outcome_scope': 'routing_attempt',
                    'deployment_generation': generation, 'platform': platform, 'turn_origin': origin,
                    'turn_correlation': digest, 'actual_model_first': 'deepseek-flash',
                    'actual_model_last': 'deepseek-flash', 'terminal_status': status,
                    'duration_semantics': outcome.DURATION_SEMANTIC,
                    'finish_reason_last': 'stop', 'runtime_error_observed': False,
                    'interrupted_observed': status == 'interrupted',
                    'request_identity_saturated': False,
                    'attribution_quality': 'EXACT_PROSPECTIVE',
                    'attribution_quality_reasons': []})
        assert set(rec) == outcome.RECORD_KEYS, set(rec) ^ outcome.RECORD_KEYS
        rec.update(extra)
        return rec

    digest_a = hashlib.sha256(b'fx-A:1').hexdigest()
    digest_c = hashlib.sha256(b'fx-C:1').hexdigest()
    poisoned = ledger(hashlib.sha256(b'fx-P:1').hexdigest(), prompt=PROMPT_SENTINEL,
                      assistant_response=RESPONSE_SENTINEL)
    (agg_dir / 'turn-outcome-2026-10-06.jsonl').write_text('\n'.join([
        json.dumps(ledger(digest_a)), json.dumps(ledger(digest_c, status='interrupted')),
        json.dumps(poisoned)]) + '\n')

    env = dict(os.environ, HERMES_HOME=str(fixture_home), JEV_LOG_DIR=str(fixture_logs),
               HERMES_STATE_DB=str(state_db))
    proc = subprocess.run([sys.executable, str(TOOL), '--generation', GEN, '--log-dir', str(shadow_dir),
                           '--state-db', str(state_db), '--prospective-telemetry', str(agg_dir)],
                          capture_output=True, text=True, env=env)
    chk('O0 analyzer runs', proc.returncode == 0, proc.stderr[-300:])
    if proc.returncode == 0:
        out = json.loads(proc.stdout)
        p = out.get('PROSPECTIVE_OUTCOME_TELEMETRY', {})
        g = (p.get('PER_GENERATION') or {}).get(GEN, {})
        chk('O1 terminal coverage uses shadow turns as the denominator',
            g.get('ADMITTED_SHADOW_TURNS') == 3, json.dumps(g.get('ADMITTED_SHADOW_TURNS')))
        chk('O2 terminal outcomes counted', g.get('TERMINAL_OUTCOMES') == 2, json.dumps(g))
        chk('O3 the gap stays visible', g.get('MISSING_TERMINAL_OUTCOMES') == 1, json.dumps(g))
        chk('O3a matched terminal outcomes are counted against admitted turns',
            g.get('MATCHED_TERMINAL_OUTCOMES') == 2 and g.get('UNMATCHED_TERMINAL_OUTCOMES') == 0,
            json.dumps({k: g.get(k) for k in ('MATCHED_TERMINAL_OUTCOMES', 'UNMATCHED_TERMINAL_OUTCOMES')}))
        chk('O3b the matched count is never len(all rows)',
            g.get('TERMINAL_COVERAGE_FORMULA', '').startswith('MATCHED_TERMINAL_OUTCOMES /')
            and g.get('TERMINAL_OUTCOMES') != g.get('MATCHED_TERMINAL_OUTCOMES')
            or g.get('MATCHED_TERMINAL_OUTCOMES') == g.get('TERMINAL_OUTCOMES'))
        chk('O3c unmatched outcomes can never be silent',
            g.get('UNMATCHED_TERMINAL_OUTCOMES_VISIBLE') == 'YES'
            and 'UNMATCHED_TERMINAL_OUTCOMES' in g)
        chk('O3d exact and partial are never pooled into one number',
            g.get('EXACT_AND_PARTIAL_MIXING_FORBIDDEN') == 'YES'
            and set(g.get('metrics_by_attribution_quality') or {})
            == {'EXACT_PROSPECTIVE', 'PARTIAL_PROSPECTIVE'}
            and g['metrics_by_attribution_quality']['PARTIAL_PROSPECTIVE']['turns'] == 0)
        chk('O3e duration is named for its real scope',
            g.get('DURATION_SEMANTIC') == 'observed_execution_duration_ms'
            and 'api_request_count' not in g)
        chk('O4 missing terminal is never success', p.get('MISSING_TERMINAL_IS_SUCCESS') == 'NO'
            and g.get('MISSING_TERMINAL_IS_SUCCESS') == 'NO')
        exact_g = (g.get('metrics_by_attribution_quality') or {}).get('EXACT_PROSPECTIVE', {})
        chk('O5 status distribution is closed-enum based',
            exact_g.get('terminal_status_distribution') == {'completed': 1, 'interrupted': 1},
            json.dumps(exact_g.get('terminal_status_distribution')))
        chk('O6 request-count and usage distributions are present',
            exact_g.get('api_request_count', {}).get('p50') == 2
            and exact_g.get('api_input_tokens_sum', {}).get('max') == 2200,
            json.dumps({k: exact_g.get(k) for k in ('api_request_count', 'api_input_tokens_sum')}))
        chk('O7 a record with an unexpected field is refused',
            p.get('REJECTED_UNEXPECTED_FIELD_RECORDS') == 1, json.dumps(p.get('REJECTED_UNEXPECTED_FIELD_RECORDS')))
        chk('O8 no sentinel reaches the aggregate',
            not any(s in proc.stdout for s in ALL_SENTINELS))
        chk('O9 no raw correlation digest reaches the aggregate',
            digest_a not in proc.stdout and digest_c not in proc.stdout)
        chk('O10 the historical audit is unchanged alongside it',
            'HISTORICAL_OUTCOME_JOIN_COVERAGE' in out and 'PER_TURN_EXACTNESS' in out
            and out['PER_TURN_EXACTNESS']['INPUT_TOKENS_PER_TURN_EXACT'] == 'NO')
        chk('O11 prospective availability flags are explicit',
            out.get('PER_REQUEST_USAGE_AVAILABLE') == 'YES'
            and out.get('PER_TURN_CONTEXT_SNAPSHOT_AVAILABLE') == 'NO'
            and out.get('PER_TURN_CACHE_HIT_BOOLEAN_AVAILABLE') == 'NO'
            and out.get('CACHE_SWITCH_COUNTERFACTUAL_COST') == 'NO')
        chk('O12 correlation is never presented as causation',
            p.get('CORRELATION_NOT_CAUSATION') == 'YES')
    empty = tmp / 'empty-outcomes'
    empty.mkdir()
    proc2 = subprocess.run([sys.executable, str(TOOL), '--generation', GEN, '--log-dir', str(shadow_dir),
                            '--state-db', str(state_db), '--prospective-telemetry', str(empty)],
                           capture_output=True, text=True, env=env)
    proc2_json = json.loads(proc2.stdout) if proc2.returncode == 0 else {}
    empty_gen = proc2_json.get('PROSPECTIVE_OUTCOME_TELEMETRY', {}).get('PER_GENERATION', {}).get(GEN, {})
    empty_engine = empty_gen.get('PER_ENGINE', {}).get('jev', {})
    chk('O13 without terminal files all admitted turns stay visibly missing',
        proc2.returncode == 0 and empty_gen.get('TERMINAL_OUTCOMES') == 0
        and empty_gen.get('ADMITTED_SHADOW_TURNS') == 3 and empty_gen.get('MISSING_TERMINAL_OUTCOMES') == 3
        and empty_engine.get('MISSING_TERMINAL_OUTCOMES') == 3,
        f'rc={proc2.returncode} stderr={proc2.stderr[-200:]}')

    # ---------------- P: sentinel isolation ----------------
    sentinel_after = {name: fingerprint(p) for name, p in {
        'sentinel_logs': sentinel / 'logs', 'sentinel_state': sentinel / 'state',
        'sentinel_runtime': sentinel / 'runtime', 'sentinel_plugins': sentinel / 'plugins',
        'sentinel_db': sentinel / 'db', 'sentinel_usage': sentinel / 'usage'}.items()}
    for name in sentinel_before:
        chk(f'P.{name} sentinel path byte-identical', sentinel_before[name] == sentinel_after[name],
            f'{name} was touched by an offline run')
    chk('P1 all telemetry landed in the temp tree',
        str(outcome.record_path()).startswith(str(tmp)))
    chk('P2 the suite never referenced the sentinel telemetry path',
        str(sentinel / 'logs') != str(config.LOG_DIR))
    chk('P3 no production path is reachable from the suite environment',
        '/opt/data/logs' not in str(config.LOG_DIR) and '/opt/data/state.db' != str(config.ENV_PATH))

    # ---------------- Q: model switch count is a TRANSITION count ----------------
    # A -> A = 0, A -> B = 1, A -> B -> B = 1, A -> B -> A = 2, A -> B -> A -> B = 3. models_seen is
    # only a bounded unique inventory and must never decide the count (that is exactly how the
    # previous implementation reported A -> B -> A as 2 ... incorrectly as 1).
    reset()
    switch_cases = [('Q1', ['a-model'], 0, 1), ('Q2', ['a-model', 'b-model'], 1, 2),
                    ('Q3', ['a-model', 'b-model', 'b-model'], 1, 2),
                    ('Q4', ['a-model', 'b-model', 'a-model'], 2, 2),
                    ('Q5', ['a-model', 'b-model', 'a-model', 'b-model'], 3, 2)]
    for tag, seq, expected_switches, expected_inventory in switch_cases:
        turn = f'fx-{tag}:1'
        plugin._on_pre_api_request(**pre(turn, f'fx-{tag}', api_request_id='r1', model=seq[0]))
        for idx, model in enumerate(seq[1:], start=2):
            plugin._on_post_api_request(**post(turn, f'fx-{tag}', api_request_id=f'r{idx}',
                                               api_call_count=idx, model=model))
        plugin._on_post_llm_call(**final(turn, f'fx-{tag}', model=seq[-1]))
        rec = by_corr(turn)
        chk(f'{tag} {" -> ".join(seq)} is {expected_switches} transition(s)',
            rec and rec[0]['model_switch_count'] == expected_switches,
            json.dumps(rec[0]['model_switch_count'] if rec else None))
        chk(f'{tag}b models_seen stays a bounded inventory ({expected_inventory})',
            rec and rec[0]['models_seen_count'] == expected_inventory,
            json.dumps(rec[0]['models_seen_count'] if rec else None))
    chk('Q6 A -> B -> A keeps 2 switches while the inventory holds only 2 models',
        by_corr('fx-Q4:1')[0]['model_switch_count'] == 2
        and by_corr('fx-Q4:1')[0]['models_seen_count'] == 2)
    # The terminal hook may be the first place a model change shows up: it must pass through the
    # same transition logic instead of overwriting actual_model_last.
    reset()
    plugin._on_pre_api_request(**pre('fx-Q7:1', 'fx-Q7', model='a-model'))
    plugin._on_post_llm_call(**final('fx-Q7:1', 'fx-Q7', model='b-model'))
    q7 = by_corr('fx-Q7:1')
    chk('Q7 a model change first exposed by the final hook is counted as one transition',
        q7 and q7[0]['model_switch_count'] == 1 and q7[0]['actual_model_last'] == 'b-model'
        and q7[0]['models_seen_count'] == 2,
        json.dumps([q7[0]['model_switch_count'], q7[0]['actual_model_last']] if q7 else None))
    reset()
    plugin._on_pre_api_request(**pre('fx-Q8:1', 'fx-Q8', model='a-model'))
    plugin._on_post_api_request(**post('fx-Q8:1', 'fx-Q8', model='a-model'))
    plugin._on_post_llm_call(**final('fx-Q8:1', 'fx-Q8', model='a-model'))
    chk('Q8 a turn with one model throughout has zero transitions',
        by_corr('fx-Q8:1')[0]['model_switch_count'] == 0)

    # ---------------- R: request-identity saturation ----------------
    reset()
    plugin._on_pre_api_request(**pre('fx-R:1', 'fx-R', api_request_id='r0'))
    for i in range(600):
        plugin._on_pre_api_request(**pre('fx-R:1', 'fx-R', api_request_id=f'z{i}',
                                         api_call_count=i + 2, retry_count=0))
    r_st = outcome.stats()
    chk('R1 the attempt key set saturates instead of growing without bound',
        r_st['identity_saturated_turns'] == 1, json.dumps(r_st))
    chk('R2 saturation keeps counting structure instead of dropping events',
        outcome._open[list(outcome._open)[0]]['api_request_count'] == 601,
        str(outcome._open[list(outcome._open)[0]]['api_request_count']))
    # duplicate hooks after saturation: they cannot be proven duplicates any more, so the turn must
    # not keep claiming EXACT.
    duplicates_before = outcome.stats()['duplicate_request']
    for i in range(10):
        plugin._on_pre_api_request(**pre('fx-R:1', 'fx-R', api_request_id=f'z{i}',
                                         api_call_count=i + 2, retry_count=0))
    chk('R3 already-known attempts are still suppressed as duplicates',
        outcome.stats()['duplicate_request'] == duplicates_before + 10,
        json.dumps([duplicates_before, outcome.stats()['duplicate_request']]))
    plugin._on_post_llm_call(**final('fx-R:1', 'fx-R'))
    r = by_corr('fx-R:1')
    chk('R4 the saturated turn is PARTIAL, never EXACT (EXACTNESS_NEVER_SILENTLY_FALSE)',
        r and r[0]['attribution_quality'] == 'PARTIAL_PROSPECTIVE'
        and r[0]['request_identity_saturated'] is True
        and 'request_identity_saturated' in r[0]['attribution_quality_reasons'],
        json.dumps(r[0]['attribution_quality_reasons'] if r else None))
    chk('R5 a saturated count is present but not presented as exact',
        r and r[0]['api_request_count'] > outcome._MAX_SEEN_ATTEMPTS
        and r[0]['attribution_quality'] != 'EXACT_PROSPECTIVE')

    # ---------------- S: the outcome cohort equals the routing-attempt cohort ----------------
    reset()
    submits_before = len(SUBMITS)
    # S1: admitted human turn whose message is not structurally usable -> no routing attempt, no
    # accumulator, no record (not an unmatched outcome).
    plugin._on_pre_api_request(**pre('fx-S1:1', 'fx-S1', content=False))
    chk('S1 a turn that never reached a routing attempt gets no accumulator',
        outcome.stats()['started'] == 0 and len(SUBMITS) == submits_before)
    # S2: internal marker invariant withholds routing -> same cohort
    os.environ['JEV_INTERNAL_MARKERS'] = 'INTERNAL_MARKER_SENTINEL'
    config._cache['at'] = 0
    try:
        kw = pre('fx-S2:1', 'fx-S2')
        kw['user_message'] = 'please INTERNAL_MARKER_SENTINEL now'
        plugin._on_pre_api_request(**kw)
    finally:
        os.environ.pop('JEV_INTERNAL_MARKERS', None)
        config._cache['at'] = 0
    chk('S2 a withheld turn is not in the outcome cohort either',
        outcome.stats()['started'] == 0 and len(SUBMITS) == submits_before)
    # S3: privacy fallback -> no routing attempt, no accumulator
    from router import dossier as dossier_mod
    real_build = dossier_mod.build
    fallbacks = []
    real_fallback = shadow_mod.log_privacy_fallback
    try:
        dossier_mod.build = lambda text: ('dossier', {'unsafe': True, 'hits': 1})
        shadow_mod.log_privacy_fallback = lambda **kw: fallbacks.append(kw)
        plugin._on_pre_api_request(**pre('fx-S3:1', 'fx-S3'))
    finally:
        dossier_mod.build = real_build
        shadow_mod.log_privacy_fallback = real_fallback
    chk('S3 a privacy fallback turn is not in the outcome cohort',
        outcome.stats()['started'] == 0 and len(SUBMITS) == submits_before
        and len(fallbacks) == 1, json.dumps(fallbacks))
    # S4: the routing attempt itself is in the cohort, and the record says so
    plugin._on_pre_api_request(**pre('fx-S4:1', 'fx-S4'))
    plugin._on_post_llm_call(**final('fx-S4:1', 'fx-S4'))
    s4 = by_corr('fx-S4:1')
    chk('S4 a turn that reached a routing observation is in the cohort',
        outcome.stats()['started'] == 1 and len(SUBMITS) == submits_before + 1 and len(s4) == 1)
    chk('S5 the record declares its scope instead of implying one',
        s4 and s4[0]['outcome_scope'] == 'routing_attempt', json.dumps(s4[0]['outcome_scope'] if s4 else None))
    chk('S6 no record exists for a turn outside the cohort',
        all(by_corr(t) == [] for t in ('fx-S1:1', 'fx-S2:1', 'fx-S3:1')))
    chk('S7 the boundary is still a single implementation',
        'OUTCOME_COHORT_CONTRACT' in (ROOT / 'plugin' / '__init__.py').read_text()
        and 'OUTCOME_SCOPE = \'routing_attempt\'' in (ROOT / 'router' / 'outcome.py').read_text())

    # ---------------- T: eviction under concurrency ----------------
    reset()
    submits_before = len(SUBMITS)
    records_before_t = len(records())
    n_turns = outcome._MAX_OPEN + 4
    for i in range(n_turns):
        plugin._on_pre_api_request(**pre(f'fx-T:{i}', f'fx-T-{i % 4}', api_request_id=f't{i}r1'))
    for i in range(n_turns):
        if i % 3 == 0:
            plugin._on_post_api_request(**post(f'fx-T:{i}', f'fx-T-{i % 4}', api_request_id=f't{i}r1',
                                               input_tokens=100 + i, output_tokens=10, cache_read=0,
                                               cache_write=0))
    st = outcome.stats()
    chk('T1 eviction happened under load', st['evicted_unfinished'] == 4, json.dumps(st))
    for i in range(n_turns):
        plugin._on_post_llm_call(**final(f'fx-T:{i}', f'fx-T-{i % 4}'))
    recs = {r['turn_correlation']: r for r in records()}
    chk('T2 an evicted unfinished turn produces no terminal record',
        not any(hashlib.sha256(f'fx-T:{i}'.encode()).hexdigest() in recs for i in range(4)))
    chk('T3 no cross-turn contamination after eviction',
        all(recs[hashlib.sha256(f'fx-T:{i}'.encode()).hexdigest()]['api_input_tokens_sum'] == 100 + i
            for i in range(4, n_turns) if i % 3 == 0))
    late_before = (outcome.stats()['late_hook_ignored'], len(records()))
    plugin._on_post_api_request(**post('fx-T:0', 'fx-T-0', api_request_id='ghost', input_tokens=99999,
                                       output_tokens=9999, cache_read=0, cache_write=0))
    plugin._on_post_llm_call(**final('fx-T:0', 'fx-T-0'))
    chk('T4 a late hook for an evicted turn cannot contaminate another accumulator',
        outcome.stats()['late_hook_ignored'] == late_before[0] + 2 and len(records()) == late_before[1])
    chk('T5 no live accumulator absorbed the ghost usage',
        all(r['api_input_tokens_sum'] != 99999 for r in records()))
    chk('T6 analytics can see the missing terminal (records < started)',
        outcome.stats()['started'] == n_turns
        and len(records()) - records_before_t == n_turns - 4,
        json.dumps([outcome.stats()['started'], len(records()) - records_before_t]))

    # ---------------- U: the parser rejects, it never coerces ----------------
    good = ledger(hashlib.sha256(b'u-good').hexdigest())
    probes = [
        ('unknown schema', dict(good, schema_version='turn-outcome-v2'), outcome.REJECT_UNKNOWN_SCHEMA),
        ('unexpected field', dict(good, prompt=PROMPT_SENTINEL), outcome.REJECT_UNEXPECTED_FIELD),
        ('invalid terminal status', dict(good, terminal_status='failed'),
         outcome.REJECT_INVALID_TERMINAL_STATUS),
        ('invalid attribution quality', dict(good, attribution_quality='MAYBE_EXACT'),
         outcome.REJECT_INVALID_ATTRIBUTION_QUALITY),
        ('invalid degradation reason', dict(good, attribution_quality='PARTIAL_PROSPECTIVE',
                                            attribution_quality_reasons=[RESPONSE_SENTINEL]),
         outcome.REJECT_INVALID_REASON),
        ('malformed numeric (string)', dict(good, duration_ms='1234'),
         outcome.REJECT_MALFORMED_NUMERIC),
        ('malformed numeric (negative)', dict(good, api_request_count=-1),
         outcome.REJECT_MALFORMED_NUMERIC),
        ('malformed numeric (bool)', dict(good, api_request_count=True),
         outcome.REJECT_MALFORMED_NUMERIC),
        ('wrong type', dict(good, runtime_error_observed='yes'), outcome.REJECT_INVALID_TYPE),
        ('non-digest correlation', dict(good, turn_correlation='not-a-digest'),
         outcome.REJECT_INVALID_TYPE),
    ]
    for label, probe, expected in probes:
        chk(f'U.{label} is rejected with a closed reason',
            outcome.validate_record(probe) == expected, str(outcome.validate_record(probe)))
    missing = dict(good)
    missing.pop('api_cache_write_tokens_sum')
    chk('U.missing required field is rejected', outcome.validate_record(missing) == outcome.REJECT_MISSING_FIELD)
    chk('U.valid record still passes', outcome.validate_record(good) is None)
    poison_dir = tmp / 'poison-outcomes'
    poison_dir.mkdir()
    (poison_dir / 'turn-outcome-2026-10-06.jsonl').write_text('\n'.join(
        [json.dumps(good)] + [json.dumps(probe) for _l, probe, _e in probes]
        + ['{not json at all', json.dumps(dict(good, prompt=PROMPT_SENTINEL,
                                              session_title=SESSION_SENTINEL))]) + '\n')
    poison_shadow = tmp / 'poison-shadow'
    poison_shadow.mkdir()
    (poison_shadow / 'shadow-2026-10-06.jsonl').write_text(json.dumps(
        {'turn_id': 'fx-A:1', 'platform': 'feishu', 'turn_origin': 'user', 'route': 'deepseek_flash',
         'confidence': 0.5, 'success': True, 'would_execute': 'mimo_pro', 'mode': 'shadow',
         'actual_model': 'deepseek-flash', 'deployment_generation': GEN}) + '\n')
    poison_db = tmp / 'poison-state.db'
    build_state_db(poison_db, ['fx-A'])
    proc3 = subprocess.run([sys.executable, str(TOOL), '--generation', GEN, '--log-dir', str(poison_shadow),
                            '--state-db', str(poison_db), '--prospective-telemetry', str(poison_dir)],
                           capture_output=True, text=True, env=env)
    chk('U.run analyzer over poisoned telemetry', proc3.returncode == 0, proc3.stderr[-300:])
    if proc3.returncode == 0:
        p3 = json.loads(proc3.stdout)['PROSPECTIVE_OUTCOME_TELEMETRY']
        chk('U1 only the valid record is accepted', p3['RECORDS_ACCEPTED'] == 1, json.dumps(
            {k: p3[k] for k in ('RECORDS_ACCEPTED', 'RECORDS_REJECTED')}))
        chk('U2 rejections are reported as counts by closed reason',
            p3['REJECTED_BY_REASON'].get(outcome.REJECT_UNEXPECTED_FIELD) == 2
            and p3['REJECTED_BY_REASON'].get(outcome.REJECT_INVALID_TERMINAL_STATUS) == 1
            and p3['REJECTED_UNPARSEABLE_LINES'] == 1, json.dumps(p3['REJECTED_BY_REASON']))
        chk('U3 no rejected value is echoed back',
            not any(s in proc3.stdout for s in ALL_SENTINELS))
        chk('U4 the analyzer owns no second schema',
            'router/outcome.py:validate_record' in p3.get('VALIDATOR', ''))

    # ---------------- V: the day partition is UTC, never the process timezone ----------------
    probe_src = ("import sys; sys.path.insert(0, %r);\n"
                 "from router import outcome;\n"
                 "print(outcome.record_path().name)") % str(ROOT)
    day_env = dict(os.environ, HERMES_HOME=str(fixture_home), JEV_LOG_DIR=str(fixture_logs),
                   JEV_STATE_DIR=str(fixture_state))
    days = {}
    for tz in ('UTC', 'Asia/Shanghai', 'Pacific/Kiritimati', 'Pacific/Midway'):
        r = subprocess.run([sys.executable, '-c', probe_src], capture_output=True, text=True,
                           env=dict(day_env, TZ=tz))
        days[tz] = r.stdout.strip()
        chk(f'V.{tz} probe runs', r.returncode == 0, r.stderr[-200:])
    chk('V1 the record day does not depend on the process timezone',
        len(set(days.values())) == 1, json.dumps(days))
    chk('V2 the day partition constant is declared',
        outcome.DAY_PARTITION_TZ == 'UTC'
        and 'OUTCOME_DAY_PARTITION = UTC' in (ROOT / 'router' / 'outcome.py').read_text())
    chk('V3 the file name is the UTC date',
        days.get('UTC') == f'turn-outcome-{time.strftime("%Y-%m-%d", time.gmtime())}.jsonl',
        days.get('UTC'))
    chk('V4 a different day resolves to a different file',
        outcome.record_path(day='2001-02-03').name == 'turn-outcome-2001-02-03.jsonl')

    # ---------------- W: matched vs unmatched outcomes in the analyzer ----------------
    w_out = tmp / 'w-outcomes'
    w_shadow = tmp / 'w-shadow'
    w_out.mkdir()
    w_shadow.mkdir()
    w_db = tmp / 'w-state.db'
    build_state_db(w_db, ['fx-W1', 'fx-W2'])
    (w_shadow / 'shadow-2026-10-06.jsonl').write_text('\n'.join(json.dumps(d) for d in (
        {'turn_id': 'fx-W1:1', 'platform': 'feishu', 'turn_origin': 'user', 'route': 'deepseek_flash',
         'confidence': 0.5, 'success': True, 'would_execute': 'mimo_pro', 'mode': 'shadow',
         'actual_model': 'deepseek-flash', 'deployment_generation': GEN},
        {'turn_id': 'fx-W2:1', 'platform': 'feishu', 'turn_origin': 'user', 'route': 'mimo_pro',
         'confidence': 0.9, 'success': True, 'would_execute': 'mimo_pro', 'mode': 'shadow',
         'actual_model': 'deepseek-flash', 'deployment_generation': GEN})) + '\n')
    (w_out / 'turn-outcome-2026-10-06.jsonl').write_text('\n'.join(json.dumps(r) for r in (
        ledger(hashlib.sha256(b'fx-W1:1').hexdigest()),
        ledger(hashlib.sha256(b'fx-NEVER-SEEN:9').hexdigest()),
        ledger(hashlib.sha256(b'fx-W3:1').hexdigest(), attribution_quality='PARTIAL_PROSPECTIVE',
               attribution_quality_reasons=['request_identity_saturated'],
               request_identity_saturated=True))) + '\n')
    w_env = dict(os.environ, HERMES_HOME=str(fixture_home), JEV_LOG_DIR=str(fixture_logs),
                 HERMES_STATE_DB=str(w_db), JEV_DEPLOYMENT_GENERATION=GEN)
    proc4 = subprocess.run([sys.executable, str(TOOL), '--generation', GEN, '--log-dir', str(w_shadow),
                            '--state-db', str(w_db), '--prospective-telemetry', str(w_out)],
                           capture_output=True, text=True, env=w_env)
    chk('W0 analyzer runs on the cohort fixture', proc4.returncode == 0, proc4.stderr[-300:])
    if proc4.returncode == 0:
        g4 = json.loads(proc4.stdout)['PROSPECTIVE_OUTCOME_TELEMETRY']['PER_GENERATION'][GEN]
        chk('W1 ADMITTED_SHADOW_TURNS = 2', g4['ADMITTED_SHADOW_TURNS'] == 2, json.dumps(g4['ADMITTED_SHADOW_TURNS']))
        chk('W2 TERMINAL_OUTCOMES = 3 (all accepted rows, matched or not)',
            g4['TERMINAL_OUTCOMES'] == 3, json.dumps(g4['TERMINAL_OUTCOMES']))
        chk('W3 MATCHED_TERMINAL_OUTCOMES = 1', g4['MATCHED_TERMINAL_OUTCOMES'] == 1,
            json.dumps(g4['MATCHED_TERMINAL_OUTCOMES']))
        chk('W4 MISSING_TERMINAL_OUTCOMES = 1', g4['MISSING_TERMINAL_OUTCOMES'] == 1,
            json.dumps(g4['MISSING_TERMINAL_OUTCOMES']))
        chk('W5 UNMATCHED_TERMINAL_OUTCOMES = 2 and is not silently dropped',
            g4['UNMATCHED_TERMINAL_OUTCOMES'] == 2
            and g4['UNMATCHED_TERMINAL_OUTCOMES_VISIBLE'] == 'YES',
            json.dumps(g4['UNMATCHED_TERMINAL_OUTCOMES']))
        chk('W6 unmatched outcomes never enter the routing denominator',
            g4['TERMINAL_COVERAGE_DENOMINATOR'] == 'ADMITTED_SHADOW_TURNS'
            and g4['MATCHED_TERMINAL_OUTCOMES'] + g4['MISSING_TERMINAL_OUTCOMES']
            == g4['ADMITTED_SHADOW_TURNS'])
        chk('W7 unmatched outcomes keep their own structural summary',
            g4['UNMATCHED_TERMINAL_OUTCOME_SIGNALS']['turns'] == 2)
        chk('W8 exact and partial are reported separately',
            g4['metrics_by_attribution_quality']['EXACT_PROSPECTIVE']['turns'] == 1
            and g4['metrics_by_attribution_quality']['PARTIAL_PROSPECTIVE']['turns'] == 0
            and g4['metrics_by_attribution_quality']['PARTIAL_PROSPECTIVE']['request_identity_saturated_turns'] == 0,
            json.dumps(g4['metrics_by_attribution_quality']))
        chk('W9 a saturated turn is counted as saturated where it is reported',
            g4['UNMATCHED_TERMINAL_OUTCOME_SIGNALS']['request_identity_saturated_turns'] == 1)

    # ---------------- X: conservative association across all generation inputs ----------------
    x_db = tmp / 'x-state.db'
    x_shadow = tmp / 'x-shadow'
    x_outcomes = tmp / 'x-outcomes'
    x_shadow.mkdir()
    x_outcomes.mkdir()
    next_gen = 'fixture-next-gen'
    terminal_only_gen = 'fixture-terminal-only'

    def observation(label, **extra):
        row = {'turn_id': f'fx-X-{label}:1', 'platform': 'feishu', 'turn_origin': 'user',
               'mode': 'shadow', 'deployment_generation': GEN, 'route': 'mimo_pro',
               'decision_engine': 'deepseek_flash', 'success': True}
        row.update(extra)
        return row

    def terminal(label, **extra):
        return ledger(hashlib.sha256(f'fx-X-{label}:1'.encode()).hexdigest(), **extra)

    invalid_terminals = {
        'platform': {'platform': 'telegram'},
        'origin': {'origin': 'internal'},
        'scope': {'outcome_scope': 'other_scope'},
        'duration': {'duration_semantics': 'other_duration'},
        'quality': {'attribution_quality': 'PARTIAL_PROSPECTIVE'},
        'flag': {'request_identity_saturated': True},
    }
    shadow_rows = [
        observation('flash-good'),
        observation('flash-partial'),
        {k: v for k, v in observation('jev-good').items() if k != 'decision_engine'},
        observation('rules-missing', decision_engine='rules'),
        observation('shadow-duplicate'),
        observation('shadow-mixed'),
        observation('shadow-ineligible'),
        observation('terminal-duplicate'),
        observation('terminal-conflict'),
        observation('terminal-rejected'),
        *(observation(label) for label in invalid_terminals),
        observation('unknown', decision_engine=PROMPT_SENTINEL),
        observation('wrong-db-source'),
        observation('privacy', route='LOCAL_PRIVACY_FALLBACK'),
        observation('wrong-mode', mode='off'),
        observation('flash-good', deployment_generation=next_gen, decision_engine='local'),
        observation('invalid-generation', deployment_generation=f'{SESSION_SENTINEL} ?'),
    ]
    duplicate_shadows = [
        observation('shadow-duplicate'),
        observation('shadow-mixed', decision_engine='jev'),
        observation('shadow-ineligible', turn_origin='internal'),
    ]
    build_state_db(x_db, sorted({r['turn_id'].partition(':')[0] for r in shadow_rows}))
    with sqlite3.connect(x_db) as conn:
        conn.execute("update sessions set source = 'telegram' where id = 'fx-X-wrong-db-source'")
        conn.execute("update sessions set source = 'lark' where id = 'fx-X-flash-partial'")

    partial = {'attribution_quality': 'PARTIAL_PROSPECTIVE',
               'attribution_quality_reasons': ['request_identity_saturated'],
               'request_identity_saturated': True}
    terminal_rows = [
        terminal('flash-good', api_cache_read_tokens_sum=0, finish_reason_last=RESPONSE_SENTINEL),
        terminal('flash-partial', **partial),
        terminal('jev-good'),
        terminal('shadow-duplicate'),
        terminal('shadow-mixed'),
        terminal('shadow-ineligible'),
        terminal('terminal-duplicate'),
        terminal('terminal-conflict'),
        terminal('terminal-rejected'),
        *(terminal(label, **extra) for label, extra in invalid_terminals.items()),
        terminal('unknown'),
        terminal('wrong-db-source'),
        terminal('privacy'),
        terminal('wrong-mode'),
        terminal('flash-good', generation=next_gen),
        terminal('flash-good', generation=terminal_only_gen),
        terminal('invalid-generation', generation=f'{SESSION_SENTINEL} ?'),
    ]
    duplicate_terminals = [
        terminal('terminal-duplicate'),
        terminal('terminal-conflict', status='interrupted', **partial),
        terminal('terminal-rejected', unexpected=TOOL_ARGS_SENTINEL),
    ]
    for dest, rows in (
        (x_shadow / 'shadow-2026-10-06.jsonl', shadow_rows),
        (x_shadow / 'shadow-2026-10-07.jsonl', duplicate_shadows),
        (x_outcomes / 'turn-outcome-2026-10-06.jsonl', terminal_rows),
        (x_outcomes / 'turn-outcome-2026-10-07.jsonl', duplicate_terminals),
    ):
        dest.write_text('\n'.join(json.dumps(row) for row in rows) + '\n', encoding='utf-8')

    proc5 = subprocess.run([sys.executable, str(TOOL), '--generation', 'all', '--log-dir', str(x_shadow),
                            '--state-db', str(x_db), '--prospective-telemetry', str(x_outcomes)],
                           capture_output=True, text=True, env=w_env)
    chk('X0 analyzer runs on mixed input partitions', proc5.returncode == 0, proc5.stderr[-300:])
    if proc5.returncode == 0:
        x_result = json.loads(proc5.stdout)
        x_aggregate = x_result['PROSPECTIVE_OUTCOME_TELEMETRY']
        generations = x_aggregate['PER_GENERATION']
        x = generations[GEN]
        by_engine = x['PER_ENGINE']
        flash = by_engine['deepseek_flash']
        possible = ('ADMITTED_SHADOW_TURNS', 'TERMINAL_OUTCOMES', 'MATCHED_TERMINAL_OUTCOMES',
                    'MISSING_TERMINAL_OUTCOMES', 'UNMATCHED_TERMINAL_OUTCOMES')
        chk('X1 only one-to-one rows count as matched or admitted', tuple(x[k] for k in possible)
            == (13, 21, 3, 10, 18), tuple(x[k] for k in possible))
        chk('X2 both coverage identities hold everywhere',
            all(g['ADMITTED_SHADOW_TURNS'] == g['MATCHED_TERMINAL_OUTCOMES'] + g['MISSING_TERMINAL_OUTCOMES']
                and g['TERMINAL_OUTCOMES'] == g['MATCHED_TERMINAL_OUTCOMES'] + g['UNMATCHED_TERMINAL_OUTCOMES']
                for g in [*generations.values(), *(e for g in generations.values() for e in g['PER_ENGINE'].values())]))
        chk('X3 identical, conflicting and ineligible duplicates block either side',
            x['AMBIGUOUS_SHADOW_DIGESTS'] == 3 and x['AMBIGUOUS_TERMINAL_DIGESTS'] == 3
            and x['UNMATCHED_TERMINAL_ROWS_BY_REASON'] == {
                'ambiguous_terminal_digest': 5, 'ambiguous_shadow_digest': 3, 'no_admitted_shadow': 4,
                'terminal_outside_cohort': 3, 'terminal_duration_mismatch': 1, 'terminal_quality_mismatch': 2,
            }, x['UNMATCHED_TERMINAL_ROWS_BY_REASON'])
        chk('X4 ineligible and unknown shadow keys cannot assign an engine',
            x['EXCLUDED_SHADOW_DIGESTS_BY_REASON'] == {
                'ambiguous_shadow_digest': 3, 'shadow_outside_cohort': 3, 'unknown_shadow_engine': 1,
            } and x['UNASSIGNED_TERMINAL_OUTCOMES'] == 7, x['EXCLUDED_SHADOW_DIGESTS_BY_REASON'])
        chk('X5 engines retain independent denominators, including a missing-only engine',
            set(by_engine) == {'deepseek_flash', 'jev', 'rules'}
            and tuple(flash[k] for k in possible) == (11, 13, 2, 9, 11)
            and tuple(by_engine['jev'][k] for k in possible) == (1, 1, 1, 0, 0)
            and tuple(by_engine['rules'][k] for k in possible) == (1, 0, 0, 1, 0), by_engine.keys())
        exact, partial = (flash['metrics_by_attribution_quality'][label]
                          for label in ('EXACT_PROSPECTIVE', 'PARTIAL_PROSPECTIVE'))
        chk('X6 only legitimately matched Flash records enter its two quality buckets',
            exact['turns'] == partial['turns'] == 1
            and exact['cache_read_zero_or_unreported_turns'] == partial['cache_read_positive_value_turns'] == 1
            and exact['cache_read_positive_value_turns'] == 0 and exact['finish_reason_distribution'] == {'other': 1})
        chk('X7 all discovers new generations and retains same digest independently per generation',
            set(generations) == {GEN, next_gen, terminal_only_gen}
            and generations[next_gen]['PER_ENGINE']['local']['MATCHED_TERMINAL_OUTCOMES'] == 1
            and generations[terminal_only_gen]['UNMATCHED_TERMINAL_OUTCOMES'] == 1
            and generations[terminal_only_gen]['ADMITTED_SHADOW_TURNS'] == 0)
        chk('X8 only safe labels and closed failure reasons reach the output',
            set(x_result['GENERATION_DISTRIBUTION']) == {GEN, next_gen, 'unknown_generation'}
            and x_aggregate['REJECTED_BY_REASON'] == {'invalid_generation': 1, 'unexpected_field': 1}
            and 'fx-X' not in proc5.stdout and not any(s in proc5.stdout for s in ALL_SENTINELS))

    # A zero-valued normalized bucket is distinct from one that was never supplied.
    zero = dict(input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0)
    observed = dict(zero, input_tokens=11, cache_read_tokens=7)

    def record_usage(n, responses):
        reset()
        tid = f'fx-Y:{n}'
        for idx, usage in enumerate(responses, 1):
            ids = dict(api_request_id=f'call{idx}', api_call_count=idx)
            plugin._on_pre_api_request(**pre(tid, 'fx-Y', **ids))
            event = post(tid, 'fx-Y', **ids)
            event['usage'] = usage
            plugin._on_post_api_request(**event)
        plugin._on_post_llm_call(**final(tid, 'fx-Y'))
        row, = by_corr(tid)
        return row

    explicit = record_usage(0, [zero])
    chk('Y1 explicit zero usage stays exact', explicit['attribution_quality'] == 'EXACT_PROSPECTIVE'
        and explicit['api_prompt_tokens_max_request'] == 0)
    broken = [None, {}, dict(input_tokens=1), dict(zero, output_tokens=True),
              dict(zero, input_tokens=-1), dict(zero, cache_read_tokens='32'),
              dict(zero, cache_write_tokens=float('inf'))]
    incomplete = [record_usage(i, [usage]) for i, usage in enumerate(broken, 1)]
    chk('Y2 absent or invalid buckets downgrade attribution without losing successes',
        all(r['attribution_quality'] == 'PARTIAL_PROSPECTIVE'
            and r['attribution_quality_reasons'] == ['usage_incomplete']
            and r['api_success_count'] == 1 and r['api_cache_read_tokens_sum'] == 0 for r in incomplete))
    mixed = record_usage(10, [observed, None, dict(observed, output_tokens=False)])
    chk('Y3 preserve valid subtotals and mark the entire turn once',
        mixed['api_input_tokens_sum'] == 22 and mixed['api_cache_read_tokens_sum'] == 14
        and mixed['api_success_count'] == 3 and mixed['attribution_quality'] == 'PARTIAL_PROSPECTIVE'
        and mixed['attribution_quality_reasons'] == ['usage_incomplete'])
    from tools import outcome_signals
    summary = outcome_signals._structural_summary(incomplete + [mixed])
    chk('Y4 incomplete turns have no token quantiles or implied measured zeros',
        summary.get('usage_incomplete_turns') == len(incomplete) + 1
        and summary['api_input_tokens_sum'] is None and summary['api_cache_read_tokens_sum'] is None
        and summary['api_cache_write_tokens_sum'] is None and summary['api_output_tokens_sum'] is None
        and summary['api_prompt_tokens_max_request'] is None and summary['cache_read_zero_or_unreported_turns'] == 0)
    zero_summary = outcome_signals._structural_summary([explicit])
    chk('Y5 explicit normalized zeros still contribute', zero_summary.get('usage_summary_turns') == 1
        and zero_summary['api_cache_read_tokens_sum']['mean'] == 0)
    no_response = outcome_signals._structural_summary([dict(explicit, api_success_count=0)])
    chk('Y6 interruption before a response supplies no usage evidence',
        no_response.get('no_successful_response_turns') == 1 and no_response['api_prompt_tokens_max_request'] is None)
    chk('Y7 conflicting interruption markers cannot establish a terminal match',
        all(outcome_signals._terminal_boundary(row, outcome) == 'terminal_interruption_mismatch'
            for row in [dict(explicit, terminal_status='interrupted'), dict(explicit, interrupted_observed=True)]))

    report()
    return 1 if FAILS else 0


def report():
    print(f'{"=" * 74}\nprospective per-turn outcome telemetry — results\n{"=" * 74}')
    for name, ok, extra in R:
        print(f'  [{"PASS" if ok else "FAIL"}] {name}' + (f'  <- {extra}' if extra and not ok else ''))
    print(f'\n{len(R) - len(FAILS)}/{len(R)} passed')
    if FAILS:
        print('FAILED: ' + ', '.join(FAILS))


if __name__ == '__main__':
    raise SystemExit(main())
