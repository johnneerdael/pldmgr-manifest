import copy
import hashlib
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
import zipfile

from scripts import update_manifest as updater


def release(tag, date, *, prerelease=False, draft=False, names=('payload.elf',)):
    return {
        'tag_name': tag, 'published_at': date, 'prerelease': prerelease,
        'draft': draft, 'name': 'A beta title is not a prerelease flag',
        'assets': [
            {'name': name, 'state': 'uploaded', 'size': 8,
             'browser_download_url': f'https://github.com/example/tool/releases/download/{tag}/{name}',
             'digest': None}
            for name in names
        ],
    }


def config():
    return {
        'name': 'Personal PS5 Payloads',
        'mirror_repository': 'johnneerdael/pldmgr-manifest',
        'payloads': [
            {'id': 'tool', 'name': 'Tool', 'repository': 'example/tool',
             'include_prereleases': False, 'asset_pattern': 'payload.elf',
             'description': 'Example tool', 'category': 'Utilities & Tools'},
        ],
    }


def archive(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as bundle:
        for name, data in files.items():
            bundle.writestr(name, data)
    return buffer.getvalue()


def archive_config():
    data = config()
    data['payloads'][0].update(asset_pattern='tool-*.zip', archive_member='payload.elf')
    return data


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.old = release('v1', '2026-01-01T10:00:00Z')
        self.new = release('v2', '2026-02-01T10:00:00Z')
        self.beta = release('v3-beta', '2026-03-01T10:00:00Z', prerelease=True)
        self.draft = release('v4', '2026-04-01T10:00:00Z', draft=True)

    def test_stable_policy_ignores_drafts_and_prereleases(self):
        chosen = updater.select_release([self.beta, self.old, self.draft, self.new], False)
        self.assertEqual(chosen['tag_name'], 'v2')

    def test_prerelease_policy_chooses_newest_publication(self):
        chosen = updater.select_release([self.beta, self.old, self.draft, self.new], True)
        self.assertEqual(chosen['tag_name'], 'v3-beta')

    def test_stable_policy_uses_flag_not_beta_title(self):
        self.assertEqual(updater.select_release([self.new], False)['tag_name'], 'v2')

    def test_no_eligible_release_fails(self):
        with self.assertRaises(ValueError):
            updater.select_release([self.beta, self.draft], False)

    def test_missing_publication_date_fails(self):
        self.new['published_at'] = None
        with self.assertRaises(ValueError):
            updater.select_release([self.new], False)

    def test_asset_pattern_selects_elf_not_sidecar_or_zip(self):
        item = release('v1', '2026-01-01T00:00:00Z', names=('payload.elf.sha256', 'tool.zip', 'payload.elf'))
        self.assertEqual(updater.select_asset(item, '*.elf')['name'], 'payload.elf')

    def test_archive_pattern_selects_zip_not_sidecar(self):
        item = release('v1', '2026-01-01T00:00:00Z', names=('tool.zip.sha256', 'tool.zip'))
        self.assertEqual(updater.select_asset(item, 'tool*.zip', 'payload.elf')['name'], 'tool.zip')

    def test_ambiguous_or_missing_archive_fails(self):
        for names in [('a.zip', 'b.zip'), ('tool.elf',), ()]:
            with self.subTest(names=names), self.assertRaises(ValueError):
                updater.select_asset(release('v1', '2026-01-01T00:00:00Z', names=names), '*.zip', 'payload.elf')

    def test_ambiguous_or_missing_elf_fails(self):
        for names in [('a.elf', 'b.elf'), ('tool.zip',), ()]:
            with self.subTest(names=names), self.assertRaises(ValueError):
                updater.select_asset(release('v1', '2026-01-01T00:00:00Z', names=names), '*.elf')

    def test_pending_asset_fails(self):
        self.new['assets'][0]['state'] = 'starter'
        with self.assertRaises(ValueError):
            updater.select_asset(self.new, '*.elf')

    def test_latest_release_without_elf_does_not_fall_back(self):
        self.new['assets'] = []
        chosen = updater.select_release([self.old, self.new], False)
        with self.assertRaises(ValueError):
            updater.select_asset(chosen, '*.elf')


class ConfigTests(unittest.TestCase):
    def test_valid_config(self):
        self.assertEqual(updater.validate_config(config())[0]['repository'], 'example/tool')

    def test_valid_archive_config(self):
        entry = updater.validate_config(archive_config())[0]
        self.assertEqual(entry['archive_member'], 'payload.elf')

    def test_invalid_archive_config_fails(self):
        for field, value in [('archive_member', '../payload.elf'),
                             ('archive_member', 'payload.bin'),
                             ('archive_member', ''),
                             ('asset_pattern', '*.elf'),
                             ('asset_pattern', '../*.zip')]:
            data = archive_config()
            data['payloads'][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                updater.validate_config(data)

    def test_duplicate_ids_fail(self):
        data = config()
        data['payloads'].append(copy.deepcopy(data['payloads'][0]))
        with self.assertRaises(ValueError):
            updater.validate_config(data)

    def test_unsafe_or_empty_inputs_fail(self):
        for field, value in [('id', '../tool'), ('repository', '../tool'),
                             ('include_prereleases', 'false'), ('asset_pattern', '*.zip'),
                             ('asset_pattern', '../*.elf'), ('name', '')]:
            data = config()
            data['payloads'][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                updater.validate_config(data)

    def test_missing_policy_is_not_implicitly_prerelease_enabled(self):
        data = config()
        del data['payloads'][0]['include_prereleases']
        with self.assertRaises(ValueError):
            updater.validate_config(data)

    def test_empty_list_fails(self):
        data = config()
        data['payloads'] = []
        with self.assertRaises(ValueError):
            updater.validate_config(data)


# A minimal ELF64 ET_DYN for x86-64 with one executable PT_LOAD segment.
ELF = (struct.pack('<16sHHIQQQIHHHHHH', b'\x7fELF\x02\x01\x01' + bytes(9),
                   3, 62, 1, 0x1000, 64, 0, 0, 64, 56, 1, 0, 0, 0)
       + struct.pack('<IIQQQQQQ', 1, 5, 120, 0x1000, 0x1000, 16, 16, 1)
       + b'\x90' * 15 + b'\xc3')


class SourceClient:
    """Only the remote boundary is simulated; update and filesystem writes are real."""
    def __init__(self):
        self.items = [release('v2', '2026-02-01T10:00:00Z')]
        self.items[0]['assets'][0]['size'] = len(ELF)
        self.data = ELF
        self.fail_upload = False
        self.uploaded = {}

    def releases(self, repository):
        if repository == 'example/broken':
            raise RuntimeError('upstream unavailable')
        return self.items

    def download(self, url):
        return self.data

    def mirror(self, repository, tag, files):
        if self.fail_upload:
            raise RuntimeError('upload failed')
        self.uploaded.update(files)


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = Path(self.directory.name) / 'manifest.json'
        self.client = SourceClient()

    def test_archive_member_is_extracted_and_published_as_the_elf(self):
        packaged = archive({'README.txt': b'notes', 'payload.elf': ELF})
        self.client.data = packaged
        self.client.items[0]['assets'][0].update(
            name='tool-v2.zip', size=len(packaged),
            digest='sha256:' + hashlib.sha256(packaged).hexdigest(),
            browser_download_url='https://github.com/example/tool/releases/download/v2/tool-v2.zip')
        preview = updater.update(archive_config(), self.client, self.output, False)['payloads'][0]
        self.assertEqual(preview['filename'], 'payload.elf')
        self.assertEqual(preview['checksum'], hashlib.sha256(ELF).hexdigest())
        self.assertTrue(preview['source_direct'].endswith('/tool-v2.zip'))
        item = updater.update(archive_config(), self.client, self.output, True)['payloads'][0]
        self.assertIn(hashlib.sha256(ELF).hexdigest(), item['filename'])
        self.assertEqual(self.client.uploaded[item['filename']], ELF)

    def test_archive_digest_mismatch_fails(self):
        packaged = archive({'payload.elf': ELF})
        self.client.data = packaged
        self.client.items[0]['assets'][0].update(
            name='tool-v2.zip', size=len(packaged), digest='sha256:' + '0' * 64)
        with self.assertRaises(ValueError):
            updater.update(archive_config(), self.client, self.output, True)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.client.uploaded, {})

    def test_archive_member_without_a_valid_elf_fails(self):
        self.client.items[0]['assets'][0]['name'] = 'tool-v2.zip'
        for packaged in [archive({'README.txt': b'notes'}),
                         archive({'payload.elf': b'not an ELF'})]:
            self.client.data = packaged
            self.client.items[0]['assets'][0]['size'] = len(packaged)
            with self.subTest(size=len(packaged)), self.assertRaises(ValueError):
                updater.update(archive_config(), self.client, self.output, True)
            self.assertFalse(self.output.exists())
            self.assertEqual(self.client.uploaded, {})

    def test_preview_outputs_verified_metadata_and_upstream_url(self):
        result = updater.update(config(), self.client, self.output, False)
        item = result['payloads'][0]
        self.assertEqual(result['name'], 'Personal PS5 Payloads')
        self.assertEqual(result['icons_url'], 'icons.json')
        self.assertEqual(item['source'], 'https://github.com/example/tool/releases')
        self.assertEqual(item['url'], 'https://github.com/example/tool/releases/download/v2/payload.elf')
        self.assertEqual(item['source_direct'], item['url'])
        self.assertEqual(item['version'], 'v2')
        self.assertEqual(item['last_update'], '2026-02-01')
        self.assertEqual(item['checksum'], hashlib.sha256(ELF).hexdigest())
        self.assertEqual(item['filename'], 'payload.elf')
        self.assertFalse(item['prerelease'])
        self.assertEqual(json.loads(self.output.read_text()), result)
        self.assertEqual(self.client.uploaded, {})

    def test_publish_uses_mirror_urls_and_content_specific_filenames(self):
        first = updater.update(config(), self.client, self.output, True)['payloads'][0]
        self.assertTrue(first['url'].startswith('https://github.com/johnneerdael/pldmgr-manifest/releases/download/payloads-mirror/'))
        self.assertEqual(self.client.uploaded[first['filename']], ELF)
        self.assertIn('v2', first['filename'])
        self.assertIn(hashlib.sha256(ELF).hexdigest(), first['filename'])
        self.client.data = ELF[:-1] + b'X'
        second = updater.update(config(), self.client, self.output, True)['payloads'][0]
        self.assertNotEqual(first['filename'], second['filename'])
        self.assertEqual(self.client.uploaded[first['filename']], ELF)

    def test_identical_refresh_does_not_replace_manifest(self):
        updater.update(config(), self.client, self.output, False)
        before = self.output.stat().st_mtime_ns
        updater.update(config(), self.client, self.output, False)
        self.assertEqual(self.output.stat().st_mtime_ns, before)

    def test_invalid_download_keeps_previous_manifest(self):
        self.output.write_text('previous manifest\n')
        for data, digest, size in [(b'not an ELF', None, 10),
                                   (ELF, 'sha256:' + '0' * 64, len(ELF)),
                                   (ELF, None, len(ELF) + 1)]:
            self.client.data = data
            self.client.items[0]['assets'][0].update(digest=digest, size=size)
            with self.subTest(digest=digest, size=size), self.assertRaises(ValueError):
                updater.update(config(), self.client, self.output, True)
            self.assertEqual(self.output.read_text(), 'previous manifest\n')
            self.assertEqual(self.client.uploaded, {})

    def test_incomplete_elf_header_not_published(self):
        self.client.data = b'\x7fELF\x02\x01\x01' + bytes(57)
        self.client.items[0]['assets'][0]['size'] = 64
        with self.assertRaises(ValueError):
            updater.update(config(), self.client, self.output, True)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.client.uploaded, {})

    def test_malformed_headers_and_segments_reject_publication(self):
        cases = [('relocatable', 16, 'H', 1), ('wrong machine', 18, 'H', 183),
                 ('wrong version', 20, 'I', 0), ('unmapped entry', 24, 'Q', 0x9000),
                 ('invalid header size', 52, 'H', 0), ('wrong segment size', 54, 'H', 0),
                 ('no segments', 56, 'H', 0), ('table outside file', 32, 'Q', len(ELF)),
                 ('no load segment', 64, 'I', 2), ('nonexecutable entry', 68, 'I', 4),
                 ('segment outside file', 72, 'Q', len(ELF)),
                 ('filesz exceeds memsz', 104, 'Q', 1), ('invalid alignment', 112, 'Q', 3)]
        for label, offset, fmt, value in cases:
            malformed = bytearray(ELF)
            struct.pack_into('<' + fmt, malformed, offset, value)
            self.client.data = bytes(malformed)
            self.client.items[0]['assets'][0]['size'] = len(malformed)
            with self.subTest(case=label), self.assertRaises(ValueError):
                updater.update(config(), self.client, self.output, True)
            self.assertFalse(self.output.exists())
            self.assertEqual(self.client.uploaded, {})

    def test_last_repository_failure_keeps_previous_manifest(self):
        data = config()
        broken = copy.deepcopy(data['payloads'][0])
        broken.update(id='broken', repository='example/broken')
        data['payloads'].append(broken)
        self.output.write_text('previous manifest')
        with self.assertRaises(RuntimeError):
            updater.update(data, self.client, self.output, True)
        self.assertEqual(self.output.read_text(), 'previous manifest')
        self.assertEqual(self.client.uploaded, {})

    def test_upload_failure_keeps_previous_manifest(self):
        self.output.write_text('previous manifest')
        self.client.fail_upload = True
        with self.assertRaises(RuntimeError):
            updater.update(config(), self.client, self.output, True)
        self.assertEqual(self.output.read_text(), 'previous manifest')

    def test_newest_missing_elf_does_not_emit_old_release(self):
        newest = release('v3', '2026-03-01T00:00:00Z', names=('tool.zip',))
        self.client.items.append(newest)
        with self.assertRaises(ValueError):
            updater.update(config(), self.client, self.output, False)
        self.assertFalse(self.output.exists())

    def test_prerelease_flag_is_included_in_output(self):
        data = config()
        data['payloads'][0]['include_prereleases'] = True
        self.client.items[0]['prerelease'] = True
        result = updater.update(data, self.client, self.output, False)
        self.assertTrue(result['payloads'][0]['prerelease'])


class GitHubTests(unittest.TestCase):
    def test_release_discovery_reads_beyond_first_page(self):
        seen = []
        first = [release(f'beta-{i}', '2026-01-01T00:00:00Z', prerelease=True) for i in range(100)]
        def request(method, path, body=None, **kwargs):
            seen.append(path)
            if path.endswith('page=1'):
                return first
            if path.endswith('page=2'):
                return [release('stable', '2025-01-01T00:00:00Z')]
            raise AssertionError(path)
        client = updater.GitHub()
        with patch.object(client, 'request', side_effect=request):
            chosen = updater.select_release(client.releases('example/tool'), False)
        self.assertEqual(chosen['tag_name'], 'stable')
        self.assertEqual(len(seen), 2)

    def test_mirror_reuses_verified_asset_and_uploads_missing_file(self):
        uploaded = []
        client = updater.GitHub('token')
        def request(method, path, body=None, **kwargs):
            if method == 'GET' and '/releases/tags/' in path:
                return {'id': 42, 'draft': False, 'prerelease': False}
            if method == 'GET' and '/releases/42/assets?' in path:
                return [{'name': 'old.elf', 'state': 'uploaded', 'size': len(ELF),
                         'browser_download_url': 'https://github.com/example/mirror/old.elf'}]
            if method == 'POST' and '/releases/42/assets?' in path:
                uploaded.append((path, body))
                return {'name': 'new.elf', 'state': 'uploaded', 'size': len(ELF),
                        'digest': 'sha256:' + hashlib.sha256(ELF).hexdigest()}
            raise AssertionError((method, path))
        with patch.object(client, 'request', side_effect=request), patch.object(client, 'download', return_value=ELF):
            client.mirror('example/mirror', 'payloads-mirror', {'old.elf': ELF, 'new.elf': ELF})
        self.assertEqual(len(uploaded), 1)
        self.assertIn('name=new.elf', uploaded[0][0])
        self.assertEqual(uploaded[0][1], ELF)

    def test_corrupt_or_pending_mirror_asset_is_not_overwritten(self):
        client = updater.GitHub('token')
        for state, data in [('uploaded', b'corrupt'), ('starter', ELF)]:
            def request(method, path, body=None, **kwargs):
                if method == 'GET' and '/releases/tags/' in path:
                    return {'id': 42, 'draft': False, 'prerelease': False}
                if method == 'GET' and '/assets?' in path:
                    return [{'name': 'old.elf', 'state': state, 'size': len(ELF),
                             'browser_download_url': 'https://github.com/example/mirror/old.elf'}]
                raise AssertionError('No write should be attempted')
            with self.subTest(state=state), patch.object(client, 'request', side_effect=request), patch.object(client, 'download', return_value=data):
                with self.assertRaises(ValueError):
                    client.mirror('example/mirror', 'payloads-mirror', {'old.elf': ELF})

    def test_missing_release_is_created_without_becoming_latest(self):
        client = updater.GitHub('token')
        writes = []
        def request(method, path, body=None, **kwargs):
            if method == 'GET' and '/tags/' in path:
                raise HTTPError(path, 404, 'not found', {}, None)
            if method == 'POST' and path.endswith('/releases'):
                writes.append(body)
                return {'id': 42, 'draft': False, 'prerelease': False}
            if method == 'GET' and '/assets?' in path:
                return []
            raise AssertionError((method, path))
        with patch.object(client, 'request', side_effect=request):
            client.mirror('example/mirror', 'payloads-mirror', {})
        self.assertEqual(writes[0]['tag_name'], 'payloads-mirror')
        self.assertEqual(writes[0]['make_latest'], 'false')


if __name__ == '__main__':
    unittest.main()
