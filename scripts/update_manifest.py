#!/usr/bin/env python3
"""Refresh an ELF-only payload catalog from explicitly configured GitHub releases."""

from datetime import datetime
import argparse
import fnmatch
import hashlib
import io
import json
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import time
import zipfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen


MIRROR_TAG = 'payloads-mirror'
MAX_ARCHIVE_ELF_SIZE = 256 * 1024 * 1024


def valid_repository(value):
    return (isinstance(value, str)
            and re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+', value)
            and value.split('/')[1] not in {'.', '..'})


def validate_config(config: dict) -> list[dict]:
    if not isinstance(config.get('name'), str) or not config['name'].strip():
        raise ValueError('Catalog name must be a nonempty string')
    if not valid_repository(config.get('mirror_repository')):
        raise ValueError('mirror_repository must be owner/repository')
    entries = config.get('payloads')
    if not isinstance(entries, list) or not entries:
        raise ValueError('Configure at least one ELF payload')
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('Each payload must be an object')
        identity = entry.get('id', '')
        if not isinstance(identity, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,47}', identity):
            raise ValueError('Payload ids must contain only lowercase letters, digits and hyphens')
        if identity in seen:
            raise ValueError(f'Duplicate payload id: {identity}')
        seen.add(identity)
        if not valid_repository(entry.get('repository')):
            raise ValueError(f'{identity}: repository must be owner/repository')
        if type(entry.get('include_prereleases')) is not bool:
            raise ValueError(f'{identity}: include_prereleases must explicitly be true or false')
        pattern = entry.get('asset_pattern', '')
        member = entry.get('archive_member')
        if member is not None:
            if (not isinstance(member, str) or not member
                    or '/' in member or '\\' in member
                    or not member.lower().endswith('.elf')):
                raise ValueError(f'{identity}: archive_member must name an ELF file inside the archive')
            if (not isinstance(pattern, str) or not pattern.lower().endswith('.zip')
                    or '/' in pattern or '\\' in pattern):
                raise ValueError(f'{identity}: asset_pattern must select ZIP archives when archive_member is set')
        elif (not isinstance(pattern, str) or not pattern.lower().endswith('.elf')
                or '/' in pattern or '\\' in pattern):
            raise ValueError(f'{identity}: asset_pattern must select ELF filenames only')
        for field in ('name', 'description', 'category'):
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                raise ValueError(f'{identity}: {field} must be a nonempty string')
    return entries


def select_release(releases: list[dict], include_prereleases: bool) -> dict:
    eligible = [r for r in releases if not r.get('draft')
                and (include_prereleases or not r.get('prerelease'))]
    if not eligible:
        raise ValueError('No eligible published release')
    def published(release):
        stamp = release.get('published_at')
        if not stamp:
            raise ValueError('Published release is missing published_at')
        parsed = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError('Release publication must include a timezone')
        return parsed
    return max(eligible, key=published)


def select_asset(release: dict, pattern: str, archive_member: str | None = None) -> dict:
    suffix = '.zip' if archive_member else '.elf'
    matches = [a for a in release.get('assets', [])
               if a.get('state') == 'uploaded' and a.get('name', '').lower().endswith(suffix)
               and fnmatch.fnmatchcase(a['name'].lower(), pattern.lower())]
    if len(matches) != 1:
        raise ValueError(f"{release['tag_name']}: expected exactly one uploaded {suffix.upper()} matching {pattern!r}; found {len(matches)}")
    return matches[0]


def extract_elf(archive: bytes, member: str) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            matches = [info for info in bundle.infolist() if info.filename == member]
            if len(matches) != 1:
                raise ValueError(f'Archive must contain exactly one {member!r}; found {len(matches)}')
            info = matches[0]
            if info.is_dir() or info.file_size > MAX_ARCHIVE_ELF_SIZE:
                raise ValueError(f'Archive member {member!r} is not a usable ELF file')
            return bundle.read(info)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as error:
        raise ValueError(f'Download is not a readable ZIP archive: {error}') from error


