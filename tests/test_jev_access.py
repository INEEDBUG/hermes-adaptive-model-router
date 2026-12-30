"""Network-free coverage of the JEV access check and the single shadow worker."""
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from router import client, config, shadow  # noqa: E402
spec = importlib.util.spec_from_file_location('access_probe', ROOT / 'tools/check_jev_access.py')
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def denied(body, code=403):
    return urllib.error.HTTPError('https://example.invalid', code, 'denied', {}, io.BytesIO(body))


class AccessTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            'HERMES_HOME': str(tmp), 'JEV_ROUTER_ROOT': str(ROOT), 'JEV_ALLOWED_PLATFORMS': 'feishu',
            'JEV_STATE_DIR': str(tmp), 'TYPESAFE_API_KEY': 'fake',
        }, clear=True))
        self.enterContext(patch.object(config, 'ENV_PATH', tmp / '.env'))
        self.enterContext(patch.object(config, 'LOG_DIR', tmp / 'logs'))
        self.enterContext(patch.object(client, '_open', side_effect=AssertionError('no network')))
        self.addCleanup(shadow._access_blocked.clear)
        self.body = b'{"detail":{"message":"Your organization has been deactivated. private-test-sentinel"}}'

    def test_reasons_are_bounded_and_no_body_is_retained(self):
        for body, code, reason in (
            (self.body, 403, client.ORG_DISABLED),
            (b'{"detail":"Organization deactivated."}', 403, client.ORG_DISABLED),
            (b'{"detail":{"message":"Forbidden","extra":"organization deactivated"}}', 403, 'http_403'),
            (b'{"detail":{"message":null}}', 403, 'http_403'),
            (b'{"detail":"organization_deactivated"}', 403, client.ORG_DISABLED),
            (self.body, 401, 'http_401'), (b'{"detail":"Forbidden"}', 403, 'http_403'),
            (b'{"detail":"Organization not deactivated"}', 403, 'http_403'),
            (b'<html>organization deactivated</html>', 403, 'http_403'),
            (b' ' * 8192 + self.body, 403, 'http_403'), (b'{"detail":[]}', 403, 'http_403'),
        ):
            with self.subTest(code=code, reason=reason):
                client._open.side_effect = denied(body, code)
                result = client.route({'task': 'fixture'})
                self.assertEqual(result['error'], reason)
                self.assertNotIn('private-test-sentinel', json.dumps(result))

    def test_queued_and_future_samples_are_stopped_after_confirmed_denial(self):
        client._open.side_effect = denied(self.body)
        item = {'dossier': {'task': {'length': 1}}}
        with patch.object(shadow, '_write') as log:
            shadow._work(item)
            shadow._work(item)
            self.assertFalse(shadow.submit(item['dossier']))
            self.assertTrue(shadow.access_blocked())
            self.assertEqual(client._open.call_count, 1)
            log.assert_called_once()
            self.assertEqual(log.call_args.args[0]['error'], client.ORG_DISABLED)
            self.assertNotIn('private-test-sentinel', str(log.call_args))
        spec = importlib.util.spec_from_file_location('jev', ROOT / 'plugin/__init__.py')
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        with patch.object(plugin, '_resolve_mode', return_value='shadow'), patch('router.dossier.build') as build:
            plugin._on_pre_api_request(platform='feishu', turn_origin='user', user_message='test')
            build.assert_not_called()

    def test_generic_denial_does_not_classify_the_organization(self):
        client._open.side_effect = denied(b'{}')
        with patch.object(shadow, '_write'):
            shadow._work({'dossier': {}})
        self.assertFalse(shadow.access_blocked())

    def test_read_only_probe_does_not_submit_after_failed_model_list(self):
        with patch.object(client, 'models', side_effect=denied(self.body)), patch.object(client, 'route') as send:
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(probe.main(['--synthetic']), 1)
            self.assertIn(client.ORG_DISABLED, out.getvalue())
            self.assertNotIn('private-test-sentinel', out.getvalue())
            send.assert_not_called()

    def test_inference_requires_opt_in_and_valid_model_list(self):
        with patch.object(client, 'models', side_effect=[[], ['alias'], ['alias']]), \
                patch.object(client, 'route', return_value={'ok': True}) as send, redirect_stdout(io.StringIO()):
            self.assertEqual(probe.main(['--synthetic']), 1)
            self.assertEqual(probe.main([]), 0)
            send.assert_not_called()
            self.assertEqual(probe.main(['--synthetic']), 0)
            send.assert_called_once()


if __name__ == '__main__':
    unittest.main()
