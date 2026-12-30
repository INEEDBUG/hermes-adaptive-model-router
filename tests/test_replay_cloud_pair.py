"""Offline CLI regression tests for the two-stage cloud decision replay."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


TOOL = Path(__file__).resolve().parents[1] / 'tools' / 'replay_cloud_pair.py'


def decision(score, ms):
    return {'score': score, 'ms': ms}


def row(row_id, expected, flash, reviewer):
    return {'id': row_id, 'expected': expected, 'flash': flash, 'reviewer': reviewer}


def jsonl(*rows):
    return ''.join(json.dumps(item) + '\n' for item in rows).encode('utf-8')


def cli(data=b'', *args):
    return subprocess.run([sys.executable, '-B', str(TOOL), *args],
                          input=data, capture_output=True, check=False)


def counts(hit, under, over, fast, reviews=0, late=0, failures=0):
    return dict(hit=hit, under=under, over=over, fast=fast,
                reviews=reviews, late=late, failures=failures)


class ReplayCloudPairTest(unittest.TestCase):
    def test_replay_counts_only_consulted_reviewers_and_combined_latency(self):
        sample = jsonl(
            row(1, 'fast', decision(.65, 1000), decision(.65, 2000)),
            row(2, 'strong', decision(.9, 2000), decision(.9, 1000.01)),
            row(3, 'fast', decision(.9, 3001), decision(.9, 1)),
            row(4, 'strong', decision(.64, 100), None),
            row(5, 'fast', None, decision(.9, 100)),
            row(6, 'fast', decision(.9, 200), None),
            row(7, 'strong', decision(.9, 100), decision(.4, 200)),
            row(8, 'strong', decision(.9, 3000), decision(.9, 0)),
        )
        result = cli(sample)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b'')
        self.assertEqual(json.loads(result.stdout), {
            'n': 8,
            'flash': {
                'raw': counts(4, 3, 1, 6, failures=1),
                'deadline': counts(3, 3, 2, 5, late=1, failures=1),
            },
            'reviewer': {
                'raw': counts(5, 2, 1, 5, failures=2),
                'deadline': counts(5, 2, 1, 5, failures=2),
            },
            'pair': {
                'raw': counts(4, 2, 2, 4, reviews=6, failures=2),
                'deadline': counts(4, 1, 3, 2, reviews=5, late=2, failures=2),
            },
        })

    def test_read_a_named_file_or_explicit_stdin(self):
        sample = jsonl(row(7, 'fast', decision(1, 1499.95), decision(.7, 1500.05)))
        via_stdin = cli(sample, '-')
        self.assertEqual(via_stdin.returncode, 0, via_stdin.stderr)
        with TemporaryDirectory(prefix='replay-cloud-pair-') as scratch:
            path = Path(scratch) / 'fixture with spaces.jsonl'
            path.write_bytes(sample)
            via_file = cli(b'an unused stdin line', str(path))
        self.assertEqual(via_file.returncode, 0, via_file.stderr)
        self.assertEqual(via_file.stdout, via_stdin.stdout)
        self.assertEqual(json.loads(via_file.stdout)['pair']['deadline']['fast'], 1)

    def test_exact_boundaries_in_decimal_json(self):
        payload = (
            b'{"id":1,"expected":"fast","flash":{"score":0.65,"ms":2999.99999999999999999999999999999},'
            b'"reviewer":{"score":0.65,"ms":0.00000000000000000000000000001}}\n'
            b'{"id":2,"expected":"strong","flash":{"score":0.99,"ms":3000},'
            b'"reviewer":{"score":0.99,"ms":1e-80}}\n'
            b'{"id":3,"expected":"strong","flash":{"score":0.6499999999999999999999999999999,"ms":0},'
            b'"reviewer":{"score":1,"ms":0}}\n'
        )
        result = cli(payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        pair = json.loads(result.stdout)['pair']
        self.assertEqual(pair['raw'], counts(2, 1, 0, 2, reviews=2))
        self.assertEqual(pair['deadline'], counts(3, 0, 0, 1, reviews=2, late=1))

    def test_bad_nested_and_top_level_values_produce_no_partial_output(self):
        valid = jsonl(row(10, 'fast', decision(.9, 11), decision(.9, 12)))
        inputs = {
            'unknown row field': {**row(11, 'fast', None, None), 'fixture-private-marker': 1},
            'unknown decision field': row(11, 'strong', {'ms': 1, 'fixture-private-marker': 1, 'score': .9}, None),
            'missing field': {'id': 11, 'expected': 'fast', 'flash': None},
            'wrong decision type': row(11, 'strong', [], None),
            'boolean score': row(11, 'fast', decision(True, 20), None),
            'boolean ms': row(11, 'fast', decision(.9, False), None),
            'boolean id': row(True, 'fast', None, None),
            'noninteger id': row(1.1, 'fast', None, None),
            'nonpositive id': row(0, 'fast', None, None),
            'wrong route': row(11, 'fixture-private-marker', None, None),
            'negative ms': row(11, 'strong', decision(.9, -1), None),
            'score too high': row(11, 'strong', decision(1.01, 5), None),
            'negative score': row(11, 'strong', decision(-.01, 5), None),
            'nonfinite score': row(11, 'fast', decision(float('nan'), 9), None),
            'nonfinite ms': row(11, 'fast', decision(.9, float('inf')), None),
            'missing score': row(11, 'fast', {'ms': 5}, None),
            'duplicate id': row(10, 'strong', None, None),
        }
        for name, item in inputs.items():
            with self.subTest(name=name):
                self.assert_bad(valid + jsonl(item), b'line 2')

    def test_bad_json_duplicate_fields_blank_input_and_extra_arguments_fail_closed(self):
        self.assert_bad(b'', b'empty input')
        self.assert_bad(b'\n', b'line 1')
        self.assert_bad(b'fixture-private-marker\n', b'line 1')
        self.assert_bad(b'\xff\n', b'line 1')
        duplicate = (b'{"id":1,"expected":"strong","flash":null,"reviewer":'
                     b'{"score":0.9,"score":0.4,"ms":11}}\n')
        self.assert_bad(duplicate, b'line 1')
        result = cli(b'', '-', 'fixture-private-marker')
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b'')
        self.assertNotIn(b'fixture-private-marker', result.stderr)

    def assert_bad(self, payload, reason):
        result = cli(payload)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, b'')
        self.assertIn(reason, result.stderr)
        self.assertNotIn(b'fixture-private-marker', result.stderr)
        self.assertNotIn(b'Traceback', result.stderr)


if __name__ == '__main__':
    unittest.main()
