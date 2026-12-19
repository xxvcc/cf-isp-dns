"""Small, bounded JSONL logs for DNS synchronization and notification delivery.

Callers supply fixed event names and structured fields, never exception text,
request URLs, credentials or provider response bodies. Unknown fields are dropped.
File output is enabled only by DNS_LOG_DIR or systemd's LOGS_DIRECTORY; stderr
always receives the same record for journal/manual diagnosis. Each file append
reopens its path so external rename-based log rotation does not need copytruncate.
"""
from datetime import datetime, timedelta, timezone
import fcntl
from ipaddress import IPv4Address
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys


MAX_RECORD_BYTES = 16384
BEIJING = timezone(timedelta(hours=8))
LEVELS = {'DEBUG': 10, 'INFO': 20, 'WARNING': 30, 'ERROR': 40}
LINES = {'default_view', 'Dianxin', 'Liantong', 'Yidong'}
MODES = {'feed', 'plan', 'bootstrap', 'apply', 'flush', 'watchdog', 'service-failure', 'test'}
STAGES = {
    'startup', 'config', 'source_fetch', 'source_validate', 'ranges_fetch',
    'cloud_read', 'record_validation', 'snapshot_before', 'cloud_recheck',
    'write', 'readback', 'verified', 'snapshot_confirm', 'finished', 'state_lock',
    'processing', 'configured', 'source_valid', 'source_parse', 'ranges_parse',
    'cloud_client', 'lock', 'snapshot_check', 'snapshot_ready',
}
CATEGORIES = {
    'write_uncertain', 'auth', 'config', 'records', 'storage', 'alert_storage',
    'source_invalid', 'source_stale', 'network', 'concurrent', 'internal',
    'service', 'heartbeat',
}
RESULTS = {
    'validated', 'preview', 'no_change', 'updated', 'failed', 'success',
    'queued', 'recovered', 'resolved', 'accepted', 'retry', 'disabled',
}
REASONS = {
    'accepted', 'configuration', 'timeout', 'network_error', 'tls_error',
    'rate_limited', 'http_error', 'api_rejected', 'invalid_response',
    'body_too_large', 'redirect_refused', 'unknown_error', 'state_unavailable',
    'state_restored', 'heartbeat_missing', 'runtime_limit',
    'emergency_state_unavailable', 'internal_error',
}
EVENT_KINDS = {'alert', 'recovery', 'resolved', 'test', 'reminder'}
_WARNED = set()


def _warning(kind):
    """Fixed, once-per-process diagnostics; never route failures into this logger."""
    if kind in _WARNED:
        return
    _WARNED.add(kind)
    message = ('Log: Invalid logging configuration; safe defaults are in use\n'
               if kind == 'config' else
               'Log: File logging unavailable; continuing with journal/stderr\n')
    try:
        sys.stderr.write(message)
        sys.stderr.flush()
    except Exception:
        pass


def _identifier(value):
    return value.lower() if isinstance(value, str) and re.fullmatch(r'[0-9a-fA-F]{32}', value) else None


def _host(value):
    if not isinstance(value, str) or len(value) > 254:
        return None
    value = value.lower().rstrip('.')
    labels = value.split('.')
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    wildcard = labels[0] == '*'
    valid = (wildcard and len(labels) >= 3 and all(re.fullmatch(label, part) for part in labels[1:]))
    valid = valid or (not wildcard and len(labels) >= 2 and all(re.fullmatch(label, part) for part in labels))
    if len(value) <= 253 and valid:
        return value
    return None


def _number(value, minimum=0, maximum=2**53, integer=False):
    if type(value) not in ((int,) if integer else (int, float)):
        return None
    if not minimum <= value <= maximum or not math.isfinite(value):
        return None
    return value


def _location(value):
    if not isinstance(value, dict):
        return None
    file, function, line = value.get('file'), value.get('function'), value.get('line')
    if not isinstance(file, str) or not isinstance(function, str):
        return None
    file = file.replace('\\', '/').rsplit('/', 1)[-1]
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,100}\.py', file):
        return None
    if not re.fullmatch(r'(?:[A-Za-z_][A-Za-z0-9_]{0,80}|<(?:module|lambda|listcomp|dictcomp|setcomp|genexpr)>)', function):
        return None
    line = _number(line, 1, 10**7, integer=True)
    return {'file': file, 'function': function, 'line': line} if line is not None else None


