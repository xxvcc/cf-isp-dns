"""Offline notification tests: no Telegram or DNS requests are performed."""
from contextlib import redirect_stderr
from dataclasses import replace
import errno
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import cf_dns_alerts as alerts


class AlertTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='cf-dns-alert-test-')
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name) / 'state'
        self.env = {
            'TG_ENABLED': 'true', 'TG_BOT_TOKEN': '123456:ABCDEFGHIJKLMNOPQRSTUVWX',
            'TG_CHAT_ID': '123456789', 'DNS_HOST': 'edge.example.com',
            'DNS_ALERT_STATE_DIR': str(self.directory),
            'DNS_ALERT_RUNTIME_DIR': str(self.directory.parent / 'runtime'),
        }
        environment = patch.dict(os.environ, self.env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.clock = patch.object(alerts.time, 'time', return_value=1900000000).start()
        self.addCleanup(patch.stopall)
        self.sender = Mock(return_value=alerts.Delivery(True))

    def state(self):
        return json.loads((self.directory / 'alerts.json').read_text())

    def incident(self, category):
        return self.state()['incidents']['edge.example.com|' + category]

    def test_wildcard_host_is_preserved_in_alert_state(self):
        with patch.dict(os.environ, {'DNS_HOST': '*.cf.ff.cd'}):
            reporter = alerts.Reporter('apply')
            self.assertTrue(reporter.start())
            self.assertTrue(reporter.failure('network'))
        state = self.state()
        self.assertIn('*.cf.ff.cd', state['hosts'])

    def test_switching_host_starts_a_new_notification_identity(self):
        reporter = alerts.Reporter('apply')
        self.assertTrue(reporter.start())
        first_run = reporter.run_id
        self.assertTrue(reporter.set_host('cf.ff.cd.'))
        self.assertNotEqual(reporter.run_id, first_run)
        self.assertTrue(reporter.start())
        state = self.state()
        self.assertIn('edge.example.com', state['hosts'])
        self.assertIn('cf.ff.cd', state['hosts'])
        self.assertIn(reporter.run_id, state['runs'])
        self.assertEqual(state['runs'][reporter.run_id]['host'], 'cf.ff.cd')

    def test_switching_to_same_host_does_not_reset_run(self):
        reporter = alerts.Reporter('apply')
        self.assertTrue(reporter.start())
        first_run = reporter.run_id
        self.assertFalse(reporter.set_host('edge.example.com.'))
        self.assertEqual(reporter.run_id, first_run)

    def run_failure(self, category='network', phase=None):
        reporter = alerts.Reporter('apply')
        self.assertTrue(reporter.start())
        if phase:
            reporter.phase(phase, ['Dianxin'])
        self.assertTrue(reporter.failure(category))
        self.clock.return_value += 600
        return reporter

    def flush(self):
        return alerts.flush(now=self.clock.return_value, sender=self.sender)

    def test_threshold_survives_process_restart_and_recovers_once(self):
        self.run_failure()
        self.run_failure()
        self.flush()
        self.sender.assert_not_called()
        self.run_failure()
        self.flush()
        self.assertEqual(self.sender.call_count, 1)
        self.assertIn('累计出现：3 次', self.sender.call_args.args[1])
        self.run_failure()
        self.flush()
        self.assertEqual(self.sender.call_count, 1)
        recovered = alerts.Reporter('apply')
        recovered.start()
        recovered.phase('verified')
        recovered.success()
        self.flush()
        self.assertEqual(self.sender.call_count, 2)
        self.assertIn('告警恢复', self.sender.call_args.args[1])
        self.assertTrue(self.sender.call_args.kwargs['silent'])
        self.flush()
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.state()['hosts']['edge.example.com']['failed_runs'], 0)

    def test_healthy_no_change_updates_success_but_sends_nothing(self):
        reporter = alerts.Reporter('apply')
        reporter.start()
        reporter.phase('verified')
        reporter.success()
        self.flush()
        self.sender.assert_not_called()
        self.assertEqual(self.state()['hosts']['edge.example.com']['last_success'], self.clock.return_value)

    def test_unannounced_transient_failure_does_not_send_recovery(self):
        self.run_failure()
        reporter = alerts.Reporter('apply')
        reporter.start()
        reporter.success()
        self.flush()
        self.sender.assert_not_called()

    def test_critical_is_immediate_and_reminder_waits_six_hours(self):
        self.run_failure('write_uncertain', 'write')
        self.flush()
        self.assertEqual(self.sender.call_count, 1)
        self.assertIn('DNS 修改可能已发生', self.sender.call_args.args[1])
        self.assertIn('电信', self.sender.call_args.args[1])
        self.clock.return_value += 21599
        self.flush()
        self.assertEqual(self.sender.call_count, 1)
        self.clock.return_value += 1
        self.flush()
        self.assertEqual(self.sender.call_count, 2)

    def test_failed_delivery_remains_pending_and_honors_backoff(self):
        self.run_failure('auth')
        self.sender.return_value = alerts.Delivery(False, 120)
        with redirect_stderr(io.StringIO()):
            self.assertFalse(self.flush())
        pending = self.incident('auth')['pending']
        self.assertFalse(self.incident('auth')['ever_notified'])
        self.assertEqual(pending['due'], self.clock.return_value + 120)
        self.flush()
        self.assertEqual(self.sender.call_count, 1)
        self.clock.return_value += 120
        self.sender.return_value = alerts.Delivery(True)
        self.flush()
        self.assertEqual(self.sender.call_count, 2)
        self.assertTrue(self.incident('auth')['ever_notified'])
        self.assertIsNone(self.incident('auth')['pending'])

    def test_failure_recovered_before_delivery_keeps_truthful_history_and_retry(self):
        self.run_failure('auth')
        self.sender.return_value = alerts.Delivery(False, 120)
        with redirect_stderr(io.StringIO()):
            self.flush()
        due = self.incident('auth')['pending']['due']
        reporter = alerts.Reporter('apply')
        reporter.start()
        reporter.success()
        self.assertEqual(self.incident('auth')['pending']['due'], due)
        self.assertEqual(self.incident('auth')['pending']['attempts'], 1)
        self.flush()
        self.assertEqual(self.sender.call_count, 1)
        self.clock.return_value = due
        self.sender.return_value = alerts.Delivery(True)
        self.flush()
        self.assertEqual(self.sender.call_count, 2)
        self.assertIn('故障已恢复（补发）', self.sender.call_args.args[1])
        self.assertNotIn('🚨', self.sender.call_args.args[1])
        self.assertIsNone(self.incident('auth')['pending'])
        self.flush()
        self.assertEqual(self.sender.call_count, 2)

    def test_recovery_during_network_delivery_is_not_lost(self):
        self.run_failure('auth')

        def recover(config, message, silent=False):
            if not silent:
                reporter = alerts.Reporter('apply')
                reporter.start()
                reporter.success()
            return alerts.Delivery(True)

        self.sender.side_effect = recover
        self.flush()
        self.assertEqual(self.sender.call_count, 2)
        self.assertTrue(self.sender.call_args.kwargs['silent'])

    def test_noop_success_cannot_claim_unchecked_storage_recovery(self):
        self.run_failure('storage', 'verified')
        self.flush()
        self.assertIn('DNS 已回读确认', self.sender.call_args.args[1])
        reporter = alerts.Reporter('apply')
        reporter.start()
        reporter.success()
        self.flush()
        self.assertTrue(self.incident('storage')['active'])
        self.assertEqual(self.sender.call_count, 1)
        reporter = alerts.Reporter('apply')
        reporter.start()
        reporter.success(checked={'storage'})
        self.flush()
        self.assertFalse(self.incident('storage')['active'])
        self.assertEqual(self.sender.call_count, 2)

    def test_success_resets_streak_across_different_incidents(self):
        self.run_failure()
        self.run_failure()
        reporter = alerts.Reporter('apply')
        reporter.start()
        reporter.success()
        self.run_failure()
        self.flush()
        self.sender.assert_not_called()

    def test_service_fallback_is_idempotent_and_does_not_count_app_failure_twice(self):
        invocation = 'a' * 32
        with patch.dict(os.environ, {'INVOCATION_ID': invocation}):
            self.run_failure('network')
        alerts.service_failure(invocation=invocation)
        alerts.service_failure(invocation=invocation)
        self.assertEqual(self.incident('network')['count'], 1)
        self.assertNotIn('edge.example.com|service', self.state()['incidents'])

    def test_service_fallback_recovers_phase_after_process_was_killed(self):
        invocation = 'b' * 32
        with patch.dict(os.environ, {'INVOCATION_ID': invocation}):
            reporter = alerts.Reporter('apply')
            reporter.start()
            reporter.phase('write', ['Liantong'])
        alerts.service_failure(invocation=invocation)
        alerts.service_failure(invocation=invocation)
        self.assertEqual(self.incident('write_uncertain')['count'], 1)
        self.flush()
        self.assertIn('联通', self.sender.call_args.args[1])
        self.assertIn('严重', self.sender.call_args.args[1])

    def test_startup_failure_without_app_run_is_deduplicated(self):
        alerts.service_failure(invocation='c' * 32)
        alerts.service_failure(invocation='c' * 32)
        self.assertEqual(self.incident('service')['count'], 1)
        self.flush()
        self.assertEqual(self.sender.call_count, 1)
        self.assertIn('最终状态需要核实', self.sender.call_args.args[1])
        self.assertNotIn('尚未提交', self.sender.call_args.args[1])

    def test_missed_write_phase_is_merged_into_terminal_failure(self):
        reporter = alerts.Reporter('apply')
        reporter.start()
        with patch.object(alerts, 'transaction', side_effect=BlockingIOError), redirect_stderr(io.StringIO()):
            self.assertFalse(reporter.phase('write', ['Dianxin']))
        self.assertTrue(reporter.failure('write_uncertain'))
        incident = self.incident('write_uncertain')
        self.assertTrue(incident['write_started'])
        self.assertEqual(incident['stage'], 'write')
        self.assertEqual(incident['lines'], ['Dianxin'])
        self.flush()
        self.assertNotIn('尚未提交', self.sender.call_args.args[1])

    def test_missed_start_is_recovered_by_later_phase_heartbeat(self):
        alerts.watchdog()
        self.clock.return_value += 1801
        reporter = alerts.Reporter('apply')
        with patch.object(alerts, 'transaction', side_effect=BlockingIOError), redirect_stderr(io.StringIO()):
            self.assertFalse(reporter.start())
        self.assertTrue(reporter.phase('cloud_read'))
        alerts.watchdog()
        self.assertNotIn('edge.example.com|heartbeat', self.state()['incidents'])

    def test_write_uncertain_without_marker_never_claims_no_write(self):
        self.run_failure('write_uncertain')
        self.flush()
        self.assertIn('DNS 修改可能已发生', self.sender.call_args.args[1])
        self.assertNotIn('尚未提交', self.sender.call_args.args[1])

    def test_verified_killed_run_reports_storage_not_uncertain_dns(self):
        invocation = 'd' * 32
        with patch.dict(os.environ, {'INVOCATION_ID': invocation}):
            reporter = alerts.Reporter('apply')
            reporter.start()
            reporter.phase('write')
            reporter.phase('verified')
        alerts.service_failure(invocation=invocation)
        self.flush()
        self.assertIn('DNS 已回读确认', self.sender.call_args.args[1])
        self.assertNotIn('edge.example.com|write_uncertain', self.state()['incidents'])

    def test_watchdog_has_initial_grace_and_running_again_resolves_heartbeat(self):
        alerts.watchdog()
        self.flush()
        self.sender.assert_not_called()
        self.clock.return_value += 1801
        alerts.watchdog()
        self.flush()
        self.assertEqual(self.sender.call_count, 1)
        alerts.watchdog()
        self.flush()
        self.assertEqual(self.sender.call_count, 1)
        reporter = alerts.Reporter('apply')
        reporter.start()
        self.flush()
        self.assertEqual(self.sender.call_count, 2)

    def test_scheduled_failures_are_heartbeat_even_without_success(self):
        self.run_failure('network')
        alerts.watchdog()
        self.assertNotIn('edge.example.com|heartbeat', self.state()['incidents'])

    def test_recording_never_sends_network_and_ignores_readonly_modes(self):
        with patch.object(alerts, 'send_message') as network:
            self.run_failure('auth')
            network.assert_not_called()
        before = (self.directory / 'alerts.json').read_bytes()
        for mode in ('feed', 'plan'):
            reporter = alerts.Reporter(mode)
            reporter.start()
            reporter.failure('auth')
        self.assertEqual(before, (self.directory / 'alerts.json').read_bytes())

    def test_disabled_is_noop_and_no_state_directory_created(self):
        with patch.dict(os.environ, {'TG_ENABLED': 'false'}):
            reporter = alerts.Reporter('apply')
            reporter.start()
            reporter.failure('auth')
            self.flush()
        self.assertFalse(self.directory.exists())

    def test_private_files_bounded_run_history_and_no_secret_persistence(self):
        for _ in range(40):
            self.run_failure('network')
        self.assertEqual(len(self.state()['runs']), alerts.MAX_RUNS)
        for path in self.directory.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertNotIn(self.env['TG_BOT_TOKEN'], path.read_text())
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertNotIn(self.env['TG_CHAT_ID'], (self.directory / 'alerts.json').read_text())

    def test_insecure_directory_failure_is_best_effort_and_sanitized(self):
        self.directory.mkdir(mode=0o755)
        self.directory.chmod(0o755)
        output = io.StringIO()
        with redirect_stderr(output):
            reporter = alerts.Reporter('apply')
            self.assertFalse(reporter.start())
            self.assertFalse(reporter.failure('auth'))
        self.assertIn('DNS execution continues', output.getvalue())
        self.assertNotIn(self.env['TG_BOT_TOKEN'], output.getvalue())

    def test_symlink_and_hardlink_state_rejected_without_touching_target(self):
        self.directory.mkdir(mode=0o700)
        target = self.directory.parent / 'private.txt'
        target.write_text('do not alter')
        target.chmod(0o600)
        path = self.directory / 'alerts.json'
        for link in ('symlink', 'hardlink'):
            if link == 'symlink':
                path.symlink_to(target)
            else:
                os.link(target, path)
            with redirect_stderr(io.StringIO()):
                self.assertFalse(alerts.Reporter('apply').start())
            self.assertEqual(target.read_text(), 'do not alter')
            path.unlink()

    def test_malicious_text_is_not_copied_into_messages(self):
        with patch.dict(os.environ, {'DNS_HOST': 'secret\n' + self.env['TG_BOT_TOKEN']}):
            reporter = alerts.Reporter('apply')
            reporter.start()
            reporter.phase(self.env['TG_BOT_TOKEN'], [self.env['TG_BOT_TOKEN']])
            reporter.failure(self.env['TG_BOT_TOKEN'])
            self.flush()
        message = self.sender.call_args.args[1]
        self.assertNotIn(self.env['TG_BOT_TOKEN'], message)
        self.assertIn('未配置有效域名', message)

    def test_transport_targets_only_telegram_and_preserves_thread_setting(self):
        config = replace(alerts.Config.from_env(), thread_id=123)
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok":true,"result":{"message_id":1}}'
        response.headers = {}
        opener = Mock()
        opener.open.return_value = response
        with patch.object(alerts, 'build_opener', return_value=opener) as builder:
            result = alerts.send_message(config, 'test', silent=True)
        self.assertTrue(result.ok)
        self.assertIsInstance(builder.call_args.args[0], alerts.NoRedirect)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, 'https://api.telegram.org/bot' + config.token + '/sendMessage')
        payload = json.loads(request.data)
        self.assertEqual(payload['message_thread_id'], 123)
        self.assertTrue(payload['disable_notification'])
        self.assertEqual(opener.open.call_args.kwargs['timeout'], 5)

    def test_transport_requires_api_ok_and_never_prints_exception_url(self):
        config = alerts.Config.from_env()
        output = io.StringIO()
        with patch.object(alerts, 'build_opener') as builder, redirect_stderr(output):
            builder.return_value.open.side_effect = URLError('https://api.telegram.org/bot' + config.token)
            self.assertFalse(alerts.send_message(config, 'test').ok)
        self.assertNotIn(config.token, output.getvalue())
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok":false,"description":"secret"}'
        response.headers = {}
        with patch.object(alerts, 'build_opener') as builder:
            builder.return_value.open.return_value = response
            self.assertFalse(alerts.send_message(config, 'test').ok)

    def test_transport_rate_limit_is_honored_and_redirects_refused(self):
        config = alerts.Config.from_env()
        error = HTTPError('https://api.telegram.org/secret', 429, 'rate limit', {},
                          io.BytesIO(b'{"ok":false,"parameters":{"retry_after":321}}'))
        with patch.object(alerts, 'build_opener') as builder:
            builder.return_value.open.side_effect = error
            result = alerts.send_message(config, 'test')
        self.assertEqual(result, alerts.Delivery(False, 321))
        with self.assertRaises(alerts.AlertError):
            alerts.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://other.invalid/')

    def test_non_json_rate_limit_response_still_honors_header(self):
        error = HTTPError('https://api.telegram.org/secret', 429, 'rate limit',
                          {'Retry-After': '600'}, io.BytesIO(b'upstream rate limited'))
        with patch.object(alerts, 'build_opener') as builder:
            builder.return_value.open.side_effect = error
            result = alerts.send_message(alerts.Config.from_env(), 'test')
        self.assertEqual(result, alerts.Delivery(False, 600))

    def test_max_three_deliveries_per_worker_execution(self):
        for category in ('auth', 'storage', 'records', 'source_invalid'):
            self.run_failure(category)
        self.flush()
        self.assertEqual(self.sender.call_count, 3)
        self.flush()
        self.assertEqual(self.sender.call_count, 4)

    def test_disk_full_still_notifies_via_runtime_and_recovers_once(self):
        config = alerts.Config.from_env()
        original_save = alerts.save_state
        output = io.StringIO()

        def disk_full(fd, state):
            if Path(os.readlink(f'/proc/self/fd/{fd}')) == self.directory:
                raise OSError(errno.ENOSPC, 'FAKE_PRIVATE_STORAGE_DETAILS')
            return original_save(fd, state)

        with patch.object(alerts, 'save_state', side_effect=disk_full), redirect_stderr(output):
            self.assertFalse(alerts.run_worker('watchdog', config, sender=self.sender))
            self.assertFalse(alerts.run_worker('service-failure', config, sender=self.sender))
        self.assertEqual(self.sender.call_count, 1)
        message = self.sender.call_args.args[1]
        self.assertIn('告警状态无法读写', message)
        self.assertIn('不能据此确认 DNS', message)
        self.assertNotIn('尚未提交', message)
        self.assertNotIn('FAKE_PRIVATE_STORAGE_DETAILS', output.getvalue() + message)
        self.assertNotIn(config.token, output.getvalue() + message)
        state = json.loads((config.runtime_directory / 'alerts.json').read_text())
        self.assertEqual(state['incidents'][config.host + '|alert_storage']['count'], 1)
        self.assertTrue(alerts.run_worker('watchdog', config, sender=self.sender))
        self.assertEqual(self.sender.call_count, 2)
        self.assertIn('告警恢复', self.sender.call_args.args[1])
        self.assertTrue(self.sender.call_args.kwargs['silent'])
        alerts.run_worker('watchdog', config, sender=self.sender)
        self.assertEqual(self.sender.call_count, 2)

    def test_corrupt_primary_state_uses_independent_runtime_notification(self):
        self.directory.mkdir(mode=0o700)
        path = self.directory / 'alerts.json'
        path.write_text('{broken JSON contains FAKE_PRIVATE_DETAILS')
        path.chmod(0o600)
        with redirect_stderr(io.StringIO()):
            self.assertFalse(alerts.run_worker('flush', alerts.Config.from_env(), sender=self.sender))
        self.assertEqual(self.sender.call_count, 1)
        self.assertNotIn('FAKE_PRIVATE_DETAILS', self.sender.call_args.args[1])
        self.assertIn('告警状态无法读写', self.sender.call_args.args[1])
        self.assertEqual(path.read_text(), '{broken JSON contains FAKE_PRIVATE_DETAILS')

    def test_telegram_failure_does_not_activate_storage_emergency(self):
        self.run_failure('auth')
        config = alerts.Config.from_env()
        self.sender.return_value = alerts.Delivery(False, 120)
        with redirect_stderr(io.StringIO()):
            self.assertFalse(alerts.run_worker('flush', config, sender=self.sender))
        self.assertFalse(config.runtime_directory.exists())
        self.assertTrue(self.incident('auth')['pending'])

    def test_primary_and_emergency_share_one_delivery_budget(self):
        config = alerts.Config.from_env()
        alerts.emergency_storage(config, True, sender=self.sender)
        self.sender.reset_mock()
        for category in ('auth', 'records', 'source_invalid'):
            self.run_failure(category)
        self.assertTrue(alerts.run_worker('flush', config, sender=self.sender))
        self.assertEqual(self.sender.call_count, alerts.MAX_DELIVERIES)
        state = json.loads((config.runtime_directory / 'alerts.json').read_text())
        self.assertEqual(state['incidents'][config.host + '|alert_storage']['pending']['kind'], 'recovery')
        self.assertTrue(alerts.run_worker('flush', config, sender=self.sender))
        self.assertEqual(self.sender.call_count, alerts.MAX_DELIVERIES + 1)

    def test_both_storage_locations_failing_stops_without_recursion_or_secrets(self):
        output = io.StringIO()
        with patch.object(alerts, 'save_state', side_effect=OSError(errno.ENOSPC, self.env['TG_BOT_TOKEN'])), \
                redirect_stderr(output):
            self.assertFalse(alerts.run_worker('watchdog', alerts.Config.from_env(), sender=self.sender))
        self.sender.assert_not_called()
        self.assertIn('Emergency notification state is unavailable', output.getvalue())
        self.assertNotIn(self.env['TG_BOT_TOKEN'], output.getvalue())


if __name__ == '__main__':
    unittest.main()
