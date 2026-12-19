"""Offline tests for truthful synchronization outcomes in application logs."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import huaweicloudsdkdns.v2 as sdk

import cf_isp_dns as app


HOST = 'edge.example.com.'


def rows(address='104.16.1.1'):
    return [{'id': 'private-record-id-' + line, 'name': HOST, 'line': line,
             'type': 'A', 'status': 'ACTIVE', 'ttl': 300, 'weight': 1,
             'records': [address]} for line in app.LINES.values()]


class SyncLoggingTests(unittest.TestCase):
    def setUp(self):
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        directory = tempfile.TemporaryDirectory(prefix='cf-dns-sync-log-test-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.logs = self.root / 'logs'
        self.env = {'DNS_HOST': HOST, 'DNS_ZONE_ID': '0' * 32,
                    'DNS_STATE_DIR': str(self.root / 'state'),
                    'DNS_ALERT_STATE_DIR': str(self.root / 'alerts'),
                    'DNS_LOG_DIR': str(self.logs), 'LOG_LEVEL': 'INFO',
                    'TG_ENABLED': 'true', 'TG_BOT_TOKEN': '123456:FAKE_TEST_TOKEN_WITH_ENOUGH_CHARS',
                    'TG_CHAT_ID': '123456789'}
        self.out, self.err = io.StringIO(), io.StringIO()
        self.backend = object.__new__(app.Huawei)
        self.backend.dns, self.backend.host, self.backend.zone = sdk, HOST, '0' * 32
        self.backend.rows = rows()
        self.backend.read = lambda: deepcopy(self.backend.rows)
        self.backend.client = Mock()

    def run_app(self, address='104.16.1.1', mode='apply'):
        doc = {'Cf': {'update_time': int(time.time()),
                      'result': {line: [address] for line in app.LINES}}}
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, self.env, clear=True))
            stack.enter_context(patch.object(sys, 'argv', ['cf_isp_dns.py', mode]))
            stack.enter_context(patch.object(app, 'fetch', side_effect=[
                json.dumps(doc), '104.16.0.0/13\n']))
            stack.enter_context(patch.object(app, 'Huawei', return_value=self.backend))
            stack.enter_context(redirect_stdout(self.out))
            stack.enter_context(redirect_stderr(self.err))
            return app.main()

    def events(self, component='sync'):
        path = self.logs / (component + '.log')
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def update_cloud(self, request):
        for change in request.body.recordsets:
            row = next(row for row in self.backend.rows if row['id'] == change.id)
            row.update(records=list(change.records), ttl=change.ttl)

    def test_no_change_is_success_with_source_age_duration_and_one_run_id(self):
        self.run_app()
        events = self.events()
        self.assertEqual(events[0]['event'], 'sync_started')
        finished = events[-1]
        self.assertEqual(finished['event'], 'sync_finished')
        self.assertEqual(finished['result'], 'no_change')
        self.assertTrue(finished['dns_verified'])
        self.assertFalse(finished['write_started'])
        self.assertGreaterEqual(finished['duration_ms'], 0)
        self.assertGreaterEqual(finished['source_age_seconds'], 0)
        self.assertEqual(finished['address_counts'], {line: 1 for line in app.LINES.values()})
        self.assertEqual(len({event['run_id'] for event in events}), 1)
        self.assertNotIn('dns_write_started', [event['event'] for event in events])
        self.assertEqual(json.loads(self.out.getvalue())['changes'], [])
        self.assertFalse(self.events('notify'))
        self.backend.client.batch_update_record_set_with_line.assert_not_called()

    def test_preview_does_not_claim_that_planned_changes_were_written(self):
        self.run_app('104.16.1.2', 'plan')
        events = self.events()
        self.assertIn('dns_change_planned', [event['event'] for event in events])
        self.assertNotIn('dns_write_started', [event['event'] for event in events])
        self.assertEqual(events[-1]['result'], 'preview')
        self.assertFalse(events[-1]['dns_verified'])
        self.backend.client.batch_update_record_set_with_line.assert_not_called()

    def test_successful_update_logs_plan_dispatch_confirmation_and_actual_result(self):
        self.backend.client.batch_update_record_set_with_line.side_effect = self.update_cloud
        self.run_app('104.16.1.2')
        events = self.events()
        names = [event['event'] for event in events]
        for first, second in [('dns_change_planned', 'dns_write_started'),
                              ('dns_write_started', 'dns_verified'),
                              ('dns_verified', 'sync_finished')]:
            self.assertLess(names.index(first), names.index(second))
        finished = events[-1]
        self.assertEqual(finished['result'], 'updated')
        self.assertTrue(finished['write_started'])
        self.assertTrue(finished['dns_verified'])
        self.assertEqual(len(finished['changes']), 4)
        for change in finished['changes']:
            self.assertEqual(change['before'], ['104.16.1.1'])
            self.assertEqual(change['after'], ['104.16.1.2'])
        self.assertNotIn('private-record-id', (self.logs / 'sync.log').read_text())

    def test_concurrent_edit_before_dispatch_logs_no_write(self):
        original = rows()
        changed = rows()
        changed[0]['ttl'] = 600
        self.backend.read = Mock(side_effect=[original, changed])
        with self.assertRaises(app.SyncFailure):
            self.run_app('104.16.1.2')
        events = self.events()
        self.assertEqual(events[-1]['category'], 'concurrent')
        self.assertFalse(events[-1]['write_started'])
        self.assertNotIn('dns_write_started', [event['event'] for event in events])
        self.backend.client.batch_update_record_set_with_line.assert_not_called()

    def test_dispatched_timeout_logs_uncertainty_without_raw_exception(self):
        sentinel = 'PRIVATE_RESPONSE_DO_NOT_LOG'
        self.backend.client.batch_update_record_set_with_line.side_effect = TimeoutError(sentinel)
        with self.assertRaises(TimeoutError):
            self.run_app('104.16.1.2')
        failed = self.events()[-1]
        self.assertEqual(failed['event'], 'sync_failed')
        self.assertEqual(failed['category'], 'write_uncertain')
        self.assertTrue(failed['write_started'])
        self.assertFalse(failed['dns_verified'])
        self.assertEqual(failed['error_type'], 'TimeoutError')
        self.assertNotIn(sentinel, (self.logs / 'sync.log').read_text() + self.err.getvalue())
        notify = self.events('notify')
        self.assertTrue(any(event.get('source_run_id') == failed['run_id'] for event in notify))

    def test_unconfirmed_readback_never_logs_successful_completion(self):
        with patch.object(app.time, 'sleep'), self.assertRaises(app.UnconfirmedWrite):
            self.run_app('104.16.1.2')
        events = self.events()
        self.assertNotIn('dns_verified', [event['event'] for event in events])
        self.assertNotIn('sync_finished', [event['event'] for event in events])
        self.assertEqual(events[-1]['category'], 'write_uncertain')

    def test_post_verification_snapshot_error_keeps_confirmed_dns_status(self):
        self.backend.client.batch_update_record_set_with_line.side_effect = self.update_cloud
        with patch.object(app.SnapshotJournal, 'confirm', side_effect=OSError('private disk details')), \
                self.assertRaises(OSError):
            self.run_app('104.16.1.2')
        events = self.events()
        self.assertIn('dns_verified', [event['event'] for event in events])
        self.assertEqual(events[-1]['category'], 'storage')
        self.assertTrue(events[-1]['dns_verified'])
        self.assertEqual(events[-1]['stage'], 'snapshot_confirm')
        self.assertNotIn('sync_finished', [event['event'] for event in events])

    def test_unusable_log_directory_does_not_block_dns_or_change_success(self):
        self.logs.mkdir()
        self.logs.chmod(0o755)
        self.backend.client.batch_update_record_set_with_line.side_effect = self.update_cloud
        self.run_app('104.16.1.2')
        self.assertTrue(all(row['records'] == ['104.16.1.2'] for row in self.backend.rows))
        self.assertFalse((self.logs / 'sync.log').exists())
        self.assertEqual(len(json.loads(self.out.getvalue())['changes']), 4)
        stderr_events = []
        for line in self.err.getvalue().splitlines():
            try:
                stderr_events.append(json.loads(line))
            except ValueError:
                continue
        self.assertTrue(any(event.get('event') == 'sync_finished' and
                            event.get('result') == 'updated' for event in stderr_events))

    def test_dual_host_run_keeps_host_specific_logs_and_alert_runs(self):
        from contextlib import ExitStack

        first = self.backend
        first.host = '*.cf.ff.cd.'
        first.rows = [dict(row, name='*.cf.ff.cd.') for row in rows()]
        second = object.__new__(app.Huawei)
        second.dns, second.host, second.zone = sdk, 'cf.ff.cd.', '0' * 32
        second.rows = [dict(row, name='cf.ff.cd.') for row in rows()]
        second.read = lambda: deepcopy(second.rows)
        second.client = Mock()

        def update(backend, request):
            for change in request.body.recordsets:
                row = next(row for row in backend.rows if row['id'] == change.id)
                row.update(records=list(change.records), ttl=change.ttl)

        first.client.batch_update_record_set_with_line.side_effect = lambda request: update(first, request)
        second.client.batch_update_record_set_with_line.side_effect = lambda request: update(second, request)
        doc = {'Cf': {'update_time': int(time.time()),
                      'result': {line: ['104.16.1.2'] for line in app.LINES}}}
        env = dict(self.env, DNS_HOST='*.cf.ff.cd', DNS_ALIAS_HOST='cf.ff.cd', LOG_LEVEL='DEBUG')
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, env, clear=True))
            stack.enter_context(patch.object(sys, 'argv', ['cf_isp_dns.py', 'apply']))
            stack.enter_context(patch.object(app, 'fetch', side_effect=[
                json.dumps(doc), '104.16.0.0/13\n']))
            stack.enter_context(patch.object(app, 'Huawei', side_effect=[first, second]))
            stack.enter_context(redirect_stdout(self.out))
            stack.enter_context(redirect_stderr(self.err))
            app.main()

        output = json.loads(self.out.getvalue())
        self.assertEqual(output['hosts'], ['*.cf.ff.cd.', 'cf.ff.cd.'])
        events = self.events()
        finished = next(event for event in events if event['event'] == 'sync_finished')
        self.assertEqual(finished['hosts'], ['*.cf.ff.cd', 'cf.ff.cd'])
        self.assertNotIn('changes', finished)
        self.assertEqual({row['host'] for row in finished['host_changes']},
                         {'*.cf.ff.cd', 'cf.ff.cd'})
        host_finished = [event for event in events if event['event'] == 'sync_host_finished']
        self.assertEqual({event['host'] for event in host_finished}, {'*.cf.ff.cd', 'cf.ff.cd'})
        snapshots = [event for event in events if event['event'] == 'snapshot_saved']
        self.assertEqual({event['host'] for event in snapshots}, {'*.cf.ff.cd', 'cf.ff.cd'})
        state = json.loads((Path(self.env['DNS_ALERT_STATE_DIR']) / 'alerts.json').read_text())
        self.assertEqual({run['host'] for run in state['runs'].values()},
                         {'*.cf.ff.cd', 'cf.ff.cd'})

    def test_second_host_failure_is_reported_with_the_alias_identity(self):
        from contextlib import ExitStack

        first = self.backend
        first.host = '*.cf.ff.cd.'
        first.rows = [dict(row, name='*.cf.ff.cd.') for row in rows()]
        second = object.__new__(app.Huawei)
        second.dns, second.host, second.zone = sdk, 'cf.ff.cd.', '0' * 32
        second.rows = [dict(row, name='cf.ff.cd.') for row in rows()]
        second.read = lambda: deepcopy(second.rows)
        second.client = Mock()

        def update_first(request):
            for change in request.body.recordsets:
                row = next(row for row in first.rows if row['id'] == change.id)
                row.update(records=list(change.records), ttl=change.ttl)

        first.client.batch_update_record_set_with_line.side_effect = update_first
        second.client.batch_update_record_set_with_line.side_effect = TimeoutError('private provider detail')
        doc = {'Cf': {'update_time': int(time.time()),
                      'result': {line: ['104.16.1.2'] for line in app.LINES}}}
        env = dict(self.env, DNS_HOST='*.cf.ff.cd', DNS_ALIAS_HOST='cf.ff.cd')
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, env, clear=True))
            stack.enter_context(patch.object(sys, 'argv', ['cf_isp_dns.py', 'apply']))
            stack.enter_context(patch.object(app, 'fetch', side_effect=[
                json.dumps(doc), '104.16.0.0/13\n']))
            stack.enter_context(patch.object(app, 'Huawei', side_effect=[first, second]))
            stack.enter_context(redirect_stdout(self.out))
            stack.enter_context(redirect_stderr(self.err))
            with self.assertRaises(TimeoutError):
                app.main()

        failed = [event for event in self.events() if event['event'] == 'sync_failed'][-1]
        self.assertEqual(failed['host'], 'cf.ff.cd')
        self.assertTrue(failed['write_started'])
        self.assertFalse(failed['dns_verified'])
        state = json.loads((Path(self.env['DNS_ALERT_STATE_DIR']) / 'alerts.json').read_text())
        self.assertIn('cf.ff.cd|write_uncertain', state['incidents'])

    def test_preflight_failure_does_not_leave_an_earlier_host_running(self):
        """All host reads and snapshot checks happen before any Reporter run starts."""
        from contextlib import ExitStack

        first = object.__new__(app.Huawei)
        first.dns, first.host, first.zone = sdk, '*.cf.ff.cd.', '0' * 32
        first.rows = [dict(row, name='*.cf.ff.cd.') for row in rows()]
        first.read = lambda: deepcopy(first.rows)
        first.client = Mock()
        second = object.__new__(app.Huawei)
        second.dns, second.host, second.zone = sdk, 'cf.ff.cd.', '0' * 32
        second.rows = []
        second.read = lambda: deepcopy(second.rows)
        second.client = Mock()
        doc = {'Cf': {'update_time': int(time.time()),
                      'result': {line: ['104.16.1.2'] for line in app.LINES}}}
        env = dict(self.env, DNS_HOST='*.cf.ff.cd', DNS_ALIAS_HOST='cf.ff.cd')
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, env, clear=True))
            stack.enter_context(patch.object(sys, 'argv', ['cf_isp_dns.py', 'apply']))
            stack.enter_context(patch.object(app, 'fetch', side_effect=[
                json.dumps(doc), '104.16.0.0/13\n']))
            stack.enter_context(patch.object(app, 'Huawei', side_effect=[first, second]))
            stack.enter_context(redirect_stdout(self.out))
            stack.enter_context(redirect_stderr(self.err))
            with self.assertRaises(app.SyncFailure):
                app.main()

        self.assertFalse(first.client.batch_update_record_set_with_line.called)
        self.assertFalse(first.client.create_record_set_with_line.called)
        state = json.loads((Path(env['DNS_ALERT_STATE_DIR']) / 'alerts.json').read_text())
        runs = list(state['runs'].values())
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]['host'], 'cf.ff.cd')
        self.assertEqual(runs[0]['status'], 'failed')
        self.assertEqual(runs[0]['stage'], 'record_validation')
        self.assertFalse(any(run['status'] == 'running' for run in runs))


if __name__ == '__main__':
    unittest.main()
