"""Offline checks for engine-isolated shadow statistics."""

from contextlib import redirect_stdout
from io import StringIO
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'tools'))
import shadow_stats as stats  # noqa: E402


_SOURCES = {'user-session': 'feishu', 'cli-session': 'oneshot'}
_GEN = 'canonical-0.2.0'


def record(turn, **changes):
    return {
        'turn_id': f'user-session:{turn}',
        'route': 'deepseek_flash',
        'would_execute': 'deepseek_flash',
        'success': True,
        'confidence': 0.8,
        'p_deepseek': 0.9,
        'p_mimo': 0.1,
        'latency_ms': 11,
        'input_tokens': 24,
        'output_tokens': 5,
        'task_length': 'short',
        'deployment_generation': _GEN,
        **changes,
    }


class ShadowEngineStatsTest(unittest.TestCase):
    def test_only_absent_engine_defaults_to_jev(self):
        self.assertEqual(stats.decision_engine({}), 'jev')
        for engine in ('jev', 'deepseek_flash', 'rules', 'local'):
            self.assertEqual(stats.decision_engine({'decision_engine': engine}), engine)
        for value in (None, '', 'JEV', 'jev ', True, ['jev'], {'engine': 'jev'}, 'private engine name'):
            with self.subTest(value=value):
                self.assertEqual(stats.decision_engine({'decision_engine': value}), 'unknown')

    def test_scores_usage_and_decisions_are_isolated_per_engine(self):
        rows = [
            record('same-turn'),
            record('same-turn', decision_engine='deepseek_flash', score_kind='self_report',
                   route='mimo_pro', confidence=0.64, p_deepseek=0.35, p_mimo=0.65,
                   latency_ms=52, input_tokens=31, output_tokens=7),
            record('failed', decision_engine='deepseek_flash', route='ERROR:timeout',
                   success=False, error='timeout', confidence=None, latency_ms=101,
                   input_tokens=None, output_tokens=None),
            record('rules', decision_engine='rules', score_kind='heuristic',
                   confidence=0.7, p_deepseek=0.7, p_mimo=0.3, latency_ms=0,
                   input_tokens=None, output_tokens=None),
            record('local', decision_engine='local', score_kind='self_report',
                   confidence=0.6, input_tokens=12, output_tokens=3),
            record('unknown', decision_engine=['mystery'], confidence=0.42),
        ]
        result = stats.build(rows, _SOURCES)
        self.assertTrue(result['mixed_engines'])
        self.assertIsNone(result['would_execute'])
        self.assertEqual(result['confidence']['n'], 0)
        self.assertEqual(result['margin']['n'], 0)
        self.assertEqual(result['latency']['n'], 0)
        self.assertEqual(result['route_pct'], {})
        self.assertIsNone(result['error_pct'])

        engines = result['by_engine']
        self.assertEqual(set(engines), {'jev', 'deepseek_flash', 'rules', 'local', 'unknown'})
        self.assertEqual(engines['jev']['route_counts_success'], {'deepseek_flash': 1})
        self.assertEqual(engines['jev']['confidence']['median'], 0.8)
        flash = engines['deepseek_flash']
        self.assertEqual((flash['real_turns'], flash['real_success'], flash['real_failure']), (2, 1, 1))
        self.assertEqual(flash['route_counts_success'], {'mimo_pro': 1})
        self.assertEqual(flash['errors'], {'timeout': 1})
        self.assertEqual(flash['confidence']['median'], 0.64)
        self.assertAlmostEqual(flash['margin']['median'], 0.30)
        self.assertEqual(flash['score_kind'], 'self_report')
        self.assertEqual((flash['latency']['n'], flash['latency']['max']), (2, 101))
        self.assertEqual(flash['tokens']['input_tokens']['total'], 31)
        self.assertEqual(flash['tokens']['output_tokens']['total'], 7)
        self.assertEqual(engines['rules']['tokens']['input_tokens']['n'], 0)
        self.assertEqual(engines['local']['tokens']['output_tokens']['total'], 3)
        self.assertEqual(engines['unknown']['confidence']['n'], 0)
        self.assertEqual(result['by_generation'][_GEN]['by_engine']['deepseek_flash'], flash)

    def test_privacy_fallback_is_a_record_without_a_decision(self):
        result = stats.build([
            record('blocked', decision_engine='deepseek_flash', route='LOCAL_PRIVACY_FALLBACK'),
            record('allowed', decision_engine='deepseek_flash'),
        ], _SOURCES)
        flash = result['by_engine']['deepseek_flash']
        self.assertEqual(flash['real_turns'], 2)
        self.assertEqual(flash['real_success'], 1)
        self.assertEqual(flash['real_failure'], 0)
        self.assertEqual(flash['decision_attempts'], 1)
        self.assertEqual(flash['no_decision_count'], 1)
        self.assertEqual(flash['privacy_fallback'], 1)
        self.assertEqual(flash['route_counts_success'], {'deepseek_flash': 1})
        self.assertEqual(flash['route_pct'], {'deepseek_flash': 100.0})
        self.assertEqual(flash['latency']['n'], 1)
        self.assertEqual(flash['tokens']['input_tokens']['total'], 24)
        self.assertEqual(flash['confidence']['n'], 1)
        self.assertEqual(flash['would_execute'], {'deepseek_flash': 1})

    def test_generation_and_source_filters_compose_with_engine(self):
        legacy = record('legacy', route='mimo_pro', would_execute='mimo_pro')
        legacy.pop('deployment_generation')
        rows = [
            legacy,
            record('canonical', decision_engine='jev'),
            record('flash', decision_engine='deepseek_flash'),
            record('offline', turn_id='OFFLINE-TEST-private-turn', decision_engine='deepseek_flash'),
            record('cli', turn_id='cli-session:private-turn', decision_engine='jev'),
        ]
        mixed = stats.build(rows, _SOURCES, engine='jev')
        self.assertEqual(set(mixed['by_engine']), {'jev'})
        self.assertEqual(mixed['total_records'], 3)
        self.assertIsNone(mixed['would_execute'])
        self.assertEqual(mixed['would_execute_by_generation'], {
            _GEN: {'deepseek_flash': 1}, stats.GENERATION_LEGACY: {'mimo_pro': 1},
        })
        flash = stats.build(rows, _SOURCES, generation=_GEN, engine='deepseek_flash')
        self.assertEqual(flash['excluded'], {'excluded_manual_test': 1})
        self.assertEqual(flash['real_turns'], 1)
        self.assertEqual(flash['confidence']['n'], 1)
        self.assertEqual(flash['would_execute'], {'deepseek_flash': 1})

    def test_free_text_and_untrusted_numbers_do_not_reach_reports(self):
        sentinel = 'synthetic private phrase'
        rows = [
            record('ignored', turn_id='OFFLINE-TEST-' + sentinel, decision_engine=sentinel),
            record('source', turn_id='synthetic-source:' + sentinel),
            record('bad-decision', decision_engine=sentinel, score_kind=sentinel,
                   deployment_generation=sentinel, route='ERROR:' + sentinel,
                   success=False, error=sentinel, actual_model=sentinel, decision_model=sentinel,
                   prompt=sentinel, task_length=sentinel, would_execute=sentinel,
                   latency_ms=float('inf'), input_tokens=True, output_tokens=-4),
            record('good-route', task_length=sentinel, confidence=float('nan'), p_mimo=False,
                   score_kind=sentinel, would_execute=sentinel, output_tokens=2.5),
        ]
        result = stats.build(rows, {**_SOURCES, 'synthetic-source': sentinel})
        self.assertNotIn(sentinel, json.dumps(result, allow_nan=False))
        self.assertNotIn(sentinel, stats.render(result))
        self.assertEqual(result['by_engine']['unknown']['errors'], {'other': 1})
        self.assertEqual(result['by_engine']['unknown']['latency']['n'], 0)
        self.assertEqual(result['by_engine']['unknown']['tokens']['input_tokens']['n'], 0)
        self.assertEqual(result['by_engine']['jev']['tokens']['output_tokens']['n'], 0)
        self.assertEqual(result['by_engine']['jev']['confidence']['n'], 0)
        self.assertEqual(result['task_length_route'], {'unknown': {'deepseek_flash': 1}})

    def test_cli_reads_only_synthetic_files_and_applies_both_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            file = root / 'shadow-synthetic.jsonl'
            file.write_text('\n'.join([
                'null', '[]', '{bad JSON',
                json.dumps(record('jev')),
                json.dumps(record('flash', decision_engine='deepseek_flash')),
                json.dumps(record('flash-other-generation', decision_engine='deepseek_flash',
                                  deployment_generation='other-generation')),
            ]), encoding='utf-8')
            db = root / 'state.db'
            conn = sqlite3.connect(db)
            try:
                conn.execute('CREATE TABLE sessions (id TEXT, source TEXT)')
                conn.executemany('INSERT INTO sessions VALUES (?, ?)', _SOURCES.items())
                conn.commit()
            finally:
                conn.close()
            before = (file.read_bytes(), db.read_bytes())
            out = StringIO()
            with patch.object(stats, 'LOGDIR', root), patch.object(stats, 'DB', db.as_posix()), redirect_stdout(out):
                code = stats.main(['--group-by-generation', '--generation', _GEN, '--engine', 'deepseek_flash', '--json'])
            self.assertEqual(code, 0)
            result = json.loads(out.getvalue())
            self.assertEqual(result['real_turns'], 1)
            self.assertEqual(set(result['by_engine']), {'deepseek_flash'})
            self.assertEqual(result['generations'], [_GEN])
            self.assertEqual((file.read_bytes(), db.read_bytes()), before)


if __name__ == '__main__':
    unittest.main()
