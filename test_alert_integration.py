"""Offline checks for notification accuracy at real DNS mutation boundaries."""
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import huaweicloudsdkdns.v2 as sdk

import cf_isp_dns as app


HOST = 'edge.example.com.'
ZONE = '0' * 32


def record(line, address='104.16.1.1'):
    return {'id': line, 'name': HOST, 'line': line, 'type': 'A', 'status': 'ACTIVE',
            'ttl': 300, 'records': [address], 'weight': 1}


def records(address='104.16.1.1'):
    return [record(line, address) for line in app.LINES.values()]


def desired(address='104.16.1.2'):
    return {line: [address] for line in app.LINES.values()}


class MutationAlertTests(unittest.TestCase):
    def backend(self, trace, rows=None):
        """Use real Huawei dispatch and recheck methods, with no network transport."""
        backend = object.__new__(app.Huawei)
        backend.dns, backend.zone, backend.host = sdk, ZONE, HOST
        backend.progress = trace.phase
        backend.client = Mock()
        backend.rows = deepcopy(records() if rows is None else rows)
        backend.read = lambda: deepcopy(backend.rows)
        return backend

    def test_concurrent_edit_is_not_reported_as_a_write_attempt(self):
        trace = app.RunTrace(Mock())
        backend = self.backend(trace)
        original = deepcopy(backend.rows)
        backend.rows[0]['ttl'] = 600
        trace.phase('cloud_recheck')
        with self.assertRaises(ValueError) as caught:
            backend.batch(app.changes(HOST, 300, desired(), original), original)
        self.assertFalse(trace.write_started)
        self.assertEqual(app.categorize_failure(caught.exception, trace), 'concurrent')
        backend.client.batch_update_record_set_with_line.assert_not_called()

    def test_batch_timeout_after_dispatch_requires_immediate_uncertainty_alert(self):
        trace = app.RunTrace(Mock())
        backend = self.backend(trace)
        backend.client.batch_update_record_set_with_line.side_effect = TimeoutError('private details')
        with self.assertRaises(TimeoutError) as caught:
            app.sync(backend, HOST, 300, desired(), 'apply', progress=trace.phase)
        self.assertTrue(trace.write_started)
        self.assertFalse(trace.dns_verified)
        self.assertEqual(app.categorize_failure(caught.exception, trace), 'write_uncertain')

    def test_partial_bootstrap_stays_uncertain_when_later_create_fails(self):
        trace = app.RunTrace(Mock())
        backend = self.backend(trace, [])

        def create(request):
            if backend.rows:
                raise TimeoutError('second create response lost')
            backend.rows.append(record(request.body.line, request.body.records[0]))

        backend.client.create_record_set_with_line.side_effect = create
        with self.assertRaises(TimeoutError) as caught:
            app.sync(backend, HOST, 300, desired(), 'bootstrap', progress=trace.phase)
        self.assertEqual(len(backend.rows), 1)
        self.assertTrue(trace.write_started)
        self.assertEqual(app.categorize_failure(caught.exception, trace), 'write_uncertain')

    def test_acknowledged_write_with_wrong_readback_remains_uncertain(self):
        trace = app.RunTrace(Mock())
        backend = self.backend(trace)
        with patch.object(app.time, 'sleep'), self.assertRaises(RuntimeError) as caught:
            app.sync(backend, HOST, 300, desired(), 'apply', progress=trace.phase)
        self.assertTrue(trace.write_started)
        self.assertFalse(trace.dns_verified)
        self.assertEqual(app.categorize_failure(caught.exception, trace), 'write_uncertain')

    def test_snapshot_confirmation_failure_does_not_claim_dns_is_unconfirmed(self):
        trace = app.RunTrace(Mock())
        backend = self.backend(trace)
        backend.client.batch_update_record_set_with_line.side_effect = (
            lambda request: setattr(backend, 'rows', records('104.16.1.2')))
        journal = Mock()
        journal.confirm.side_effect = OSError('snapshot disk write failed')
        with self.assertRaises(OSError) as caught:
            app.sync(backend, HOST, 300, desired(), 'apply', journal, progress=trace.phase)
        self.assertTrue(trace.write_started)
        self.assertTrue(trace.dns_verified)
        self.assertEqual(app.categorize_failure(caught.exception, trace), 'storage')

    def test_noop_checks_storage_before_claiming_full_recovery(self):
        trace = app.RunTrace(Mock())
        backend = self.backend(trace, records('104.16.1.2'))
        journal = Mock()
        journal.check_health.side_effect = OSError('state storage unavailable')
        with self.assertRaises(OSError) as caught:
            app.sync(backend, HOST, 300, desired(), 'apply', journal, progress=trace.phase)
        journal.check_health.assert_called_once()
        journal.save_before.assert_not_called()
        backend.client.batch_update_record_set_with_line.assert_not_called()
        self.assertFalse(trace.write_started)
        self.assertEqual(app.categorize_failure(caught.exception, trace), 'storage')

    def test_source_forbidden_is_not_misdiagnosed_as_huawei_credentials(self):
        trace = app.RunTrace(Mock())
        trace.phase('source_fetch')
        error = HTTPError('https://example.invalid/feed', 403, 'Forbidden', {}, None)
        self.assertEqual(app.categorize_failure(error, trace), 'network')

    def test_huawei_read_authentication_failure_is_immediate_auth_alert(self):
        trace = app.RunTrace(Mock())
        trace.phase('cloud_read')
        error = RuntimeError('sensitive provider response')
        error.status_code = 401
        self.assertEqual(app.categorize_failure(error, trace), 'auth')


