"""Offline contract for local and hosted classifiers, including queue stop behavior."""
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from router import client, config, dossier, engines, shadow, state
import plugin


def reply(content='{"flash_score":0.91}', finish='stop'):
    return io.BytesIO(json.dumps({
        'choices': [{'finish_reason': finish, 'message': {'content': content}}],
        'usage': {'prompt_tokens': 30, 'completion_tokens': 7}
    }).encode())


class EngineTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'HERMES_HOME': home}, clear=True))
        self.enterContext(patch.object(config, 'ENV_PATH', Path(home) / '.env'))
        self.enterContext(patch.object(config, '_cache', {'at': 0, 'env': {}}))
        self.enterContext(patch.object(client, 'route', side_effect=AssertionError('unexpected JEV')))
        self.send = self.enterContext(patch.object(client, '_open', side_effect=AssertionError('unexpected HTTP')))
        self.enterContext(patch('socket.getaddrinfo', side_effect=AssertionError('no DNS')))
        self.addCleanup(shadow._flash_blocked.clear)
        self.addCleanup(shadow._access_blocked.clear)

    def test_engine_pin_and_legacy_selection(self):
        self.assertEqual(config.decision_engine(), 'jev')
        for value in ['bogus', '', '  ']:
            os.environ['JEV_DECISION_ENGINE'] = value
            self.assertIsNone(config.decision_engine())
        os.environ['JEV_DECISION_ENGINE'] = 'deepseek_flash'
        state.write_state('shadow', decision_engine='deepseek_flash')
        self.assertEqual(state.resolve()['mode'], 'shadow')
        del os.environ['JEV_DECISION_ENGINE']
        self.assertEqual(state.resolve()['mode'], 'off')
        state.write_state('shadow')
        self.assertEqual(state.resolve()['mode'], 'shadow')
        with patch.object(client, 'route', return_value={'ok': True}) as jev:
            self.assertTrue(engines.decide('jev', {}, 2)['ok'])
            jev.assert_called_once_with({}, timeout=2)

    def test_rules_offline_and_bounded(self):
        for message, expected in [('你好', 'deepseek_flash'), ('生产系统迁移', 'mimo_pro'),
                                  ('总结这句话', 'deepseek_flash'), ('多租户架构设计', 'mimo_pro'),
                                  ('debug a broken function', 'mimo_pro'), ('A long sentence. ' * 120, 'mimo_pro')]:
            data, _ = dossier.build(message)
            self.assertLessEqual(len(data['task']['current_turn']), 1200)
            result = engines.decide('rules', data, 3)
            self.assertEqual(result['choice'], expected)
            self.assertEqual(sum(result['probabilities'].values()), 1)
            self.assertIsNone(shadow.simulate(result))
        self.assertFalse(engines.decide('unknown', {}, 1)['ok'])

    def test_flash_request_uses_only_scrubbed_input(self):
        self.assertEqual(engines.decide(engines.FLASH, {}, 1)['error'], 'credential_missing')
        os.environ['DEEPSEEK_API_KEY'] = 'fixture'
        os.environ['TYPESAFE_API_KEY'] = 'unused'
        self.send.side_effect = [reply()]
        data, _ = dossier.build('请查demo@example.org和主机192.0.2.1，DEMO_API_KEY=hiddenvalue')
        result = engines.decide(engines.FLASH, data, 3)
        req = self.send.call_args.args[0]
        self.assertEqual(req.full_url, 'https://api.deepseek.com/chat/completions')
        self.assertEqual(req.get_header('Authorization'), 'Bearer fixture')
        body = json.loads(req.data)
        self.assertEqual(json.loads(body['messages'][1]['content']), data)
        self.assertEqual(body['thinking'], {'type': 'disabled'})
        self.assertEqual(body['model'], 'deepseek-flash')
        self.assertEqual(self.send.call_args.kwargs['timeout'], 3)
        for needle in [b'example.org', b'192.0.2.1', b'hiddenvalue', b'unused', b'fixture']:
            self.assertNotIn(needle, req.data)
        self.assertEqual((result['choice'], result['input_tokens'], result['output_tokens']),
                         ('deepseek_flash', 30, 7))

    def test_ambiguous_credentials_stay_local(self):
        for text in ['密码：目录', 'Cookie: demo', 'https://example.org/path?test=4', 'token="one two"']:
            self.assertTrue(dossier.build(text)[1]['unsafe'])

    def test_local_is_loopback_only_with_no_proxy_redirect_or_key(self):
        os.environ.update(JEV_LOCAL_MODEL='fixture', DEEPSEEK_API_KEY='unused')
        for url in ['http://localhost:8080/v1', 'http://127.0.0.1:99999/v1',
                    'http://127.0.0.1:80@localhost/v1', 'http://127.0.0.1:80/v1?x']:
            os.environ['JEV_LOCAL_BASE_URL'] = url
            self.assertEqual(engines.decide('local', {}, 1)['error'], 'invalid_local_config')
        os.environ['JEV_LOCAL_BASE_URL'] = 'http://127.0.0.1:8080/v1'
        with patch('urllib.request.build_opener') as builder:
            send = builder.return_value.open
            send.return_value = reply('{"flash_score":0.1}')
            self.assertEqual(engines.decide('local', {}, 1)['choice'], 'mimo_pro')
            proxy, redirect = builder.call_args.args
            self.assertEqual(proxy.proxies, {})
            self.assertIsInstance(redirect, client._NoRedirect)
            req = send.call_args.args[0]
            self.assertFalse(req.has_header('Authorization'))
            self.assertEqual(req.full_url, 'http://127.0.0.1:8080/v1/chat/completions')
            self.assertNotIn('thinking', json.loads(req.data))

    def test_reject_invalid_output_and_hide_errors(self):
        os.environ['DEEPSEEK_API_KEY'] = 'fixture'
        for bad in [reply('{"flash_score":true}'), reply('{"flash_score":2}'),
                    reply('{"flash_score":NaN}'), reply('{"flash_score":0.1,"text":"private"}'),
                    reply(finish='length'), io.BytesIO(b'x' * 65537), io.BytesIO(b'private')]:
            self.send.side_effect = [bad]
            result = engines.decide(engines.FLASH, {}, 1)
            self.assertEqual(result['error'], 'malformed_response')
            self.assertNotIn('private', str(result))
        self.send.side_effect = TimeoutError('private')
        self.assertEqual(engines.decide(engines.FLASH, {}, 1)['error'], 'timeout')

    def test_credit_failure_stops_only_flash(self):
        os.environ['DEEPSEEK_API_KEY'] = 'fixture'
        self.send.side_effect = HTTPError('https://example.org', 402, 'private', {}, io.BytesIO(b'private'))
        with patch.object(shadow, '_write') as write:
            for engine in [engines.FLASH, engines.FLASH, 'rules']:
                shadow._work({'engine': engine, 'dossier': {'task': {'current_turn': 'private'}}})
            self.assertEqual(self.send.call_count, 1)
            self.assertEqual(write.call_count, 2)
            self.assertNotIn('private', str(write.call_args_list))
            first, second = [call.args[0] for call in write.call_args_list]
            self.assertEqual(first['error'], 'http_402')
            self.assertIsNone(first['jev_model'])
            self.assertEqual(second['score_kind'], 'heuristic')
            self.assertTrue(second['success'])
            self.assertFalse(shadow.access_blocked('jev'))

    def test_worker_drops_pending_items_on_stop_or_engine_change(self):
        os.environ['JEV_DECISION_ENGINE'] = 'rules'
        state.write_state('shadow')
        def run_one(engine):
            with patch.object(shadow, '_q') as q, patch.object(shadow, '_work') as work:
                q.get.side_effect = [{'engine': engine}, StopIteration]
                with self.assertRaises(StopIteration):
                    shadow._runner()
                q.task_done.assert_called_once()
                return work.call_count
        self.assertEqual(run_one('rules'), 1)
        self.assertEqual(run_one('jev'), 0)
        (state.state_dir() / state.KILL_NAME).touch()
        self.assertEqual(run_one('rules'), 0)
        self.assertFalse(shadow.submit({}, mode='auto'))

    def test_flash_requires_native_text_and_never_mutates_model(self):
        os.environ.update(JEV_DECISION_ENGINE='deepseek_flash', JEV_ALLOWED_PLATFORMS='feishu')
        state.write_state('shadow', decision_engine='deepseek_flash')
        args = dict(platform='feishu', turn_origin='user', turn_id='fixture', api_call_count=1,
                    retry_count=0, model='actual', user_message='private history')
        origin = SimpleNamespace()
        with patch.dict(sys.modules, {'agent.turn_origin': origin}), patch.object(shadow, 'submit') as submit:
            with patch.object(plugin, '_first_call_of_turn', return_value=True):
                self.assertIsNone(plugin._on_pre_api_request(**args))
                submit.assert_not_called()
                origin.verified_feishu_text = lambda: 'current'
                self.assertIsNone(plugin._on_pre_api_request(**args))
                submit.assert_called_once()
                self.assertEqual(submit.call_args.kwargs['actual_model'], 'actual')
                self.assertNotIn('private', str(submit.call_args))
                self.assertEqual(submit.call_args.args[0]['task']['current_turn'], 'current')
                self.assertFalse(state.AUTO_IMPLEMENTED)


if __name__ == '__main__':
    unittest.main()
