"""Offline notification log semantics and credential-redaction checks."""
from contextlib import redirect_stderr
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import cf_dns_alerts as alerts


class NotificationLoggingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='cf-dns-notify-log-test-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {
            'TG_ENABLED': 'true', 'TG_BOT_TOKEN': '123456:ABCDEFGHIJKLMNOPQRSTUVWX',
            'TG_CHAT_ID': '123456789', 'DNS_HOST': 'edge.example.com',
            'DNS_ALERT_STATE_DIR': str(self.root / 'state'),
            'DNS_ALERT_RUNTIME_DIR': str(self.root / 'runtime'),
            'DNS_LOG_DIR': str(self.root / 'logs'),
        }
        (self.root / 'logs').mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.clock = self.enterContext(patch.object(alerts.time, 'time', return_value=1900000000))
        self.stderr = io.StringIO()
        self.enterContext(redirect_stderr(self.stderr))
        self.sender = Mock(return_value=alerts.Delivery(True))

    def logs(self):
        return [json.loads(line) for line in self.stderr.getvalue().splitlines()
                if line.startswith('{')]

    def events(self, name):
        return [event for event in self.logs() if event['event'] == name]

    def state(self):
        return json.loads((self.root / 'state' / 'alerts.json').read_text())

    def failure(self, category='auth'):
        reporter = alerts.Reporter('apply')
        self.assertTrue(reporter.start())
        self.assertTrue(reporter.failure(category))
        return reporter

    def test_queue_is_logged_only_after_successful_save(self):
        reporter = alerts.Reporter('apply')
        self.assertTrue(reporter.start())
        with patch.object(alerts, 'save_state', side_effect=alerts.StateError('safe fixed text')):
            self.assertFalse(reporter.failure('auth'))
        self.assertEqual(self.events('alert_queued'), [])
        self.assertEqual(self.state()['incidents'], {})
        self.assertTrue(reporter.failure('auth'))
        queued = self.events('alert_queued')
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]['source_run_id'], reporter.run_id)
        self.assertEqual(queued[0]['run_id'], reporter.run_id)

    def test_delivery_references_survive_restart_and_later_failures(self):
        first = self.failure()
        queued = self.events('alert_queued')[0]
        self.failure()
        self.assertTrue(alerts.flush(sender=self.sender))
        accepted = self.events('telegram_accepted')[0]
        for key in ('source_run_id', 'incident_id', 'event_id'):
            self.assertEqual(accepted[key], queued[key])
        self.assertNotEqual(accepted['run_id'], first.run_id)
        text = self.sender.call_args.args[1]
        self.assertIn('运行编号：' + first.run_id[:12], text)
        self.assertIn('故障编号：' + accepted['incident_id'][:12], text)

    def test_accepted_is_logged_even_if_result_cannot_be_persisted(self):
        self.failure()
        save = alerts.save_state
        calls = 0

        def fail_after_network(fd, state):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise alerts.StateError('safe fixed text')
            save(fd, state)

        with patch.object(alerts, 'save_state', side_effect=fail_after_network):
            with self.assertRaises(alerts.StateError):
                alerts.flush(sender=self.sender)
        self.assertEqual(len(self.events('telegram_accepted')), 1)
        self.assertIsNotNone(self.state()['incidents']['edge.example.com|auth']['pending'])
        self.assertEqual(self.events('telegram_retry_scheduled'), [])

    def test_retry_log_describes_committed_schedule(self):
        self.failure()
        self.sender.return_value = alerts.Delivery(False, 321, 'rate_limited', 429)
        self.assertFalse(alerts.flush(sender=self.sender))
        failure = self.events('telegram_delivery_failed')[0]
        scheduled = self.events('telegram_retry_scheduled')[0]
        pending = self.state()['incidents']['edge.example.com|auth']['pending']
        self.assertEqual(failure['reason'], 'rate_limited')
        self.assertEqual(failure['http_status'], 429)
        self.assertEqual(failure['retry_after'], 321)
        self.assertEqual(scheduled['next_retry_at'], pending['due'])
        self.assertEqual(scheduled['attempt'], pending['attempts'])
        self.assertEqual(self.events('telegram_accepted'), [])

    def test_retry_is_not_logged_when_schedule_save_fails(self):
        self.failure()
        self.sender.return_value = alerts.Delivery(False, 120)
        save = alerts.save_state
        calls = 0

        def fail_after_network(fd, state):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise alerts.StateError('safe fixed text')
            save(fd, state)

        with patch.object(alerts, 'save_state', side_effect=fail_after_network):
            with self.assertRaises(alerts.StateError):
                alerts.flush(sender=self.sender)
        self.assertEqual(len(self.events('telegram_delivery_failed')), 1)
        self.assertEqual(self.events('telegram_retry_scheduled'), [])
        self.assertEqual(self.state()['incidents']['edge.example.com|auth']['pending']['attempts'], 0)

    def test_legacy_state_delivers_without_fabricated_source_reference(self):
        self.failure()
        config = alerts.Config.from_env()
        with alerts.transaction(config) as state:
            for run in state['runs'].values():
                run.pop('source_run_id', None)
            incident = state['incidents']['edge.example.com|auth']
            incident.pop('source_run_id', None)
            incident['pending'].pop('source_run_id', None)
        self.assertTrue(alerts.flush(sender=self.sender))
        self.assertNotIn('source_run_id', self.events('telegram_accepted')[0])
        self.assertNotIn('运行编号：', self.sender.call_args.args[1])

    def test_idle_worker_and_below_threshold_recovery_emit_no_info(self):
        config = alerts.Config.from_env()
        self.assertTrue(alerts.run_worker('watchdog', config, sender=self.sender))
        self.failure('network')
        reporter = alerts.Reporter('apply')
        reporter.start()
        reporter.success()
        self.assertTrue(alerts.run_worker('watchdog', config, sender=self.sender))
        self.assertEqual(self.logs(), [])
        self.sender.assert_not_called()
        self.assertFalse((self.root / 'logs' / 'notify.log').exists())

    def test_logging_failures_never_change_delivery_or_local_recording(self):
        with patch.object(alerts.AppLogger, 'event', side_effect=RuntimeError('broken logger')):
            self.failure()
            self.assertTrue(alerts.flush(sender=self.sender))
        incident = self.state()['incidents']['edge.example.com|auth']
        self.assertIsNone(incident['pending'])
        self.assertTrue(incident['ever_notified'])
        self.assertEqual(self.sender.call_count, 1)

    def test_logger_construction_failure_does_not_prevent_delivery(self):
        with patch.object(alerts, 'AppLogger', side_effect=RuntimeError('broken logger')):
            self.failure()
            self.assertTrue(alerts.flush(sender=self.sender))
        self.assertEqual(self.sender.call_count, 1)

    def test_heartbeat_and_storage_transitions_are_logged_once(self):
        config = alerts.Config.from_env()
        alerts.watchdog(config)
        self.clock.return_value += config.heartbeat + 1
        alerts.watchdog(config)
        alerts.watchdog(config)
        self.assertEqual(len(self.events('heartbeat_missing')), 1)
        alerts.emergency_storage(config, True, sender=self.sender)
        alerts.emergency_storage(config, True, sender=self.sender)
        alerts.emergency_storage(config, False, sender=self.sender)
        self.assertEqual(len(self.events('notification_storage_failed')), 1)
        self.assertEqual(len(self.events('notification_storage_recovered')), 1)

    def test_http_failure_logs_safe_metadata_without_credentials_or_response(self):
        self.failure()
        config = alerts.Config.from_env()
        secret_text = 'SECRET_RESPONSE_VALUE'
        url = 'https://api.telegram.org/bot' + config.token + '/sendMessage'
        error = HTTPError(url, 429, secret_text, {}, io.BytesIO(json.dumps({
            'ok': False, 'description': secret_text, 'parameters': {'retry_after': 73},
        }).encode()))
        with patch.object(alerts, 'build_opener') as opener:
            opener.return_value.open.side_effect = error
            self.assertFalse(alerts.flush(config))
        failure = self.events('telegram_delivery_failed')[0]
        self.assertEqual((failure['reason'], failure['http_status'], failure['retry_after']),
                         ('rate_limited', 429, 73))
        output = self.stderr.getvalue() + (self.root / 'logs' / 'notify.log').read_text()
        for secret in (config.token, config.chat_id, secret_text, url):
            self.assertNotIn(secret, output)
        self.assertEqual(self.events('telegram_accepted'), [])

    def test_invalid_and_unsuccessful_api_responses_are_never_accepted(self):
        config = alerts.Config.from_env()
        for raw, reason in [(b'{broken', 'invalid_response'),
                            (b'[]', 'invalid_response'),
                            (b'{"ok":false}', 'api_rejected'),
                            (b'{"ok":"true"}', 'api_rejected'),
                            (b'x' * 16385, 'body_too_large')]:
            with self.subTest(reason=reason, size=len(raw)):
                with patch.object(alerts, 'build_opener') as opener:
                    response = opener.return_value.open.return_value.__enter__.return_value
                    response.read.return_value = raw
                    response.headers = {}
                    response.status = 200
                    result = alerts.send_message(config, 'test')
                self.assertFalse(result.ok)
                self.assertEqual(result.reason, reason)
                self.assertEqual(result.http_status, 200)

    def test_only_positive_api_acknowledgement_is_accepted(self):
        self.failure()
        with patch.object(alerts, 'build_opener') as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"ok":true,"result":{"message_id":123}}'
            response.headers = {}
            response.status = 200
            self.assertTrue(alerts.flush())
        accepted = self.events('telegram_accepted')
        self.assertEqual(len(accepted), 1)
        self.assertEqual((accepted[0]['reason'], accepted[0]['http_status']), ('accepted', 200))
        self.assertNotIn('message_id', accepted[0])
        self.assertEqual(self.events('telegram_delivery_failed'), [])

    def test_transport_reasons_are_safe(self):
        config = alerts.Config.from_env()
        for error, reason in [(TimeoutError('PRIVATE'), 'timeout'),
                              (URLError(TimeoutError('PRIVATE')), 'timeout'),
                              (ssl.SSLError('PRIVATE'), 'tls_error'),
                              (URLError(ssl.SSLError('PRIVATE')), 'tls_error'),
                              (URLError('PRIVATE'), 'network_error'),
                              (alerts.RedirectRefused('PRIVATE'), 'redirect_refused')]:
            with self.subTest(reason=reason):
                with patch.object(alerts, 'build_opener') as opener:
                    opener.return_value.open.side_effect = error
                    result = alerts.send_message(config, 'test')
                self.assertEqual(result.reason, reason)
                self.assertFalse(result.ok)
        self.assertEqual(alerts.send_message(replace(config, token=''), 'test').reason,
                         'configuration')

    def test_historical_host_is_used_in_delivery_log(self):
        self.failure()
        with patch.dict(os.environ, {'DNS_HOST': 'new.example.com'}):
            self.assertTrue(alerts.flush(sender=self.sender))
        self.assertEqual(self.events('telegram_accepted')[0]['host'], 'edge.example.com')


if __name__ == '__main__':
    unittest.main()