def safe_error_fields(error):
    """Return a class name and the final code location, without str(error)."""
    fields = {}
    try:
        name = type(error).__name__
        if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,80}', name):
            fields['error_type'] = name
        status = getattr(error, 'status_code', None)
        if status is None:
            status = getattr(error, 'code', None)
        if isinstance(status, str) and re.fullmatch(r'[1-5][0-9]{2}', status):
            status = int(status)
        status = _number(status, 100, 599, integer=True)
        if status is not None:
            fields['http_status'] = status
        trace = error.__traceback__
        if trace is not None:
            while trace.tb_next is not None:
                trace = trace.tb_next
            location = _location({'file': trace.tb_frame.f_code.co_filename,
                                  'function': trace.tb_frame.f_code.co_name,
                                  'line': trace.tb_lineno})
            if location:
                fields['error_location'] = location
    except Exception:
        pass
    return fields


def _addresses(value):
    if not isinstance(value, (list, tuple)) or len(value) > 50:
        return None
    try:
        if any(not isinstance(item, str) for item in value):
            return None
        return [str(ip) for ip in sorted({IPv4Address(item) for item in value})]
    except Exception:
        return None


def _changes(value):
    if not isinstance(value, (list, tuple)) or len(value) > 4:
        return None
    result = []
    seen = set()
    for row in value:
        if (not isinstance(row, dict) or not isinstance(row.get('line'), str) or
                row['line'] not in LINES or row['line'] in seen):
            continue
        before, after = _addresses(row.get('before')), _addresses(row.get('after'))
        ttl = _number(row.get('ttl'), 1, 2147483647, integer=True)
        if before is None or after is None or ttl is None:
            continue
        seen.add(row['line'])
        result.append({'line': row['line'], 'before': before, 'after': after, 'ttl': ttl})
    return result


def _fields(values):
    result = {}
    enums = {'result': RESULTS, 'stage': STAGES, 'category': CATEGORIES,
             'reason': REASONS, 'event_kind': EVENT_KINDS}
    for key, allowed in enums.items():
        value = values.get(key)
        if isinstance(value, str) and value in allowed:
            result[key] = value
    for key in ('write_started', 'dns_verified'):
        if type(values.get(key)) is bool:
            result[key] = values[key]
    for key in ('duration_ms', 'source_time', 'next_retry_at'):
        value = _number(values.get(key))
        if value is not None:
            result[key] = value
    value = _number(values.get('source_age_seconds'), -300)
    if value is not None:
        result['source_age_seconds'] = value
    for key, minimum, maximum in [('http_status', 100, 599), ('retry_after', 0, 86400),
                                  ('attempt', 0, 10**9), ('consecutive_failures', 0, 10**9)]:
        value = _number(values.get(key), minimum, maximum, integer=True)
        if value is not None:
            result[key] = value
    for key in ('incident_id', 'event_id', 'source_run_id'):
        value = _identifier(values.get(key))
        if value:
            result[key] = value
    value = _host(values.get('host'))
    if value:
        result['host'] = value
    value = values.get('hosts')
    if isinstance(value, (list, tuple)) and 1 <= len(value) <= 8:
        hosts = [_host(host) for host in value]
        if all(host is not None for host in hosts):
            result['hosts'] = sorted(set(hosts))
    value = values.get('error_type')
    if isinstance(value, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,80}', value):
        result['error_type'] = value
    value = _location(values.get('error_location'))
    if value:
        result['error_location'] = value
    value = values.get('snapshot_file')
    if isinstance(value, str) and (value in {'last-before.json'} or re.fullmatch(
            r'last-before-[0-9a-f]{16}\.json|'
            r'(?:before-|confirmed-before-|\.confirmed-)(?:[0-9a-f]{16}-)?'
            r'[0-9]+-[0-9a-f]{32}\.json', value)):
        result['snapshot_file'] = value
    value = values.get('address_counts')
    if isinstance(value, dict):
        result['address_counts'] = {line: count for line, count in value.items()
                                    if isinstance(line, str) and line in LINES and
                                    _number(count, 0, 50, integer=True) is not None}
    value = values.get('lines')
    if isinstance(value, (list, tuple)) and len(value) <= 4:
        result['lines'] = sorted({line for line in value if isinstance(line, str) and line in LINES})
    value = _changes(values.get('changes'))
    if value is not None:
        result['changes'] = value
    value = values.get('host_changes')
    if isinstance(value, (list, tuple)) and 1 <= len(value) <= 8:
        host_changes = []
        valid = True
        for row in value:
            if not isinstance(row, dict):
                valid = False
                break
            host = _host(row.get('host'))
            changes = _changes(row.get('changes'))
            if host is None or changes is None:
                valid = False
                break
            host_changes.append({'host': host, 'changes': changes})
        if valid:
            result['host_changes'] = host_changes
    return result


