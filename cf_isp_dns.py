"""Synchronize one or two Huawei Cloud DNS hostnames from a per-ISP IPv4 feed."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import sys
import time
from urllib.parse import urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cf_dns_alerts import Reporter
from cf_dns_logging import AppLogger, safe_error_fields

LINES = {'default': 'default_view', 'dianxin': 'Dianxin', 'liantong': 'Liantong', 'yidong': 'Yidong'}
# cfhub publishes the voted, ECH-tested pools as a small JSON API.  The
# synchronizer consumes only its published IPv4 pools below.  IPv6 and pools
# for lines that Huawei DNS does not manage are deliberately ignored.
SOURCE = 'https://cfhub.1molchuan.top/api/v1/pools'
RANGES = 'https://www.cloudflare.com/ips-v4/'
RUN_TIMEOUT = 150
DEFAULT_STATE_DIR = '/var/lib/cf-isp-dns'
SNAPSHOT_KEEP = 100
SNAPSHOT_MAX_FILES = 1024
SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024


class SyncFailure(ValueError):
    """A known failure with a stable, credential-free alert category."""

    def __init__(self, category, message):
        super().__init__(message)
        self.category = category


class UnconfirmedWrite(RuntimeError):
    """A write was submitted but its final DNS state was not confirmed."""


class RunTrace:
    def __init__(self, reporter, logger=None):
        self.reporter = reporter
        self.logger = logger
        self.stage = 'config'
        self.write_started = False
        self.dns_verified = False
        self.checked = set()
        self.lines = []
        self.host = None
        self.notified_host = None
        self.host_started = False
        self.host_plans = []
        self.source_fields = {}
        self.plan = []

    def _select_host(self):
        setter = getattr(type(self.reporter), 'set_host', None)
        changed = setter(self.reporter, self.host) if setter else False
        if changed and self.logger and hasattr(self.reporter, 'run_id'):
            self.logger.run_id = self.reporter.run_id
        if changed or self.notified_host != self.host:
            self.host_started = False
        self.notified_host = self.host
        return changed

    def _notify_host(self):
        self._select_host()
        if not self.host_started:
            self.reporter.start()
            self.host_started = True
        # Apply/bootstrap deliberately delay durable notification state until
        # a host is selected.  Replay the current trace after that late start
        # so a preflight failure is attributed to its real stage instead of
        # being persisted as a generic startup failure.
        self.reporter.phase(self.stage, self.lines)

    def begin_host(self, host, notify=True):
        """Start an independent trace for one managed hostname."""
        self.host = host
        self.stage = 'configured'
        self.write_started = False
        self.dns_verified = False
        self.lines = []
        self._select_host()
        if notify:
            if not self.host_started:
                self.reporter.start()
                self.host_started = True

    def end_host(self, items=(), mode='apply'):
        """Persist a successful result before moving to the next host."""
        self.reporter.success(checked=self.checked)
        if self.logger:
            result = 'preview' if mode == 'plan' else 'updated' if items else 'no_change'
            self.logger.event('INFO', 'sync_host_finished', host=self.host, result=result,
                              changes=logged_changes(items), lines=[item['line'] for item in items],
                              write_started=self.write_started, dns_verified=self.dns_verified)

    def phase(self, stage, lines=(), host=None, record=True):
        if host is not None and host != self.host:
            self.begin_host(host)
        self.stage = stage
        self.lines = sorted(set(self.lines) | {line for line in lines if line in LINES.values()})
        if stage == 'write':
            self.write_started = True
            self.dns_verified = False
        elif stage == 'verified':
            self.dns_verified = True
            self.checked.update({'auth', 'records', 'network', 'concurrent',
                                 'internal', 'service', 'write_uncertain'})
        elif stage == 'configured':
            self.checked.add('config')
        elif stage == 'source_valid':
            self.checked.update({'source_invalid', 'source_stale'})
        elif stage == 'snapshot_ready':
            self.checked.add('storage')
        if record:
            self.reporter.phase(stage, lines)
        if self.logger:
            fields = {'stage': stage, 'lines': self.lines, 'write_started': self.write_started,
                      'dns_verified': self.dns_verified}
            if self.host:
                fields['host'] = self.host
            if stage == 'write':
                self.logger.event('INFO', 'dns_write_started', **fields)
            elif stage == 'verified' and self.write_started:
                self.logger.event('INFO', 'dns_verified', **fields)
            else:
                self.logger.event('DEBUG', 'sync_stage', **fields)


def categorize_failure(exc, trace):
    """Classify by operation and write boundary, never by an exception's text."""
    if isinstance(exc, UnconfirmedWrite) or (trace.write_started and not trace.dns_verified):
        return 'write_uncertain'
    if isinstance(exc, SyncFailure):
        return exc.category
    if trace.stage.startswith('snapshot'):
        return 'storage'
    if trace.stage == 'lock':
        return 'concurrent' if isinstance(exc, BlockingIOError) else 'storage'
    if trace.stage in {'config', 'cloud_client'}:
        if getattr(exc, 'status_code', None) in (401, 403):
            return 'auth'
        return 'config'
    if trace.stage in {'cloud_read', 'cloud_recheck', 'readback'}:
        if getattr(exc, 'status_code', None) in (401, 403):
            return 'auth'
        return 'network'
    if trace.stage in {'source_fetch', 'ranges_fetch'}:
        return 'network'
    if trace.stage in {'source_parse', 'ranges_parse'}:
        return 'source_invalid'
    if trace.stage == 'source_validate':
        return 'source_invalid'
    if isinstance(exc, (DeadlineExceeded, TimeoutError, ConnectionError, HTTPError, URLError)):
        return 'network'
    return 'internal'


class HTTPSOnlyRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = urlsplit(newurl)
            origin = urlsplit(req.full_url)
            target_host = (target.hostname or '').lower().rstrip('.')
            origin_host = (origin.hostname or '').lower().rstrip('.')
            target_port = target.port
            origin_port = origin.port
        except ValueError:
            raise SyncFailure('source_invalid', 'Upstream redirect URL is invalid') from None
        if (target.scheme.lower() != 'https' or origin.scheme.lower() != 'https' or
                not target_host or target_host != origin_host or
                target_port not in (None, 443) or origin_port not in (None, 443) or
                target.username or target.password or origin.username or origin.password):
            raise SyncFailure('source_invalid', 'Upstream redirect must preserve the HTTPS origin')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class DeadlineExceeded(BaseException):
    """Escape ordinary HTTP/SDK retries when the complete command runs out of time."""


@contextmanager
def deadline(seconds=RUN_TIMEOUT):
    if seconds <= 0:
        raise ValueError('Runtime limit must be positive')

    def expired(signum, frame):
        raise DeadlineExceeded('Sync exceeded its total runtime limit; inspect plan before retrying')

    started = time.monotonic()
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, expired)
    limit = min(seconds, previous_timer[0]) if previous_timer[0] else seconds
    signal.setitimer(signal.ITIMER_REAL, limit)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0]:
            remaining = max(0.000001, previous_timer[0] - (time.monotonic() - started))
            signal.setitimer(signal.ITIMER_REAL, remaining, previous_timer[1])


def fetch(url):
    try:
        parsed = urlsplit(url)
        parsed_port = parsed.port
    except ValueError:
        raise SyncFailure('source_invalid', 'Upstream URL is invalid') from None
    if (parsed.scheme.lower() != 'https' or not parsed.hostname or
            parsed_port not in (None, 443) or parsed.username or parsed.password):
        raise SyncFailure('source_invalid', 'Upstream URL must use HTTPS')
    opener = build_opener(HTTPSOnlyRedirectHandler())
    with opener.open(Request(url, headers={'User-Agent': 'cf-isp-dns/0.5.0'}), timeout=15) as response:
        try:
            final = urlsplit(response.geturl())
            final_host = (final.hostname or '').lower().rstrip('.')
            origin_host = parsed.hostname.lower().rstrip('.')
            final_port = final.port
        except ValueError:
            raise SyncFailure('source_invalid', 'Upstream response URL is invalid') from None
        if (final.scheme.lower() != 'https' or final_host != origin_host or
                final_port not in (None, 443) or final.username or final.password):
            raise SyncFailure('source_invalid', 'Upstream response must preserve the HTTPS origin')
        raw = response.read(131073)
    if len(raw) > 131072:
        raise SyncFailure('source_invalid', 'Oversized upstream response')
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        raise SyncFailure('source_invalid', 'Upstream response is not valid UTF-8') from None


