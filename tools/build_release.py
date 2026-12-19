#!/usr/bin/env python3
"""Build credential-free source packages from a clean, tagged Git commit."""
import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tarfile
import tempfile
import time
import zipfile


# These files define a runnable release.  Git attributes are still allowed to
# exclude local data and optional project files, but they must not be able to
# silently remove the synchronizer, its notification worker, or deployment
# metadata from an otherwise successful package.
REQUIRED_FILES = frozenset({
    '.env.example', '.gitattributes', '.gitignore', 'CHANGELOG.md', 'README.md',
    'VERSION', 'requirements.in', 'requirements.txt',
    'cf_isp_dns.py', 'cf_dns_alerts.py', 'cf_dns_logging.py',
    'deploy/cf-isp-dns.service', 'deploy/cf-isp-dns.timer',
    'deploy/cf-isp-dns-alert.service',
    'deploy/cf-isp-dns-alert-failure.service',
    'deploy/cf-isp-dns-alert.timer', 'deploy/cf-isp-dns.logrotate',
    'tools/build_release.py',
})


def git(repo, *args):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True)
    if result.returncode:
        raise ValueError('Required Git command failed; check the repository and release tag')
    return result.stdout


def require_clean(repo):
    if git(repo, 'status', '--porcelain=v1', '--untracked-files=all', '-z'):
        raise ValueError('Commit all source changes before building a release')


def permitted_path(name):
    path = PurePosixPath(name)
    # A backslash is a literal character in POSIX Git paths, but many archive
    # extractors treat it as a separator.  Reject it to keep the package safe
    # when it is unpacked on a different platform.
    if (path.is_absolute() or '..' in path.parts or str(path) != name or
            '\\' in name or not path.parts):
        return False
    if name == '.env.example':
        return True
    for part in path.parts:
        value = part.lower()
        if (value in {'.git', '.state', '.alert-state', 'cf-isp-dns-alerts', '.venv', '__pycache__', '.ds_store', 'logs'} or
                re.search(r'\.log(?:$|[.-])', value) or
                value in {'last-before.json', 'sync.lock', 'alerts.json', 'alerts.lock', 'delivery.lock'} or
                (value.startswith('.alerts-') and value.endswith('.tmp')) or
                re.fullmatch(r'(?:before-|confirmed-before-|\.confirmed-).*\.json', value) or
                value == '.env' or value.startswith('.env.') or
                value.endswith(('.env', '.pem', '.key', '.pyc', '.pyo')) or
                (value.startswith('credentials') and value.endswith('.csv'))):
            return False
    return name != 'RELEASE.json'


def source_files(repo, commit):
    files = {}
    raw = git(repo, 'archive', '--format=tar', commit)
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        for item in archive:
            name = item.name.rstrip('/') if item.isdir() else item.name
            if not permitted_path(name) or not (item.isfile() or item.isdir()):
                raise ValueError('Archive contains a forbidden path or non-regular file')
            if item.isdir():
                continue
            if name in files:
                raise ValueError('Archive contains duplicate file paths')
            data = archive.extractfile(item).read()
            if name == '.env.example':
                for line in data.decode('utf-8').splitlines():
                    key, sep, value = line.partition('=')
                    if (sep and not key.lstrip().startswith('#') and
                            re.search(r'(ACCESS_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY|CREDENTIAL|CHAT_ID|MESSAGE_THREAD_ID)', key, re.I) and
                            value.strip() not in {'', '""', "''"}):
                        raise ValueError('Credential fields in .env.example must be empty')
            files[name] = (data, 0o755 if item.mode & 0o111 else 0o644)
    missing = sorted(REQUIRED_FILES - files.keys())
    if missing:
        raise ValueError('Source archive is missing required files: ' + ', '.join(missing))
    return files


def build_release(repo, output_dir):
    repo, output_dir = Path(repo).resolve(), Path(output_dir).resolve()
    if output_dir.is_relative_to(repo):
        raise ValueError('Release output must be outside the source repository')
    require_clean(repo)
    commit = git(repo, 'rev-parse', 'HEAD').decode().strip()
    version = git(repo, 'show', f'{commit}:VERSION').decode().strip()
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
        raise ValueError('VERSION must contain a numeric major.minor.patch version')
    tag_commit = git(repo, 'rev-parse', f'refs/tags/v{version}^{{commit}}').decode().strip()
    if tag_commit != commit:
        raise ValueError('The version tag must point to HEAD')
    files = source_files(repo, commit)
    if files.get('VERSION', (b'',))[0].decode().strip() != version:
        raise ValueError('Source archive must include the matching VERSION file')
    manifest = {'version': version, 'git_commit': commit,
                'files': {name: hashlib.sha256(data).hexdigest()
                          for name, (data, _) in sorted(files.items())}}
    files['RELEASE.json'] = ((json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode(), 0o644)
    timestamp = int(git(repo, 'show', '-s', '--format=%ct', commit).decode().strip())
    basename = f'cf-isp-dns-v{version}'
    names = [basename + suffix for suffix in ('.zip', '.tar.gz', '.SHA256SUMS')]
    output_dir.mkdir(parents=True, exist_ok=True)
    if any(os.path.lexists(output_dir / name) for name in names):
        raise ValueError('Release files already exist; refusing to overwrite a version')
    with tempfile.TemporaryDirectory(prefix='.cf-isp-dns-release-', dir=output_dir) as temporary:
        stage = Path(temporary)
        with zipfile.ZipFile(stage / names[0], 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.comment = commit.encode('ascii')
            zip_time = time.gmtime(max(timestamp, 315532800))[:6]
            for name, (data, mode) in sorted(files.items()):
                item = zipfile.ZipInfo('cf-isp-dns/' + name, zip_time)
                item.create_system = 3
                item.external_attr = (stat.S_IFREG | mode) << 16
                item.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(item, data)
        with (stage / names[1]).open('wb') as handle:
            with gzip.GzipFile(filename='', mode='wb', fileobj=handle, mtime=timestamp) as compressed:
                with tarfile.open(fileobj=compressed, mode='w', format=tarfile.PAX_FORMAT) as archive:
                    for name, (data, mode) in sorted(files.items()):
                        item = tarfile.TarInfo('cf-isp-dns/' + name)
                        item.size, item.mode, item.mtime = len(data), mode, timestamp
                        archive.addfile(item, io.BytesIO(data))
        sums = ''.join(f'{hashlib.sha256((stage / name).read_bytes()).hexdigest()}  {name}\n'
                       for name in names[:2])
        (stage / names[2]).write_text(sums, encoding='utf-8')
        require_clean(repo)
        if (git(repo, 'rev-parse', 'HEAD').decode().strip() != commit or
                git(repo, 'rev-parse', f'refs/tags/v{version}^{{commit}}').decode().strip() != commit):
            raise ValueError('HEAD or the version tag changed during the release build')
        published = []
        try:
            for name in names:
                # link() creates exclusively, even if another publisher won the race.
                os.link(stage / name, output_dir / name)
                published.append(output_dir / name)
        except BaseException:
            for path in published:
                path.unlink()
            raise
    return [output_dir / name for name in names]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    try:
        paths = build_release(Path(__file__).resolve().parents[1], args.output_dir)
    except (ValueError, OSError, UnicodeError, tarfile.TarError) as exc:
        parser.exit(1, f'Error: {exc}\n')
    for path in paths:
        print(path)


if __name__ == '__main__':
    main()