class MainAlertIntegrationTests(unittest.TestCase):
    def setUp(self):
        previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, previous_umask)
        self.temp = tempfile.TemporaryDirectory(prefix='cf-dns-alert-integration-')
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / 'dns'
        self.state.mkdir(mode=0o700)
        self.alert_state = Path(self.temp.name) / 'alerts'
        self.env = {'DNS_HOST': HOST, 'DNS_ZONE_ID': ZONE,
                    'DNS_STATE_DIR': str(self.state), 'DNS_ALERT_STATE_DIR': str(self.alert_state),
                    'TG_ENABLED': 'true', 'TG_BOT_TOKEN': '123:FAKE_TEST_TOKEN', 'TG_CHAT_ID': '123'}
        self.doc = {'Cf': {'update_time': int(time.time()),
                          'result': {name: ['104.16.1.1'] for name in app.LINES}}}

    def run_main(self, mode, backend, reporter=None, fetch_side_effect=None):
        patches = [patch.dict(os.environ, self.env, clear=True),
                   patch.object(sys, 'argv', ['cf_isp_dns.py', mode]),
                   patch.object(app, 'fetch', side_effect=fetch_side_effect or [
                       json.dumps(self.doc), '104.16.0.0/13\n']),
                   patch.object(app, 'Huawei', return_value=backend)]
        from contextlib import ExitStack
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(redirect_stdout(io.StringIO()))
            if reporter is not None:
                stack.enter_context(patch.object(app, 'Reporter', return_value=reporter))
            return app.main()

    def test_complete_noop_is_reported_successful_without_dns_write(self):
        reporter = Mock()
        backend = Mock()
        backend.read.return_value = records()
        self.run_main('apply', backend, reporter)
        reporter.start.assert_called_once()
        reporter.failure.assert_not_called()
        reporter.success.assert_called_once()
        self.assertIn('storage', reporter.success.call_args.kwargs['checked'])
        backend.batch.assert_not_called()
        backend.create.assert_not_called()
        self.assertFalse(list(self.state.glob('*before-*.json')))

    def test_feed_and_plan_do_not_create_alert_state(self):
        for mode in ('feed', 'plan'):
            with self.subTest(mode=mode):
                backend = Mock()
                backend.read.return_value = records()
                self.run_main(mode, backend)
                self.assertFalse(self.alert_state.exists())
                backend.batch.assert_not_called()
                backend.create.assert_not_called()

    def test_download_failure_is_recorded_and_original_failure_still_reaches_caller(self):
        reporter = Mock()
        error = TimeoutError('FAKE_PRIVATE_PROVIDER_DETAILS')
        with self.assertRaises(TimeoutError):
            self.run_main('apply', Mock(), reporter, error)
        reporter.phase.assert_called_once_with('source_fetch', [])
        reporter.failure.assert_called_once_with('network')
        reporter.success.assert_not_called()

    def test_cli_error_output_does_not_copy_raw_transport_secrets(self):
        sentinel = 'FAKE_PRIVATE_PROVIDER_DETAILS_DO_NOT_LOG'
        script = '''
import runpy
import sys
from unittest.mock import Mock, patch
sys.argv = ['cf_isp_dns.py', 'apply']
opener = Mock()
opener.open.side_effect = RuntimeError('FAKE_PRIVATE_PROVIDER_DETAILS_DO_NOT_LOG')
with patch('urllib.request.build_opener', return_value=opener):
    runpy.run_path('cf_isp_dns.py', run_name='__main__')
'''
        env = dict(self.env, TG_ENABLED='false')
        proc = subprocess.run([sys.executable, '-c', script], cwd=Path(app.__file__).parent,
                              env=env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(sentinel, proc.stdout + proc.stderr)
        self.assertNotIn('Traceback', proc.stderr)


if __name__ == '__main__':
    unittest.main()