def _validate_source_time(stamp, now):
    if type(stamp) is not int or not -300 <= now - stamp <= 10800:
        raise SyncFailure('source_stale', 'Feed timestamp is stale or outside clock tolerance')


def _validate_addresses(values, networks, label):
    if not isinstance(values, list) or not 1 <= len(values) <= 50:
        raise SyncFailure('source_invalid', f'{label}: expected 1–50 addresses')
    addresses = set()
    for value in values:
        if not isinstance(value, str):
            raise SyncFailure('source_invalid', f'{label}: invalid address type')
        try:
            addresses.add(IPv4Address(value))
        except ValueError:
            raise SyncFailure('source_invalid', f'{label}: invalid IPv4 address') from None
    if not all(any(address in net for net in networks) for address in addresses):
        raise SyncFailure('source_invalid', f'{label}: address outside the published Cloudflare IPv4 ranges')
    return [str(address) for address in sorted(addresses)]


def _validate_legacy_source(doc, networks, now):
    snapshot = doc['Cf']
    stamp = snapshot['update_time']
    _validate_source_time(stamp, now)
    desired = {}
    for key, line in LINES.items():
        values = snapshot['result'][key]
        desired[line] = _validate_addresses(values, networks, key)
    return desired


def _validate_cfhub_source(doc, networks, now):
    """Convert cfhub's published IPv4 pools to the four Huawei DNS lines."""
    _validate_source_time(doc['updated_at'], now)
    pools = doc.get('pools')
    if not isinstance(pools, list) or len(pools) > 100:
        raise SyncFailure('source_invalid', 'cfhub: invalid pool list')

    pool_lines = {'national': 'default_view', 'chinanet': 'Dianxin',
                  'unicom': 'Liantong', 'cmcc': 'Yidong'}
    selected = {}
    for pool in pools:
        if not isinstance(pool, dict):
            raise SyncFailure('source_invalid', 'cfhub: invalid pool entry')
        isp, family = pool.get('isp'), pool.get('family')
        if isp not in pool_lines or type(family) is not int or family != 4:
            continue
        if isp in selected:
            raise SyncFailure('source_invalid', f'cfhub: duplicate {isp} IPv4 pool')
        if pool.get('published') is not True:
            raise SyncFailure('source_invalid', f'cfhub: {isp} IPv4 pool is not published')
        values = pool.get('ips')
        if not isinstance(values, list):
            raise SyncFailure('source_invalid', f'cfhub: {isp} IPv4 pool has invalid addresses')
        addresses = []
        for item in values:
            if not isinstance(item, dict) or not isinstance(item.get('ip'), str):
                raise SyncFailure('source_invalid', f'cfhub: {isp} IPv4 pool has invalid address')
            addresses.append(item['ip'])
        selected[isp] = _validate_addresses(addresses, networks, isp)

    missing = [isp for isp in pool_lines if isp not in selected]
    if missing:
        raise SyncFailure('source_invalid', 'cfhub: missing published IPv4 pools')
    return {pool_lines[isp]: selected[isp] for isp in pool_lines}


def source_timestamp(doc):
    if isinstance(doc, dict) and 'pools' in doc:
        return doc['updated_at']
    return doc['Cf']['update_time']


def validate_source(doc, networks, now):
    if isinstance(doc, dict) and 'pools' in doc:
        return _validate_cfhub_source(doc, networks, now)
    return _validate_legacy_source(doc, networks, now)


def target_host(value):
    if not isinstance(value, str) or len(value) > 254:
        raise SyncFailure('config', 'DNS_HOST must be a fully qualified hostname or a single-label wildcard hostname')
    name = value.lower().rstrip('.')
    labels = name.split('.')
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    wildcard = labels[0] == '*'
    valid = (wildcard and len(labels) >= 3 and all(re.fullmatch(label, s) for s in labels[1:]))
    valid = valid or (not wildcard and len(labels) >= 2 and all(re.fullmatch(label, s) for s in labels))
    if len(name) > 253 or not valid:
        raise SyncFailure('config', 'DNS_HOST must be a fully qualified hostname or a single-label wildcard hostname')
    return name + '.'