def _version():
    try:
        value = (Path(__file__).resolve().parent / 'VERSION').read_text(encoding='ascii').strip()
        return value if re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', value) else 'unknown'
    except Exception:
        return 'unknown'


def _append(directory, filename, data):
    if not directory.is_absolute() or str(directory) == '/':
        raise ValueError('Invalid private log directory')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # LogsDirectory may be a systemd-owned symlink into /var/log/private.
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        info = os.fstat(directory_fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError('Log directory must be owned and private')
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        handle = os.open(filename, flags, 0o600, dir_fd=directory_fd)
        try:
            info = os.fstat(handle)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError('Log files must be owned private regular files')
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before_size = os.fstat(handle).st_size
            if os.write(handle, data) != len(data):
                # A full disk can produce a short append. Keep existing JSONL
                # complete rather than leaving a fragment before the next line.
                os.ftruncate(handle, before_size)
                raise OSError('Incomplete log append')
        finally:
            os.close(handle)
    finally:
        os.close(directory_fd)


class AppLogger:
    """Emit fixed event names with the safe fields documented above.

    A true return value means the event met the level filter and all configured
    sinks accepted it. False means a filtered/invalid event or a failed sink;
    callers must not make synchronization or delivery decisions from this value.
    """

    def __init__(self, component, mode='', run_id=None):
        self.run_id = _identifier(run_id) or secrets.token_hex(16)
        self.component = component if isinstance(component, str) and component in {'sync', 'notify'} else 'unknown'
        self.mode = mode if isinstance(mode, str) and mode in MODES else ''
        self.level = os.getenv('LOG_LEVEL', 'INFO').strip().upper()
        if self.level not in LEVELS:
            self.level = 'INFO'
            _warning('config')
        self.directory = None
        configured = os.getenv('DNS_LOG_DIR', '').strip() or os.getenv('LOGS_DIRECTORY', '').strip()
        if configured and self.component != 'unknown':
            self.directory = Path(configured)
        self.host = _host(os.getenv('DNS_HOST', ''))
        self.invocation_id = _identifier(os.getenv('INVOCATION_ID', ''))
        self.version = _version()

    def event(self, level, event, **fields):
        try:
            if level not in LEVELS or LEVELS[level] < LEVELS[self.level]:
                return False
            if not isinstance(event, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', event):
                return False
            record = {'time': datetime.now(BEIJING).isoformat(timespec='milliseconds'),
                      'schema': 1, 'version': self.version, 'component': self.component,
                      'level': level, 'event': event, 'run_id': self.run_id}
            if self.mode:
                record['mode'] = self.mode
            if self.host:
                record['host'] = self.host
            if self.invocation_id:
                record['invocation_id'] = self.invocation_id
            record.update(_fields(fields))
            data = (json.dumps(record, ensure_ascii=False, separators=(',', ':'),
                               allow_nan=False) + '\n').encode('utf-8')
            if len(data) > MAX_RECORD_BYTES:
                record.pop('changes', None)
                record['details_omitted'] = True
                data = (json.dumps(record, ensure_ascii=False, separators=(',', ':'),
                                   allow_nan=False) + '\n').encode('utf-8')
            if len(data) > MAX_RECORD_BYTES:
                return False
            stderr_ok = True
            try:
                sys.stderr.write(data.decode('utf-8'))
                sys.stderr.flush()
            except Exception:
                stderr_ok = False
            if self.directory is not None:
                try:
                    _append(self.directory, self.component + '.log', data)
                except Exception:
                    _warning('file')
                    return False
            return stderr_ok
        except Exception:
            _warning('file')
            return False

    def debug(self, event, **fields):
        return self.event('DEBUG', event, **fields)

    def info(self, event, **fields):
        return self.event('INFO', event, **fields)

    def warning(self, event, **fields):
        return self.event('WARNING', event, **fields)

    def error(self, event, **fields):
        return self.event('ERROR', event, **fields)