def validate_elf(data: bytes) -> None:
    if len(data) < 64 or data[:7] != b'\x7fELF\x02\x01\x01':
        raise ValueError('Download is not a little-endian ELF64 payload')
    (_, kind, machine, version, entry, phoff, _, _, ehsize,
     phentsize, phnum, _, _, _) = struct.unpack_from('<16sHHIQQQIHHHHHH', data)
    if kind not in {2, 3} or machine != 62 or version != 1 or ehsize != 64:
        raise ValueError('Invalid x86-64 executable/shared-object ELF header')
    if phentsize != 56 or not phnum or phoff < 64 or phoff + phentsize * phnum > len(data):
        raise ValueError('Invalid or truncated ELF program-header table')
    executable_entry = False
    for index in range(phnum):
        (segment_type, flags, offset, address, _, filesz, memsz,
         alignment) = struct.unpack_from('<IIQQQQQQ', data, phoff + phentsize * index)
        if offset + filesz > len(data):
            raise ValueError('ELF segment extends beyond the downloaded file')
        if segment_type == 1:  # PT_LOAD
            if filesz > memsz or address + memsz > 2 ** 64:
                raise ValueError('Invalid ELF load-segment memory bounds')
            if alignment > 1 and (alignment & (alignment - 1) or offset % alignment != address % alignment):
                raise ValueError('Invalid ELF load-segment alignment')
            if flags & 1 and address <= entry < address + filesz:
                executable_entry = True
    if not executable_entry:
        raise ValueError('ELF entry point is not inside an executable load segment')


class GitHub:
    def __init__(self, token: str = ''):
        self.token = token

    def request(self, method, path, body=None, *, upload=False):
        host = 'https://uploads.github.com' if upload else 'https://api.github.com'
        headers = {'Accept': 'application/vnd.github+json',
                   'User-Agent': 'pldmgr-manifest', 'X-GitHub-Api-Version': '2022-11-28'}
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        if isinstance(body, bytes):
            data = body
            headers['Content-Type'] = 'application/octet-stream'
        elif body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        else:
            data = None
        for attempt in range(3):
            try:
                with urlopen(Request(host + path, data=data, headers=headers, method=method), timeout=120) as response:
                    return json.load(response)
            except HTTPError as error:
                if method != 'GET' or error.code not in {429, 500, 502, 503, 504} or attempt == 2:
                    raise
                error.close()
            except URLError:
                if method != 'GET' or attempt == 2:
                    raise
            time.sleep(2 ** attempt)

    def pages(self, path):
        items = []
        for page in range(1, 10001):
            batch = self.request('GET', f'{path}?per_page=100&page={page}')
            if not isinstance(batch, list):
                raise ValueError(f'Expected a paginated GitHub list at {path}')
            items.extend(batch)
            if len(batch) < 100:
                return items
        raise ValueError(f'GitHub pagination exceeded its safety limit: {path}')

    def releases(self, repository: str) -> list[dict]:
        return self.pages(f'/repos/{repository}/releases')

    def download(self, url: str) -> bytes:
        parsed = urlparse(url)
        if parsed.scheme != 'https' or parsed.hostname != 'github.com':
            raise ValueError('Asset downloads must use HTTPS GitHub release URLs')
        # Public downloads never receive the API token, including on redirects.
        request = Request(url, headers={'User-Agent': 'pldmgr-manifest'})
        with urlopen(request, timeout=180) as response:
            return response.read()

    def mirror(self, repository: str, tag: str, files: dict[str, bytes]) -> None:
        if not self.token:
            raise ValueError('Publishing requires GITHUB_TOKEN')
        root = f'/repos/{repository}'
        try:
            release = self.request('GET', root + '/releases/tags/' + quote(tag, safe=''))
        except HTTPError as error:
            if error.code != 404:
                raise
            error.close()
            release = self.request('POST', root + '/releases', {
                'tag_name': tag, 'name': 'PS5 Payloads Mirror',
                'body': 'Verified ELF files referenced by payloads.json. Managed automatically.',
                'draft': False, 'prerelease': False, 'make_latest': 'false',
            })
        if release.get('draft') or release.get('prerelease'):
            raise ValueError('The mirror release must be published and not a prerelease')
        asset_path = f"{root}/releases/{release['id']}/assets"
        existing = {a['name']: a for a in self.pages(asset_path)}
        for filename, data in files.items():
            checksum = hashlib.sha256(data).hexdigest()
            if filename in existing:
                item = existing[filename]
                if (item.get('state') != 'uploaded' or item.get('size') != len(data)
                        or hashlib.sha256(self.download(item['browser_download_url'])).hexdigest() != checksum):
                    raise ValueError(f'Existing mirror asset is incomplete or corrupt: {filename}')
                continue
            item = self.request('POST', asset_path + '?' + urlencode({'name': filename}), data, upload=True)
            if item.get('state') != 'uploaded' or item.get('size') != len(data):
                raise ValueError(f'Mirror upload did not complete: {filename}')
            digest = item.get('digest')
            if digest:
                if digest != 'sha256:' + checksum:
                    raise ValueError(f'Mirror upload digest mismatch: {filename}')
            elif hashlib.sha256(self.download(item['browser_download_url'])).hexdigest() != checksum:
                raise ValueError(f'Mirror upload verification failed: {filename}')