def configured_hosts():
    """Return the primary managed host and an optional exact CNAME anchor."""
    primary = target_host(os.environ['DNS_HOST'])
    alias_value = os.getenv('DNS_ALIAS_HOST', '').strip()
    if primary.startswith('*.') and not alias_value:
        raise SyncFailure('config', 'DNS_ALIAS_HOST is required for a wildcard DNS_HOST')
    if not alias_value:
        return [primary]
    alias = target_host(alias_value)
    if alias.startswith('*.'):
        raise SyncFailure('config', 'DNS_ALIAS_HOST must be an exact hostname')
    if alias == primary:
        raise SyncFailure('config', 'DNS_ALIAS_HOST must differ from DNS_HOST')
    if primary.startswith('*.') and alias != primary[2:]:
        raise SyncFailure('config', 'DNS_ALIAS_HOST must be the wildcard apex hostname')
    return [primary, alias]


def managed_records(host, desired, current):
    lines = {}
    for row in current:
        if row['name'].lower() != host:
            continue
        if row['type'] == 'CNAME':
            raise SyncFailure('records', f'{host} already has a CNAME')
        line = row['line']
        if row['type'] != 'A' or line not in desired:
            continue
        if (line in lines or row['status'] != 'ACTIVE' or
                (row.get('weight') is not None and row.get('weight') != 1) or
                row.get('alias_target') or row.get('health_check_id')):
            raise SyncFailure('records', f'{line}: multiple, inactive or special records require review')
        lines[line] = row
    return lines


def record_state(row):
    fields = ('id', 'type', 'line', 'status', 'ttl', 'weight', 'description', 'alias_target', 'health_check_id')
    return {**{key: row.get(key) for key in fields}, 'name': row['name'].lower(),
            'records': sorted(set(row['records']))}


def changes(host, ttl, desired, current):
    lines = managed_records(host, desired, current)
    result = []
    for line, values in desired.items():
        row = lines.get(line)
        if row is None or row['ttl'] != ttl or set(row['records']) != set(values):
            result.append({'id': row['id'] if row else None, 'name': host, 'line': line,
                           'before': row['records'] if row else [], 'ttl': ttl, 'records': values})
    return result


class Huawei:
    def __init__(self, zone, host):
        from huaweicloudsdkcore.auth.credentials import BasicCredentials
        from huaweicloudsdkcore.http.http_config import HttpConfig
        import huaweicloudsdkdns.v2 as dns
        from huaweicloudsdkdns.v2.region.dns_region import DnsRegion
        self.dns = dns
        self.zone = zone
        self.host = host
        region = DnsRegion.value_of(os.environ['HUAWEICLOUD_REGION'])
        auth = BasicCredentials(os.environ['HUAWEICLOUD_ACCESS_KEY'], os.environ['HUAWEICLOUD_SECRET_KEY'], os.environ.get('HUAWEICLOUD_PROJECT_ID'))
        config = HttpConfig.get_default_config()
        config.timeout = (5, 20)
        self.client = dns.DnsClient.new_builder().with_credentials(auth).with_region(region).with_http_config(config).build()

    def read(self):
        request = self.dns.ShowRecordSetByZoneRequest(zone_id=self.zone, name=self.host, search_mode='equal', limit=500)
        page = self.client.show_record_set_by_zone(request)
        if page.metadata is None or len(page.recordsets) != page.metadata.total_count:
            raise ValueError('Incomplete Huawei Cloud record list')
        return [r.to_dict() for r in page.recordsets if r.name.lower() == self.host]

    def create(self, item):
        body = self.dns.CreateRecordSetWithLineRequestBody(name=self.host, type='A', line=item['line'],
                                                         ttl=item['ttl'], records=item['records'], status='ENABLE', weight=1)
        getattr(self, 'progress', lambda *args: None)('write', [item['line']])
        self.client.create_record_set_with_line(self.dns.CreateRecordSetWithLineRequest(zone_id=self.zone, body=body))

    def batch(self, items, expected):
        # Recheck the complete managed set, including unchanged lines, before writing.
        before = managed_records(self.host, LINES.values(), expected)
        fresh = managed_records(self.host, LINES.values(), self.read())
        if ({line: record_state(row) for line, row in before.items()} !=
                {line: record_state(row) for line, row in fresh.items()}):
            raise SyncFailure('concurrent', 'Record changed since planning; rerun')
        rows = {r['id']: r for r in fresh.values()}
        updates = []
        for item in items:
            row = rows[item['id']]
            if row['line'] != item['line'] or row['type'] != 'A' or row['status'] != 'ACTIVE' or set(row['records']) != set(item['before']):
                raise SyncFailure('concurrent', 'Record changed since planning; rerun')
            updates.append(self.dns.BatchUpdateRecordSet(id=row['id'], ttl=item['ttl'], records=item['records'],
                                                         weight=row.get('weight'), description=row.get('description')))
        body = self.dns.BatchUpdateRecordSetWithLineRequestBody(recordsets=updates)
        getattr(self, 'progress', lambda *args: None)('write', [item['line'] for item in items])
        self.client.batch_update_record_set_with_line(self.dns.BatchUpdateRecordSetWithLineRequest(zone_id=self.zone, body=body))


