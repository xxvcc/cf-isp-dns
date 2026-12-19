"""Durable Telegram incident notifications, isolated from DNS writes.

The synchronizer only records local events. A separate systemd worker performs
network delivery, so Telegram outages never delay DNS API calls.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone, timedelta
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import signal
import ssl
import stat
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cf_dns_logging import AppLogger, safe_error_fields


DEFAULT_STATE_DIR = '/var/lib/cf-isp-dns-alerts'
DEFAULT_RUNTIME_DIR = '/run/cf-isp-dns-alerts'
MAX_STATE_BYTES = 512 * 1024
MAX_RUNS = 32
MAX_HOSTS = 8
MAX_DELIVERIES = 3
HTTP_TIMEOUT = 5
BEIJING = timezone(timedelta(hours=8))
LINES = {'default_view': '默认', 'Dianxin': '电信', 'Liantong': '联通', 'Yidong': '移动'}
STAGES = {
    'startup', 'config', 'source_fetch', 'source_validate', 'ranges_fetch',
    'cloud_read', 'record_validation', 'snapshot_before', 'cloud_recheck',
    'write', 'readback', 'verified', 'snapshot_confirm', 'finished', 'state_lock',
    'processing', 'configured', 'source_valid', 'source_parse', 'ranges_parse',
    'cloud_client', 'lock', 'snapshot_check', 'snapshot_ready',
}
# Fixed text is deliberate: upstream errors can contain credentials or URLs.
CATEGORIES = {
    'write_uncertain': ('严重', 'DNS 更新请求可能已提交，但最终结果尚未确认',
                        '核对华为 DNS 当前记录与恢复快照；不要假定旧解析仍完整保留。'),
    'auth': ('重要', '华为认证或权限检查失败', '检查华为凭证、DNS 权限、区域与服务器时间。'),
    'config': ('重要', '运行配置缺失或无效', '检查本地配置与服务环境，切勿在消息中发送凭证。'),
    'records': ('重要', '托管解析缺失、冲突或状态异常', '检查默认、电信、联通、移动四组记录。'),
    'storage': ('重要', '状态目录或恢复快照无法正常使用', '检查磁盘空间、目录权限与未确认快照配额。'),
    'alert_storage': ('重要', '告警状态无法读写，正常故障通知可能受影响',
                      '检查磁盘空间、告警状态目录权限与文件完整性，并核对 DNS 当前状态。'),
    'source_invalid': ('重要', '上游数据未通过地址或分组校验', '检查数据源；异常数据已被拒绝使用。'),
    'source_stale': ('重要', '上游数据已过期或时间异常', '检查数据源更新时间与服务器时间。'),
    'network': ('重要', '连续多轮未能完成网络请求或同步', '检查上游与华为 API 的连通性、限流及服务状态。'),
    'concurrent': ('重要', '连续出现锁冲突或其他写入者修改记录', '检查手动任务、定时器和其他 DNS 写入程序。'),
    'internal': ('重要', '同步程序发生未分类错误', '检查本机服务日志与运行环境。'),
    'service': ('重要', '同步服务启动失败或异常终止', '检查 systemd 服务状态、Python 环境和本地配置。'),
    'heartbeat': ('重要', '长时间没有同步任务运行心跳', '检查同步定时器和服务；本机监控不能检测整台服务器离线。'),
}
DELAYED = {'network', 'concurrent'}


class AlertError(Exception):
    """Safe, fixed error text suitable for local logs."""


class StateError(AlertError):
    """A local notification-state operation failed; never carries raw errors."""


class RedirectRefused(AlertError):
    pass


class WorkerDeadline(BaseException):
    pass


def warning(message):
    print('Alert: ' + message, file=sys.stderr)


def _new_logger(mode, run_id=None):
    try:
        return AppLogger('notify', mode=mode, run_id=run_id)
    except Exception:
        return None


def _log_event(logger, level, event, **fields):
    # Logging must never change DNS execution, state commits or delivery results.
    try:
        if logger is not None:
            logger.event(level, event, **fields)
    except Exception:
        pass


def _valid_id(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-fA-F]{32}', value) is not None


def _incident_fields(incident, pending=None):
    pending = pending or {}
    fields = {
        'host': safe_host(incident.get('host', '')),
        'category': incident.get('category'),
        'incident_id': incident.get('generation'),
        'stage': incident.get('stage', 'startup'),
        'lines': incident.get('lines', []),
        'write_started': bool(incident.get('write_started')),
        'dns_verified': bool(incident.get('dns_verified')),
        'consecutive_failures': incident.get('failed_runs', 0),
    }
    source = pending.get('source_run_id') or incident.get('source_run_id')
    if _valid_id(source):
        fields['source_run_id'] = source
    if pending:
        fields.update(event_id=pending.get('id'), event_kind=pending.get('kind'))
    return fields


def _incident_snapshot(state):
    return {key: (value.get('generation'), value.get('active'),
                  (value['pending'].get('id'), value['pending'].get('kind'))
                  if value.get('pending') else None)
            for key, value in state['incidents'].items()}


def _log_transitions(logger, before, state):
    for key, incident in state['incidents'].items():
        old_generation, old_active, old_pending = before.get(key, (None, False, None))
        pending = incident.get('pending')
        current_pending = (pending.get('id'), pending.get('kind')) if pending else None
        newly_active = incident.get('active') and (
            not old_active or old_generation != incident.get('generation'))
        resolved = old_active and not incident.get('active')
        fields = _incident_fields(incident, pending)
        if newly_active and incident['category'] == 'heartbeat':
            _log_event(logger, 'WARNING', 'heartbeat_missing', **fields)
        if incident['category'] == 'alert_storage':
            if newly_active:
                _log_event(logger, 'ERROR', 'notification_storage_failed', **fields)
            elif resolved:
                _log_event(logger, 'INFO', 'notification_storage_recovered', **fields)
        if resolved and (pending or incident.get('ever_notified')):
            _log_event(logger, 'INFO', 'alert_resolved', **fields)
        if current_pending and current_pending != old_pending:
            _log_event(logger, 'INFO', 'alert_queued', **fields)


def enabled(value):
    return str(value).strip().lower() in {'1', 'true', 'yes', 'on'}


def safe_host(value):
    name = str(value).lower().rstrip('.')
    labels = name.split('.')
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    wildcard = labels[0] == '*'
    valid = (wildcard and len(labels) >= 3 and all(re.fullmatch(label, part) for part in labels[1:]))
    valid = valid or (not wildcard and len(labels) >= 2 and all(re.fullmatch(label, part) for part in labels))
    if len(name) <= 253 and valid:
        return name
    return '未配置有效域名'


def integer_env(name, default, minimum, maximum):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        raise AlertError('Invalid notification numeric configuration') from None
    if not minimum <= value <= maximum:
        raise AlertError('Notification numeric configuration is outside its allowed range')
    return value


@dataclass(frozen=True)
class Config:
    enabled: bool
    directory: Path
    host: str
    token: str = field(default='', repr=False)
    chat_id: str = field(default='', repr=False)
    thread_id: int | None = field(default=None, repr=False)
    threshold: int = 3
    reminder: int = 21600
    heartbeat: int = 1800
    runtime_directory: Path = Path(DEFAULT_RUNTIME_DIR)

    @classmethod
    def from_env(cls):
        thread = os.getenv('TG_MESSAGE_THREAD_ID', '').strip()
        if thread and (not thread.isdigit() or not 1 <= int(thread) <= 2**53):
            raise AlertError('Invalid Telegram thread configuration')
        return cls(
            enabled=enabled(os.getenv('TG_ENABLED', 'false')),
            directory=Path(os.getenv('DNS_ALERT_STATE_DIR', DEFAULT_STATE_DIR)),
            host=safe_host(os.getenv('DNS_HOST', '')),
            token=os.getenv('TG_BOT_TOKEN', '').strip(),
            chat_id=os.getenv('TG_CHAT_ID', '').strip(),
            thread_id=int(thread) if thread else None,
            threshold=integer_env('TG_FAILURE_THRESHOLD', 3, 1, 100),
            reminder=integer_env('TG_REMINDER_SECONDS', 21600, 60, 604800),
            heartbeat=integer_env('TG_HEARTBEAT_SECONDS', 1800, 60, 604800),
            runtime_directory=Path(os.getenv('DNS_ALERT_RUNTIME_DIR', DEFAULT_RUNTIME_DIR)),
        )

    def validate_delivery(self):
        if not re.fullmatch(r'[0-9]{5,20}:[A-Za-z0-9_-]{20,150}', self.token):
            raise AlertError('Telegram bot token is missing or invalid')
        if not re.fullmatch(r'-?[0-9]{1,20}', self.chat_id):
            raise AlertError('Telegram chat ID is missing or invalid')


def _private_regular(fd):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
            stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid()):
        raise StateError('Notification state must use owned private regular files')


@contextmanager
def directory_fd(config):
    path = config.directory
    if not path.is_absolute() or str(path) == '/':
        raise StateError('Notification state directory must be an absolute private path')
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        # systemd DynamicUser StateDirectory is intentionally reached by a symlink.
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid():
                raise StateError('Notification state directory must be owned and mode 0700')
            yield fd
        finally:
            os.close(fd)
    except BlockingIOError:
        raise
    except OSError:
        raise StateError('Notification state filesystem access failed') from None


@contextmanager
def file_lock(fd, name, nonblocking=False):
    handle = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                     0o600, dir_fd=fd)
    try:
        _private_regular(handle)
        fcntl.flock(handle, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield
    finally:
        os.close(handle)


def initial_state(now):
    return {'version': 1, 'created': now, 'hosts': {}, 'runs': {}, 'incidents': {}}


def validate_state(state):
    if (not isinstance(state, dict) or state.get('version') != 1 or
            not isinstance(state.get('created'), (int, float)) or
            any(not isinstance(state.get(key), dict) for key in ('hosts', 'runs', 'incidents')) or
            len(state['hosts']) > MAX_HOSTS or len(state['runs']) > MAX_RUNS or
            len(state['incidents']) > MAX_HOSTS * len(CATEGORIES)):
        raise StateError('Notification state has an invalid format or size')
    return state


def load_state(fd, now):
    try:
        handle = os.open('alerts.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                         dir_fd=fd)
    except FileNotFoundError:
        return initial_state(now)
    with os.fdopen(handle, 'rb') as stream:
        _private_regular(stream.fileno())
        payload = stream.read(MAX_STATE_BYTES + 1)
    if len(payload) > MAX_STATE_BYTES:
        raise StateError('Notification state exceeded its size limit')
    try:
        return validate_state(json.loads(payload))
    except (ValueError, TypeError):
        raise StateError('Notification state is not valid JSON') from None


def save_state(fd, state):
    validate_state(state)
    payload = json.dumps(state, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    if len(payload) > MAX_STATE_BYTES:
        raise StateError('Notification state exceeded its size limit')
    name = '.alerts-' + secrets.token_hex(16) + '.tmp'
    handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, 'alerts.json', src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass


@contextmanager
def transaction(config, now=None, *, nonblocking=False, logger=None):
    now = time.time() if now is None else now
    try:
        with directory_fd(config) as fd, file_lock(fd, 'alerts.lock', nonblocking=nonblocking):
            state = load_state(fd, now)
            try:
                before = _incident_snapshot(state) if logger is not None else None
            except Exception:
                before = None
            yield state
            save_state(fd, state)
    except BlockingIOError:
        raise
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        raise StateError('Notification state could not be read or persisted') from None
    if logger is not None and before is not None:
        try:
            _log_transitions(logger, before, state)
        except Exception:
            pass


def host_state(state, host, now):
    hosts = state['hosts']
    if host not in hosts:
        if len(hosts) >= MAX_HOSTS:
            raise StateError('Too many notification host identities; archive old state first')
        hosts[host] = {'created': now, 'last_started': None, 'last_finished': None,
                       'last_success': None, 'failed_runs': 0}
    return hosts[host]


def trim_runs(state):
    runs = state['runs']
    for key in sorted(runs, key=lambda key: runs[key]['started'])[:max(0, len(runs) - MAX_RUNS)]:
        del runs[key]


def queue(incident, kind, now):
    incident['pending'] = {'id': secrets.token_hex(16), 'generation': incident['generation'],
                           'kind': kind, 'due': now, 'attempts': 0}
    if _valid_id(incident.get('source_run_id')):
        incident['pending']['source_run_id'] = incident['source_run_id']


def activate(state, config, host, category, now, run=None, count_failure=True):
    if category not in CATEGORIES:
        category = 'internal'
    status = host_state(state, host, now)
    if count_failure:
        status['failed_runs'] += 1
    key = host + '|' + category
    incident = state['incidents'].get(key)
    if not incident or not incident['active']:
        incident = {'host': host, 'category': category, 'generation': secrets.token_hex(16),
                    'first_seen': now, 'last_seen': now, 'count': 0, 'active': True,
                    'notified_at': None, 'ever_notified': False, 'pending': None,
                    'last_success': status['last_success'], 'resolved_at': None}
        state['incidents'][key] = incident
    incident['last_seen'] = now
    incident['count'] += 1
    incident['failed_runs'] = status['failed_runs']
    incident['last_success'] = status['last_success']
    if run:
        if _valid_id(run.get('source_run_id')):
            incident['source_run_id'] = run['source_run_id']
        incident['stage'] = run.get('stage', 'startup')
        incident['lines'] = run.get('lines', [])
        incident['write_started'] = bool(run.get('write_started'))
        incident['dns_verified'] = bool(run.get('dns_verified'))
    else:
        incident.update(stage='startup', lines=[], write_started=False, dns_verified=False)
    qualifies = category not in DELAYED or status['failed_runs'] >= config.threshold
    if qualifies and not incident['pending'] and (
            incident['notified_at'] is None or now - incident['notified_at'] >= config.reminder):
        queue(incident, 'alert', now)


def resolve(state, host, categories, now):
    for incident in state['incidents'].values():
        if incident['host'] != host or incident['category'] not in categories or not incident['active']:
            continue
        incident['active'] = False
        incident['resolved_at'] = now
        pending = incident['pending']
        if incident['ever_notified']:
            kind = 'recovery'
        elif pending:
            # An eligible alert must not disappear just because Telegram was
            # unavailable until the incident recovered. Deliver a truthful,
            # explicitly historical notice instead of a false active alarm.
            kind = 'resolved'
        else:
            continue  # Below-threshold incidents never produce recovery spam.
        if pending:
            pending.update(kind=kind, due=max(pending['due'], now))
        else:
            queue(incident, kind, now)


class Reporter:
    """Best-effort local recorder. It never sends a Telegram request."""

    def __init__(self, mode):
        self.config = None
        self.enabled = False
        self.mode = mode
        self.run_id = secrets.token_hex(16)
        self.logger = _new_logger(mode, self.run_id)
        self._stage = 'startup'
        self._lines = []
        self._write_started = False
        self._dns_verified = False
        # Invocation IDs are identifiers only, never arbitrary environment text.
        invocation = os.getenv('INVOCATION_ID', '')
        self.invocation = invocation if re.fullmatch(r'[0-9a-fA-F]{32}', invocation) else ''
        try:
            self.config = Config.from_env()
            self.enabled = self.config.enabled and mode in {'apply', 'bootstrap'}
        except Exception:
            warning('Notification configuration is invalid; DNS execution continues')

    def set_host(self, host):
        """Switch notification identity to another managed hostname.

        A single synchronizer process can manage a wildcard entry and its
        exact CNAME anchor.  Each hostname needs its own run and incident
        identity so a failure on the second entry cannot inherit the first
        entry's verified state.  The default host remains unchanged for the
        existing single-host caller.
        """
        if self.config is None:
            return False
        normalized = safe_host(host)
        if normalized == '未配置有效域名':
            raise AlertError('Invalid notification hostname')
        if normalized == self.config.host:
            return False
        self.config = replace(self.config, host=normalized)
        self.run_id = secrets.token_hex(16)
        self.logger = _new_logger(self.mode, self.run_id)
        self._stage = 'startup'
        self._lines = []
        self._write_started = False
        self._dns_verified = False
        return True

    def _change(self, callback):
        if not self.enabled:
            return False
        try:
            now = time.time()
            with transaction(self.config, now, nonblocking=True, logger=self.logger) as state:
                callback(state, now)
            return True
        except Exception:
            warning('Could not persist notification state; DNS execution continues')
            return False

    def _new_run(self, state, now):
        run = {'host': self.config.host, 'mode': self.mode, 'invocation': self.invocation,
               'source_run_id': self.run_id,
               'started': now, 'stage': self._stage, 'lines': list(self._lines),
               'write_started': self._write_started, 'dns_verified': self._dns_verified,
               'status': 'running', 'finished': None}
        state['runs'][self.run_id] = run
        # A brief lock collision may have skipped start(); the first later
        # persisted phase still proves that this execution has begun.
        host_state(state, self.config.host, now)['last_started'] = now
        trim_runs(state)
        return run

    def start(self):
        def update(state, now):
            self._new_run(state, now)
            status = host_state(state, self.config.host, now)
            status['last_started'] = now
            resolve(state, self.config.host, {'heartbeat'}, now)
        return self._change(update)

    def phase(self, stage, lines=()):
        stage = stage if stage in STAGES else 'processing'
        safe_lines = sorted({line for line in lines if line in LINES})
        self._stage = stage
        self._lines = sorted(set(self._lines) | set(safe_lines))
        if stage == 'write':
            self._write_started = True
            self._dns_verified = False
        if stage == 'verified':
            self._dns_verified = True

        def update(state, now):
            run = state['runs'].get(self.run_id) or self._new_run(state, now)
            if run['status'] != 'running':
                return
            run.update(stage=stage, lines=list(self._lines), write_started=self._write_started,
                       dns_verified=self._dns_verified)
        return self._change(update)

    def failure(self, category):
        def update(state, now):
            run = state['runs'].get(self.run_id) or self._new_run(state, now)
            if run['status'] != 'running':
                return
            run.update(stage=self._stage, lines=list(self._lines), write_started=self._write_started,
                       dns_verified=self._dns_verified)
            run.update(status='failed', finished=now, category=category if category in CATEGORIES else 'internal')
            host_state(state, self.config.host, now)['last_finished'] = now
            activate(state, self.config, self.config.host, run['category'], now, run)
        return self._change(update)

    def success(self, checked=None):
        categories = set(CATEGORIES) - {'storage', 'heartbeat', 'alert_storage'} if checked is None else set(checked)
        categories |= {'service', 'internal'}

        def update(state, now):
            run = state['runs'].get(self.run_id) or self._new_run(state, now)
            if run['status'] != 'running':
                return
            run.update(status='success', finished=now, stage='finished')
            status = host_state(state, self.config.host, now)
            status.update(last_finished=now, last_success=now, failed_runs=0)
            resolve(state, self.config.host, categories, now)
        return self._change(update)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RedirectRefused('Telegram redirects are refused')


@dataclass(frozen=True)
class Delivery:
    ok: bool
    retry_after: int = 0
    reason: str = field(default='', compare=False)
    http_status: int | None = field(default=None, compare=False)


@dataclass
class DeliveryBudget:
    remaining: int = MAX_DELIVERIES


def retry_after(payload, headers=None):
    candidates = []
    if isinstance(payload, dict) and isinstance(payload.get('parameters'), dict):
        candidates.append(payload['parameters'].get('retry_after'))
    if headers:
        candidates.append(headers.get('Retry-After'))
    for value in candidates:
        try:
            seconds = int(value)
            if seconds > 0:
                return min(seconds, 86400)
        except (TypeError, ValueError, OverflowError):
            pass
    return 0


def send_message(config, message, silent=False):
    """No exception includes the token-bearing URL or the response body."""
    status = None
    try:
        config.validate_delivery()
        payload = {'chat_id': config.chat_id, 'text': message[:3500],
                   'disable_notification': bool(silent), 'link_preview_options': {'is_disabled': True}}
        if config.thread_id is not None:
            payload['message_thread_id'] = config.thread_id
        request = Request('https://api.telegram.org/bot' + config.token + '/sendMessage',
                          data=json.dumps(payload, ensure_ascii=False).encode(),
                          headers={'Content-Type': 'application/json'}, method='POST')
        with build_opener(NoRedirect()).open(request, timeout=HTTP_TIMEOUT) as response:
            status = getattr(response, 'status', None)
            status = status if isinstance(status, int) and 100 <= status <= 599 else None
            raw = response.read(16385)
            if len(raw) > 16384:
                return Delivery(False, reason='body_too_large', http_status=status)
            result = json.loads(raw)
            if not isinstance(result, dict):
                return Delivery(False, reason='invalid_response', http_status=status)
            accepted = result.get('ok') is True
            reason = 'accepted' if accepted else (
                'rate_limited' if result.get('error_code') == 429 else 'api_rejected')
            return Delivery(accepted, retry_after(result, response.headers), reason, status)
    except HTTPError as error:
        try:
            raw = error.read(16385)
            try:
                result = json.loads(raw) if len(raw) <= 16384 else {}
            except (ValueError, UnicodeError):
                result = {}
            delay = retry_after(result, error.headers) if error.code == 429 else 0
        except Exception:
            delay = 0
        finally:
            error.close()
        reason = ('rate_limited' if error.code == 429 else
                  'api_rejected' if error.code in {401, 403} else 'http_error')
        return Delivery(False, delay, reason, error.code)
    except RedirectRefused:
        return Delivery(False, reason='redirect_refused')
    except AlertError:
        return Delivery(False, reason='configuration')
    except TimeoutError:
        return Delivery(False, reason='timeout')
    except ssl.SSLError:
        return Delivery(False, reason='tls_error')
    except URLError as error:
        reason = ('timeout' if isinstance(error.reason, TimeoutError) else
                  'tls_error' if isinstance(error.reason, ssl.SSLError) else 'network_error')
        return Delivery(False, reason=reason)
    except (ConnectionError, OSError):
        return Delivery(False, reason='network_error')
    except (ValueError, UnicodeError):
        return Delivery(False, reason='invalid_response', http_status=status)
    except Exception:
        return Delivery(False, reason='unknown_error')


def timestamp(value):
    if value is None:
        return '暂无记录'
    return datetime.fromtimestamp(value, BEIJING).strftime('%Y-%m-%d %H:%M:%S 北京时间')


def message_for(incident, kind, event=None):
    level, cause, advice = CATEGORIES[incident['category']]
    references = []
    if _valid_id(incident.get('generation')):
        references.append('故障编号：' + incident['generation'][:12])
    source = (event or {}).get('source_run_id') or incident.get('source_run_id')
    if _valid_id(source):
        references.append('运行编号：' + source[:12])
    if kind in {'recovery', 'resolved'}:
        duration = max(0, int((incident['resolved_at'] - incident['first_seen']) / 60))
        return '\n'.join([
            '✅ DNS 同步告警恢复' if kind == 'recovery' else '⚠️ DNS 同步故障已恢复（补发）',
            '', '域名：' + incident['host'],
            '已恢复：' + cause, '恢复时间：' + timestamp(incident['resolved_at']),
            f'持续时间：约 {duration} 分钟',
            '此消息仅表示该项故障恢复；其他故障会分别通知。',
        ] + references)
    if incident['category'] == 'alert_storage':
        impact = '告警状态无法可靠保存，不能据此确认 DNS 是否已修改或同步成功。'
    elif incident['category'] in {'service', 'write_uncertain'}:
        impact = 'DNS 修改可能已发生，最终状态需要核实。'
    elif incident.get('dns_verified'):
        impact = 'DNS 已回读确认；后续本地状态或快照操作失败。'
    elif incident.get('write_started'):
        impact = 'DNS 修改可能已发生，最终状态需要核实。'
    elif incident['category'] == 'heartbeat':
        impact = '未获得新的运行心跳，不能据此确认当前解析是否正常。'
    else:
        impact = '本轮尚未提交 DNS 修改；现有解析仍需按实际情况判断。'
    lines = '、'.join(LINES[line] for line in incident.get('lines', []) if line in LINES)
    parts = ['🚨 DNS 同步' + level + '告警', '', '域名：' + incident['host'],
             '故障：' + cause, '影响：' + impact]
    if lines:
        parts.append('涉及线路：' + lines)
    parts.extend(['首次发生：' + timestamp(incident['first_seen']),
                  f'本类故障累计出现：{incident["count"]} 次',
                  f'连续失败任务：{incident.get("failed_runs", incident["count"])} 次',
                  '最后成功：' + timestamp(incident['last_success']), '', '建议：' + advice])
    return '\n'.join(parts + references)


def flush(config=None, *, now=None, sender=None, budget=None, logger=None):
    config = config or Config.from_env()
    if not config.enabled:
        return True
    logger = logger if logger is not None else _new_logger('flush')
    config.validate_delivery()
    sender = sender or send_message
    budget = budget if budget is not None else DeliveryBudget()
    clock = (lambda: now) if now is not None else time.time
    all_ok = True
    try:
        with directory_fd(config) as fd, file_lock(fd, 'delivery.lock', nonblocking=True):
            for _ in range(MAX_DELIVERIES):
                if budget.remaining <= 0:
                    break
                moment = clock()
                with transaction(config, moment, logger=logger) as state:
                    for incident in state['incidents'].values():
                        if (incident['active'] and incident['ever_notified'] and not incident['pending'] and
                                moment - incident['notified_at'] >= config.reminder):
                            queue(incident, 'alert', moment)
                    due = [(key, incident) for key, incident in state['incidents'].items()
                           if incident['pending'] and incident['pending']['due'] <= moment]
                    if not due:
                        break
                    key, incident = min(due, key=lambda item: (
                        item[1]['pending']['kind'] != 'alert',
                        item[1]['category'] != 'write_uncertain', item[1]['pending']['due']))
                    event = dict(incident['pending'])
                    message = message_for(incident, event['kind'], event)
                    fields = _incident_fields(incident, event)
                    fields['attempt'] = event['attempts'] + 1
                # Never hold alerts.lock during a network call: Reporter stays fast.
                budget.remaining -= 1
                delivered = sender(config, message, silent=event['kind'] == 'recovery')
                delivery_fields = dict(fields, reason=delivered.reason or (
                    'accepted' if delivered.ok else 'unknown_error'))
                if delivered.http_status is not None:
                    delivery_fields['http_status'] = delivered.http_status
                if delivered.retry_after:
                    delivery_fields['retry_after'] = delivered.retry_after
                _log_event(logger, 'INFO' if delivered.ok else 'WARNING',
                           'telegram_accepted' if delivered.ok else 'telegram_delivery_failed',
                           **delivery_fields)
                moment = clock()
                retry_fields = None
                with transaction(config, moment, logger=logger) as state:
                    incident = state['incidents'].get(key)
                    if not incident or incident['generation'] != event['generation']:
                        continue
                    matches = incident['pending'] and incident['pending']['id'] == event['id']
                    if delivered.ok:
                        if matches:
                            incident['pending'] = None
                        if event['kind'] == 'alert':
                            incident.update(ever_notified=True, notified_at=moment)
                            if not incident['active']:
                                if not incident['pending']:
                                    queue(incident, 'recovery', moment)
                                elif incident['pending']['kind'] == 'resolved':
                                    incident['pending']['kind'] = 'recovery'
                        elif not incident['active']:
                            incident['ever_notified'] = False
                    elif matches:
                        attempts = min(incident['pending']['attempts'] + 1, 20)
                        delay = max(min(60 * 2**(attempts - 1), 3600), delivered.retry_after)
                        incident['pending'].update(attempts=attempts, due=moment + delay)
                        retry_fields = dict(fields, next_retry_at=moment + delay,
                                            retry_after=delay)
                        all_ok = False
                if retry_fields is not None:
                    warning('Telegram delivery failed; a bounded retry is queued')
                    _log_event(logger, 'WARNING', 'telegram_retry_scheduled', **retry_fields)
    except BlockingIOError:
        return True
    return all_ok


def service_failure(config=None, *, now=None, invocation=None, logger=None):
    config = config or Config.from_env()
    if not config.enabled:
        return
    logger = logger if logger is not None else _new_logger('service-failure')
    now = time.time() if now is None else now
    invocation = os.getenv('MONITOR_INVOCATION_ID', '') if invocation is None else invocation
    if not re.fullmatch(r'[0-9a-fA-F]{32}', invocation):
        invocation = ''
    with transaction(config, now, logger=logger) as state:
        candidates = [(run_id, run) for run_id, run in state['runs'].items()
                      if run['host'] == config.host and (not invocation or run['invocation'] == invocation)]
        candidate = max(candidates, key=lambda item: item[1]['started']) if candidates else None
        run = candidate[1] if candidate else None
        if candidate and _valid_id(candidate[0]):
            run.setdefault('source_run_id', candidate[0])
        if run and run['status'] != 'running' and (invocation or now - run['finished'] < 300):
            return  # The application already recorded this invocation's outcome.
        if run and not invocation and now - run['started'] > 300:
            run = None
        if run is None:
            run_id = secrets.token_hex(16)
            run = {'host': config.host, 'mode': 'apply', 'invocation': invocation,
                   'source_run_id': run_id,
                   'started': now, 'stage': 'startup', 'lines': [], 'write_started': False,
                   'dns_verified': False, 'status': 'running', 'finished': None}
            state['runs'][run_id] = run
            trim_runs(state)
            host_state(state, config.host, now)['last_started'] = now
        category = ('storage' if run.get('dns_verified') else
                    'write_uncertain' if run.get('write_started') else 'service')
        run.update(status='failed', finished=now, category=category)
        host_state(state, config.host, now)['last_finished'] = now
        activate(state, config, config.host, category, now, run)


def watchdog(config=None, *, now=None, logger=None):
    config = config or Config.from_env()
    if not config.enabled:
        return
    logger = logger if logger is not None else _new_logger('watchdog')
    now = time.time() if now is None else now
    with transaction(config, now, logger=logger) as state:
        status = host_state(state, config.host, now)
        baseline = status['last_started'] if status['last_started'] is not None else status['created']
        if now - baseline > config.heartbeat:
            key = config.host + '|heartbeat'
            if not state['incidents'].get(key, {}).get('active'):
                activate(state, config, config.host, 'heartbeat', now, count_failure=False)
        else:
            resolve(state, config.host, {'heartbeat'}, now)


def emergency_storage(config, failed, *, now=None, sender=None, budget=None, logger=None):
    """Record only notification-storage health in independent runtime storage.

    This is called by the worker, never the DNS process. There is no recursive
    fallback: if both state locations fail, only a sanitized local log remains.
    Runtime storage survives worker restarts, but resets after a host reboot.
    """
    moment = time.time() if now is None else now
    logger = logger if logger is not None else _new_logger('watchdog')
    fallback = replace(config, directory=config.runtime_directory)
    if fallback.directory.resolve() == config.directory.resolve():
        raise StateError('Emergency state must use a separate runtime directory')
    if not failed and not os.path.lexists(fallback.directory / 'alerts.json'):
        return True
    with transaction(fallback, moment, logger=logger) as state:
        key = config.host + '|alert_storage'
        if failed:
            if not state['incidents'].get(key, {}).get('active'):
                activate(state, fallback, config.host, 'alert_storage', moment, count_failure=False)
            else:
                state['incidents'][key]['last_seen'] = moment
        else:
            resolve(state, config.host, {'alert_storage'}, moment)
    return flush(fallback, now=now, sender=sender, budget=budget, logger=logger)


def run_worker(command, config, *, now=None, sender=None, logger=None):
    """Share one request budget across primary and emergency deliveries."""
    config.validate_delivery()
    logger = logger if logger is not None else _new_logger(command)
    budget = DeliveryBudget()
    try:
        if command == 'service-failure':
            service_failure(config, now=now, logger=logger)
        elif command == 'watchdog':
            watchdog(config, now=now, logger=logger)
        else:
            # A busy delivery lock must not be mistaken for verified recovery
            # of the primary state when the caller requested only a flush.
            with transaction(config, now, logger=logger):
                pass
        normal_ok = flush(config, now=now, sender=sender, budget=budget, logger=logger)
    except StateError:
        _log_event(logger, 'ERROR', 'notify_worker_failed', reason='state_unavailable')
        warning('Primary notification state is unavailable; trying independent runtime storage')
        try:
            emergency_storage(config, True, now=now, sender=sender, budget=budget, logger=logger)
        except Exception:
            _log_event(logger, 'ERROR', 'notify_worker_failed', reason='emergency_state_unavailable')
            warning('Emergency notification state is unavailable; external monitoring is required')
        return False
    try:
        emergency_ok = emergency_storage(config, False, now=now, sender=sender, budget=budget,
                                         logger=logger)
    except Exception:
        _log_event(logger, 'ERROR', 'notify_worker_failed', reason='emergency_state_unavailable')
        warning('Emergency notification state could not be checked')
        return False
    return normal_ok and emergency_ok


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['flush', 'watchdog', 'service-failure', 'test'])
    args = parser.parse_args(argv)
    os.umask(0o077)
    logger = _new_logger(args.command)

    def expired(signum, frame):
        raise WorkerDeadline()

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, 25)
    try:
        config = Config.from_env()
        if not config.enabled:
            if args.command == 'test':
                raise AlertError('Enable Telegram notifications before sending a test')
            return 0
        config.validate_delivery()
        if args.command == 'test':
            result = send_message(config, '✅ cf-isp-dns 通知测试\n域名：' + config.host +
                                  '\n此消息仅验证 Telegram 通知通道。')
            _log_event(logger, 'INFO' if result.ok else 'WARNING',
                       'telegram_accepted' if result.ok else 'telegram_delivery_failed',
                       event_kind='test', reason=result.reason or (
                           'accepted' if result.ok else 'unknown_error'),
                       http_status=result.http_status, retry_after=result.retry_after)
            if not result.ok:
                warning('Telegram test delivery failed')
                return 1
            print('Telegram test message delivered')
            return 0
        return 0 if run_worker(args.command, config, logger=logger) else 1
    except WorkerDeadline:
        _log_event(logger, 'ERROR', 'notify_worker_failed', reason='runtime_limit')
        warning('Notification worker reached its runtime limit; pending deliveries remain queued')
        return 1
    except AlertError as error:
        _log_event(logger, 'ERROR', 'notify_worker_failed', reason='configuration',
                   **safe_error_fields(error))
        warning(str(error))
        return 1
    except Exception as error:
        _log_event(logger, 'ERROR', 'notify_worker_failed', reason='internal_error',
                   **safe_error_fields(error))
        warning('Notification worker failed; inspect private state and local configuration')
        return 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


if __name__ == '__main__':
    sys.exit(main())