def update(config: dict, client: GitHub, output: Path, publish: bool) -> dict:
    entries = validate_config(config)
    result = {'name': config['name'], 'icons_url': 'icons.json', 'payloads': []}
    files = {}
    for entry in entries:
        repository = entry['repository']
        release = select_release(client.releases(repository), entry['include_prereleases'])
        member = entry.get('archive_member')
        asset = select_asset(release, entry['asset_pattern'], member)
        source_url = asset['browser_download_url']
        data = client.download(source_url)
        if len(data) != asset.get('size'):
            raise ValueError(f"{entry['id']}: download size does not match GitHub metadata")
        download_checksum = hashlib.sha256(data).hexdigest()
        if asset.get('digest') and asset['digest'] != 'sha256:' + download_checksum:
            raise ValueError(f"{entry['id']}: upstream SHA-256 digest mismatch")
        if member:
            data = extract_elf(data, member)
        try:
            validate_elf(data)
        except ValueError as error:
            raise ValueError(f"{entry['id']}: {error}") from error
        checksum = hashlib.sha256(data).hexdigest()
        version = release['tag_name']
        if not isinstance(version, str) or not version:
            raise ValueError(f"{entry['id']}: release has no version tag")
        filename = member or asset['name']
        url = source_url
        if publish:
            safe_version = re.sub(r'[^A-Za-z0-9._-]', '_', version)[:64]
            filename = f"{entry['id']}_{safe_version}_{checksum}.elf"
            files[filename] = data
            url = f"https://github.com/{config['mirror_repository']}/releases/download/{MIRROR_TAG}/{quote(filename, safe='')}"
        item = {key: entry[key] for key in ('id', 'name', 'description', 'category')}
        item.update(filename=filename, url=url,
                    source=f'https://github.com/{repository}/releases', source_direct=source_url,
                    last_update=datetime.fromisoformat(release['published_at'].replace('Z', '+00:00')).date().isoformat(),
                    version=version, checksum=checksum, prerelease=bool(release.get('prerelease')))
        if entry.get('icon_key'):
            item['icon_key'] = entry['icon_key']
        result['payloads'].append(item)
        print(f"Verified {entry['id']} {version}: {len(data)} bytes, SHA-256 {checksum}", flush=True)
    # No manifest is written, or remote file uploaded, until every source verifies.
    if publish:
        client.mirror(config['mirror_repository'], MIRROR_TAG, files)
    serialized = (json.dumps(result, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    output = Path(output)
    if output.exists() and output.read_bytes() == serialized:
        return result
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(serialized)
        temporary.chmod(0o644)
        temporary.replace(output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path('repos.json'))
    parser.add_argument('--output', type=Path,
                        help='Staging file consumed by build_catalog (default: .preview/personal.json)')
    parser.add_argument('--repository', help='Override the mirror owner/repository (useful in forks)')
    parser.add_argument('--publish', action='store_true', help='Upload mirror assets while staging the personal ELF list')
    args = parser.parse_args()
    token = os.environ.get('GITHUB_TOKEN', '')
    if args.publish and not token:
        parser.error('--publish requires GITHUB_TOKEN with contents:write')
    try:
        config = json.loads(args.config.read_text(encoding='utf-8'))
        if args.repository:
            config['mirror_repository'] = args.repository
        output = args.output or Path('.preview/personal.json')
        update(config, GitHub(token), output, args.publish)
        print(f'Wrote verified catalog: {output}')
    except (ValueError, KeyError, TypeError, OSError, URLError) as error:
        print(f'Update failed: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