def logged_changes(plan):
    """Expose only useful DNS changes, never record/zone IDs or provider metadata."""
    return [{'line': item['line'], 'before': item['before'], 'after': item['records'],
             'ttl': item['ttl']} for item in plan]


def inspect(backend, host, ttl, desired, mode, progress=None):
    """Read and validate one host before any host is allowed to write."""
    progress = progress or (lambda *args: None)
    progress('cloud_read')
    current = backend.read()
    progress('record_validation')
    plan = changes(host, ttl, desired, current)
    if mode not in {'plan', 'bootstrap'} and any(item['id'] is None for item in plan):
        raise SyncFailure('records', 'Missing record sets: run plan, then bootstrap once')
    return current, plan


def sync(backend, host, ttl, desired, mode, journal=None, progress=None, logger=None, initial=None):
    progress = progress or (lambda *args: None)
    if initial is None:
        current, plan = inspect(backend, host, ttl, desired, mode, progress)
    else:
        current, plan = initial
    if logger and plan:
        logger.event('INFO', 'dns_change_planned', changes=logged_changes(plan),
                     lines=[item['line'] for item in plan], host=host)
    if mode == 'plan':
        return plan
    if not plan:
        progress('verified')
        if journal:
            progress('snapshot_check')
            journal.check_health(current)
            progress('snapshot_ready')
        return plan
    missing = [row for row in plan if row['id'] is None]
    if missing and mode != 'bootstrap':
        raise SyncFailure('records', 'Missing record sets: run plan, then bootstrap once')
    if journal:
        progress('snapshot_before', [item['line'] for item in plan])
        journal.save_before(current)
        if logger:
            logger.event('DEBUG', 'snapshot_saved', snapshot_file=journal.attempt, host=host)
    existing = [item for item in plan if item['id'] is not None]
    if existing:
        progress('cloud_recheck', [item['line'] for item in existing])
        backend.batch(existing, current)
    for item in missing:
        # This narrows the race, but the API offers no cross-writer compare-and-set.
        progress('cloud_recheck', [item['line']])
        fresh = managed_records(host, desired, backend.read())
        if item['line'] in fresh:
            raise SyncFailure('concurrent', 'Record appeared since planning; inspect plan before retrying bootstrap')
        backend.create(item)
    progress('readback')
    for attempt in range(10):
        rows = backend.read()
        managed = [r for r in rows if r['type'] == 'A' and r['line'] in desired]
        if all(r['status'] == 'ACTIVE' for r in managed) and not changes(host, ttl, desired, rows):
            progress('verified')
            if journal:
                progress('snapshot_confirm')
                journal.confirm()
                progress('snapshot_ready')
            return plan
        if attempt < 9:
            time.sleep(2)
    raise UnconfirmedWrite('Huawei accepted the write; readback did not converge. Check plan before retrying.')


class SnapshotJournal:
    def __init__(self, directory_fd, zone, host, namespace=None):
        self.directory_fd = directory_fd
        self.zone, self.host = zone, host
        self.namespace = namespace
        self.last_name = 'last-before.json' if namespace is None else f'last-before-{namespace}.json'
        self.payload = None
        self.attempt = None

    def _snapshots(self):
        snapshots = []
        with os.scandir(self.directory_fd) as entries:
            for entry in entries:
                is_last = re.fullmatch(r'last-before(?:-[0-9a-f]{16})?\.json', entry.name)
                if not is_last and not (
                        entry.name.startswith(('before-', 'confirmed-before-', '.confirmed-'))
                        and entry.name.endswith('.json')):
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077:
                    raise ValueError('Recovery snapshots must be private regular files with one link')
                snapshots.append((entry.name, info))
        return snapshots

    def _prune_confirmed(self, preserve=None):
        # Only names produced after successful readback are eligible for deletion.
        confirmed = [item for item in self._snapshots()
                     if re.fullmatch(r'confirmed-before-(?:[0-9a-f]{16}-)?[0-9]+-[0-9a-f]{32}\.json', item[0])]
        confirmed.sort(key=lambda item: (item[0] == preserve, item[1].st_mtime_ns, item[0]), reverse=True)
        for name, _ in confirmed[SNAPSHOT_KEEP:]:
            os.unlink(name, dir_fd=self.directory_fd)
        if len(confirmed) > SNAPSHOT_KEEP:
            os.fsync(self.directory_fd)

    def _write_new(self, prefix, payload):
        if self.namespace is not None:
            prefix = f'{prefix}-{self.namespace}'
        name = f'{prefix}-{time.time_ns()}-{secrets.token_hex(16)}.json'
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(name, flags, 0o600, dir_fd=self.directory_fd)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.fsync(self.directory_fd)
        return name

    def _payload(self, current):
        return json.dumps({'zone': self.zone, 'host': self.host, 'saved_at': time.time(),
                           'records': current}, indent=2)

    def _prepare(self, current):
        payload = self._payload(current)
        self._prune_confirmed()
        snapshots = self._snapshots()
        # Reserve both the attempt and the temporary last-before replacement.
        if (len(snapshots) + 2 > SNAPSHOT_MAX_FILES or
                sum(info.st_size for _, info in snapshots) + 2 * len(payload.encode('utf-8')) > SNAPSHOT_MAX_BYTES):
            raise ValueError('Recovery snapshot limit reached; archive old unresolved snapshots before retrying')
        return payload

    def check_capacity(self, payloads):
        """Reserve a conservative two-file budget for each future write.

        A multi-host run performs all checks before writing, but each host's
        individual health check cannot see snapshots that later hosts will
        create.  Counting both the preimage and confirmed history per planned
        host prevents the second host from discovering a shared quota only
        after the first host has already changed DNS.
        """
        snapshots = self._snapshots()
        extra_files = 2 * len(payloads)
        extra_bytes = 2 * sum(len(payload.encode('utf-8')) for payload in payloads)
        if (len(snapshots) + extra_files > SNAPSHOT_MAX_FILES or
                sum(info.st_size for _, info in snapshots) + extra_bytes > SNAPSHOT_MAX_BYTES):
            raise ValueError('Recovery snapshot limit reached; archive old unresolved snapshots before retrying')

    def check_health(self, current):
        # A no-op is healthy only if recovery storage is usable too. This temporary
        # preimage is never promoted and never replaces the last successful backup.
        payload = self._prepare(current)
        name = self._write_new('.confirmed', payload)
        os.unlink(name, dir_fd=self.directory_fd)
        os.fsync(self.directory_fd)

    def save_before(self, current):
        payload = self._prepare(current)
        self.attempt = self._write_new('before', payload)
        self.payload = payload

    def confirm(self):
        if self.payload is None:
            raise RuntimeError('No prepared recovery snapshot')
        name = self._write_new('.confirmed', self.payload)
        try:
            os.replace(name, self.last_name, src_dir_fd=self.directory_fd, dst_dir_fd=self.directory_fd)
            os.fsync(self.directory_fd)
        finally:
            try:
                os.unlink(name, dir_fd=self.directory_fd)
            except FileNotFoundError:
                pass
        confirmed = f'confirmed-{self.attempt}'
        os.rename(self.attempt, confirmed, src_dir_fd=self.directory_fd, dst_dir_fd=self.directory_fd)
        os.fsync(self.directory_fd)
        self._prune_confirmed(preserve=confirmed)


@contextmanager
def locked_state():
    configured = os.getenv('DNS_STATE_DIR', DEFAULT_STATE_DIR)
    folder = Path(configured)
    if not configured.strip() or not folder.is_absolute():
        raise ValueError('DNS_STATE_DIR must be a nonempty absolute path')
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # systemd's StateDirectory may be reached through its /var/lib/private symlink.
    directory_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        if stat.S_IMODE(os.fstat(directory_fd).st_mode) & 0o077:
            raise ValueError('State directory must have mode 0700')
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open('sync.lock', flags, 0o600, dir_fd=directory_fd)
        with os.fdopen(fd, 'r+') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError('State lock must be a private regular file with one link')
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield directory_fd
    finally:
        os.close(directory_fd)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['feed', 'plan', 'bootstrap', 'apply'], nargs='?', default='plan')
    mode = parser.parse_args().mode
    reporter = Reporter(mode)
    logger = AppLogger('sync', mode=mode, run_id=reporter.run_id)
    trace = RunTrace(reporter, logger)
    started = time.monotonic()
    logger.event('INFO', 'sync_started')
    try:
        _execute(mode, trace)
    except (Exception, DeadlineExceeded) as exc:
        category = categorize_failure(exc, trace)
        if trace.host:
            trace._notify_host()
        else:
            # Preserve the real early failure stage in the durable run too.
            # Reporter is best effort and remains disabled for read-only modes.
            reporter.phase(trace.stage, trace.lines)
        reporter.failure(category)
        failure_fields = {'result': 'failed', 'category': category, 'stage': trace.stage,
                          'lines': trace.lines,
                          'duration_ms': max(0, int((time.monotonic() - started) * 1000)),
                          'write_started': trace.write_started, 'dns_verified': trace.dns_verified,
                          **trace.source_fields, **safe_error_fields(exc)}
        if trace.host:
            failure_fields['host'] = trace.host
        logger.event('ERROR', 'sync_failed', **failure_fields)
        # Leave the original exception type intact for callers and tests, while
        # supplying the CLI a safe category rather than exposing SDK responses.
        try:
            exc.alert_category = category
        except Exception:
            pass
        raise
    else:
        if not trace.host_plans:
            reporter.success(checked=trace.checked)
        result = ('validated' if mode == 'feed' else 'preview' if mode == 'plan'
                  else 'updated' if trace.plan else 'no_change')
        fields = {'result': result,
                  'duration_ms': max(0, int((time.monotonic() - started) * 1000)),
                  'changes': logged_changes(trace.plan), 'lines': trace.lines,
                  'write_started': trace.write_started, 'dns_verified': trace.dns_verified,
                  **trace.source_fields}
        if trace.host:
            fields['host'] = trace.host
        if len(trace.host_plans) > 1:
            fields['hosts'] = [host for host, _ in trace.host_plans]
            fields['host_changes'] = [{'host': host, 'changes': logged_changes(items)}
                                      for host, items in trace.host_plans]
            fields.pop('changes', None)
        logger.event('INFO', 'sync_finished', **fields)


def _execute(mode, trace):
    # Apply/bootstrap defer durable Reporter state until a managed host enters
    # its actual execution path.  This prevents a preflight failure on the
    # second host from leaving an earlier host's implicit run as ``running``.
    record = mode not in {'apply', 'bootstrap'}
    trace.phase('source_fetch', record=record)
    raw = fetch(SOURCE)
    trace.phase('source_parse', record=record)
    doc = json.loads(raw)
    trace.phase('ranges_fetch', record=record)
    raw_ranges = fetch(RANGES)
    trace.phase('ranges_parse', record=record)
    networks = [IPv4Network(v) for v in raw_ranges.splitlines() if v.strip()]
    trace.phase('source_validate', record=record)
    desired = validate_source(doc, networks, time.time())
    stamp = source_timestamp(doc)
    trace.source_fields = {'source_time': stamp,
                           'source_age_seconds': int(time.time() - stamp),
                           'address_counts': {line: len(values) for line, values in desired.items()}}
    trace.phase('source_valid', record=record)
    trace.logger.event('DEBUG', 'source_validated', **trace.source_fields)
    if mode == 'feed':
        print(json.dumps({'updated': stamp, 'lines': desired}, indent=2))
        return
    trace.phase('config', record=record)
    hosts = configured_hosts()
    zone = os.environ['DNS_ZONE_ID']
    ttl = int(os.getenv('DNS_TTL', '300'))
    if not re.fullmatch('[0-9a-fA-F]{32}', zone) or not 1 <= ttl <= 2147483647:
        raise SyncFailure('config', 'Invalid zone ID or TTL')
    backends = []
    for host in hosts:
        # Bind SDK construction failures to the hostname whose client failed.
        trace.begin_host(host, notify=False)
        trace.phase('cloud_client', record=record)
        backends.append(Huawei(zone, host))
    for backend in backends:
        backend.progress = trace.phase
    trace.phase('configured', record=record)
    host_plans = []
    if mode == 'plan':
        for host, backend in zip(hosts, backends):
            trace.begin_host(host)
            items = sync(backend, host, ttl, desired, mode,
                         progress=trace.phase, logger=trace.logger)
            host_plans.append((host, items))
            trace.end_host(items, mode)
    else:
        trace.phase('lock', record=False)
        with locked_state() as directory_fd:
            prepared = []
            # Complete all reads, record validation and snapshot capacity checks
            # before the first host is allowed to write.  This prevents a known
            # second-host configuration/storage failure from leaving a partial
            # two-host update.
            for host, backend in zip(hosts, backends):
                trace.begin_host(host, notify=False)
                namespace = None if len(hosts) == 1 else hashlib.sha256(host.encode()).hexdigest()[:16]
                journal = SnapshotJournal(directory_fd, zone, host, namespace)
                initial = inspect(
                    backend, host, ttl, desired, mode,
                    progress=lambda stage, lines=(): trace.phase(stage, lines, record=False))
                # Check recovery storage even when this host is already in
                # the desired state.  The normal no-change path performs the
                # same health check, and deferring it would let an earlier
                # host write before a later host's unusable snapshot store is
                # detected.
                trace.phase('snapshot_check', record=False)
                capacity_payload = journal._prepare(initial[0])
                prepared.append((host, backend, journal, initial, capacity_payload))
            planned_payloads = [payload for _, _, _, initial, payload in prepared if initial[1]]
            if prepared:
                trace.phase('snapshot_check', record=False)
                prepared[0][2].check_capacity(planned_payloads)
            for host, backend, journal, initial, _ in prepared:
                trace.begin_host(host, notify=False)
                trace.phase('snapshot_check', record=False)
                journal.check_health(initial[0])
                trace.phase('snapshot_ready', record=False)
            for host, backend, journal, initial, _ in prepared:
                trace.begin_host(host)
                items = sync(backend, host, ttl, desired, mode, journal,
                             progress=trace.phase, logger=trace.logger, initial=initial)
                host_plans.append((host, items))
                trace.end_host(items, mode)
    plan = [item for _, items in host_plans for item in items]
    trace.plan = plan
    trace.host_plans = host_plans
    if len(host_plans) == 1:
        host, items = host_plans[0]
        output = {'mode': mode, 'host': host, 'changes': items}
    else:
        output = {'mode': mode, 'hosts': [host for host, _ in host_plans],
                  'changes': [{'host': host, 'changes': items} for host, items in host_plans]}
    print(json.dumps(output, indent=2))


if __name__ == '__main__':
    try:
        with deadline():
            main()
    except (Exception, DeadlineExceeded) as exc:
        category = getattr(exc, 'alert_category', 'internal')
        print(f'Error: {category}; {type(exc).__name__}. See README troubleshooting and alert state.', file=sys.stderr)
        sys.exit(1)
