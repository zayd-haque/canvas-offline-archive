"""Google Drive mirroring: OAuth sign-in, folder mirroring, skip/update rules, and API routes."""
import tests
import asyncio
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse, parse_qs

from canvas_app import google_drive as gd


class FakeResponse:
    def __init__(self, status, data=None, headers=None):
        self.status_code = status
        self._data = data
        self.headers = headers or {}
        self.text = json.dumps(data) if data is not None else ''

    def json(self):
        if self._data is None:
            raise ValueError
        return self._data


class FakeDrive:
    """Just enough of the token endpoint and Drive v3 to exercise the client."""

    def __init__(self):
        self.files = {}
        self.sessions = {}
        self.calls = []
        self.token_requests = []
        self.next_id = 0
        self.lock = threading.Lock()
        self.fail_next_chunk = False

    def _id(self):
        self.next_id += 1
        return f'id{self.next_id}'

    def post(self, url, data=None, timeout=None, **_):
        if url == gd.TOKEN_URL:
            self.token_requests.append(dict(data))
            body = {'access_token': 'access', 'expires_in': 3600, 'scope': gd.SCOPE}
            if data['grant_type'] == 'authorization_code':
                body['refresh_token'] = 'refresh-1'
            return FakeResponse(200, body)
        if url == gd.REVOKE_URL:
            self.calls.append(('REVOKE', data['token']))
            return FakeResponse(200, {})
        raise AssertionError(url)

    def request(self, method, url, headers=None, params=None, json=None, timeout=None, **_):
        assert headers['Authorization'] == 'Bearer access'
        self.calls.append((method, url))
        with self.lock:
            if url == gd.DRIVE_API + '/about':
                return FakeResponse(200, {'user': {'emailAddress': 'student@example.edu'}})
            if url == gd.DRIVE_API + '/files' and method == 'GET':
                parent = params['q'].split("'")[1]
                children = [{k: v for k, v in f.items() if k != 'data'} for f in self.files.values() if parent in f.get('parents', []) and not f.get('trashed')]
                return FakeResponse(200, {'files': children})
            if url == gd.DRIVE_API + '/files' and method == 'POST':
                file_id = self._id()
                self.files[file_id] = {'id': file_id, 'name': json['name'], 'mimeType': json['mimeType'],
                                       'parents': json.get('parents', [])}
                return FakeResponse(200, {'id': file_id})
            if url.startswith(gd.DRIVE_API + '/files/') and method == 'GET':
                item = self.files.get(url.rsplit('/', 1)[1])
                return FakeResponse(200, {k: v for k, v in item.items() if k != 'data'}) if item else FakeResponse(404, {'error': {'message': 'nf'}})
            if url.startswith(gd.UPLOAD_API + '/files'):
                session = f'https://upload.example/session/{len(self.sessions) + 1}'
                target = url.rsplit('/', 1)[1] if method == 'PATCH' else None
                self.sessions[session] = {'meta': json, 'target': target, 'data': b'',
                                          'size': int(headers['X-Upload-Content-Length'])}
                return FakeResponse(200, {}, {'Location': session})
        raise AssertionError((method, url))

    def put(self, url, data=None, headers=None, timeout=None):
        session = self.sessions[url]
        rng = headers['Content-Range']
        if rng.startswith('bytes */'):
            received = len(session['data'])
            return FakeResponse(308, None, {'Range': f'bytes=0-{received - 1}'} if received else {})
        if self.fail_next_chunk:
            self.fail_next_chunk = False
            session['data'] += data[: len(data) // 2]  # Partial write before the failure.
            return FakeResponse(503, {'error': {'message': 'busy'}})
        start = int(rng.split()[1].split('-')[0])
        session['data'] = session['data'][:start] + data
        if len(session['data']) < session['size']:
            return FakeResponse(308, None, {'Range': f"bytes=0-{len(session['data']) - 1}"})
        md5 = hashlib.md5(session['data']).hexdigest()
        with self.lock:
            if session['target']:
                item = self.files[session['target']]
            else:
                file_id = self._id()
                item = self.files[file_id] = {'id': file_id, 'name': session['meta']['name'],
                                              'mimeType': 'application/octet-stream',
                                              'parents': session['meta']['parents']}
            item.update(md5Checksum=md5, data=session['data'])
        return FakeResponse(200, {'id': item['id'], 'md5Checksum': md5})

    def path_of(self, item):
        parts = [item['name']]
        while item.get('parents'):
            item = self.files[item['parents'][0]]
            parts.append(item['name'])
        return '/'.join(reversed(parts))

    def tree(self):
        return {self.path_of(f): f.get('data') for f in self.files.values() if not f.get('trashed')}


class DriveTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = {}
        self.fake = FakeDrive()
        self.service = gd.DriveService(self.root / '.secrets', lambda: self.config, self._update,
                                       http=self.fake, keychain=lambda: 'kc-secret', sleep=lambda s: None)
        self.course = self.root / 'Archive' / 'Fall 2026' / 'Bio 101'
        (self.course / 'Lectures').mkdir(parents=True)
        (self.course / 'Lectures' / 'week1.pdf').write_bytes(b'%PDF week one')
        (self.course / 'Syllabus.pdf').write_bytes(b'syllabus')
        (self.course / 'Empty Folder').mkdir()
        (self.course / '.sync_ledger.json').write_text('{}')
        (self.course / '.hidden_dir').mkdir()
        (self.course / '.hidden_dir' / 'x.txt').write_text('x')

    def tearDown(self):
        self._tmp.cleanup()

    def _update(self, values):
        self.config.update(json.loads(json.dumps(values)))
        return self.config

    def connect(self):
        self.config['google_drive'] = {'client_id': 'client.apps.googleusercontent.com'}
        self.service.credentials.store('refresh-1')

    def upload(self):
        self.service.start([('Bio 101', str(self.course), ['Fall 2026', 'Bio 101'])])
        for _ in range(500):
            if self.service.job['status'] != 'running':
                return self.service.job
            time.sleep(0.01)
        self.fail('upload did not finish')


class CredentialTests(DriveTestCase):
    def test_secret_order_and_client_json(self):
        client_file = self.root / 'client.json'
        client_file.write_text(json.dumps({'installed': {'client_id': 'from-file', 'client_secret': 'file-secret'}}))
        self.config['google_drive'] = {'client_json_path': str(client_file)}
        self.assertEqual(self.service.credentials.client(), ('from-file', 'kc-secret', 'macOS Keychain'))
        self.service.credentials.keychain = lambda: None
        self.assertEqual(self.service.credentials.client(), ('from-file', 'file-secret', 'client JSON file'))
        with patch.dict(os.environ, {'GOOGLE_OAUTH_CLIENT_SECRET': 'env-secret', 'GOOGLE_OAUTH_CLIENT_ID': 'env-id'}):
            self.assertEqual(self.service.credentials.client(), ('env-id', 'env-secret', 'environment'))

    def test_token_file_is_private_and_status_hides_secrets(self):
        self.connect()
        token = self.root / '.secrets' / 'google_drive_token.json'
        if os.name == 'posix':  # Windows has no POSIX mode bits; the file lives under the user profile.
            self.assertEqual(token.stat().st_mode & 0o777, 0o600)
        self.assertTrue(token.is_file())
        status = json.dumps(self.service.status())
        self.assertNotIn('kc-secret', status)
        self.assertNotIn('refresh-1', status)

    def test_expired_grant_disconnects(self):
        self.connect()
        self.fake.post = lambda url, data=None, timeout=None: FakeResponse(400, {'error': 'invalid_grant'})
        with self.assertRaises(gd.NotConnected):
            self.service.credentials.access_token(self.fake)
        self.assertFalse(self.service.status()['connected'])


class SignInTests(DriveTestCase):
    def test_loopback_flow_with_pkce_and_state(self):
        self.config['google_drive'] = {'client_id': 'client.apps.googleusercontent.com'}
        auth_url = self.service.sign_in.start()
        params = {k: v[0] for k, v in parse_qs(urlparse(auth_url).query).items()}
        self.assertEqual(params['scope'], gd.SCOPE)
        self.assertEqual(params['code_challenge_method'], 'S256')
        self.assertEqual(params['access_type'], 'offline')
        redirect = params['redirect_uri']
        self.assertTrue(redirect.startswith('http://127.0.0.1:'))
        # A request with the wrong state is ignored and the flow keeps waiting.
        with self.assertRaises(urllib.error.HTTPError) as rejected:
            urllib.request.urlopen(redirect + '?state=wrong&code=x', timeout=5)
        rejected.exception.close()
        self.assertEqual(self.service.sign_in.state['status'], 'waiting')
        with urllib.request.urlopen(f"{redirect}?state={params['state']}&code=abc", timeout=5) as page:
            self.assertIn(b'Google Drive connected', page.read())
        exchange = self.fake.token_requests[-1]
        self.assertEqual(exchange['code'], 'abc')
        self.assertEqual(exchange['client_secret'], 'kc-secret')
        self.assertEqual(exchange['redirect_uri'], redirect)
        import base64
        challenge = base64.urlsafe_b64encode(hashlib.sha256(exchange['code_verifier'].encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(challenge, params['code_challenge'])
        status = self.service.status()
        self.assertTrue(status['connected'])
        self.assertEqual(status['account'], 'student@example.edu')

    def test_requires_client_id(self):
        with self.assertRaises(gd.DriveError):
            self.service.sign_in.start()


class MirrorTests(DriveTestCase):
    def test_mirrors_tree_and_skips_hidden(self):
        self.connect()
        job = self.upload()
        self.assertEqual(job['status'], 'done', job)
        tree = self.fake.tree()
        root = 'Canvas Offline Archive/Fall 2026/Bio 101'
        self.assertEqual(tree[f'{root}/Lectures/week1.pdf'], b'%PDF week one')
        self.assertEqual(tree[f'{root}/Syllabus.pdf'], b'syllabus')
        self.assertIn(f'{root}/Empty Folder', tree)
        self.assertFalse(any('.sync_ledger' in p or '.hidden_dir' in p or '.drive_sync' in p for p in tree))
        self.assertEqual((job['uploaded'], job['updated'], job['unchanged']), (2, 0, 0))
        self.assertTrue((self.course / gd.MANIFEST_NAME).is_file())

    def test_rerun_skips_unchanged_and_updates_changed_in_place(self):
        self.connect()
        self.upload()
        count = len(self.fake.files)
        (self.course / 'Syllabus.pdf').write_bytes(b'syllabus v2')
        (self.course / 'Lectures' / 'week2.pdf').write_bytes(b'week two')
        job = self.upload()
        self.assertEqual((job['uploaded'], job['updated'], job['unchanged']), (1, 1, 1))
        self.assertEqual(len(self.fake.files), count + 1)  # Only week2 is new; no duplicate folders.
        self.assertEqual(self.fake.tree()['Canvas Offline Archive/Fall 2026/Bio 101/Syllabus.pdf'], b'syllabus v2')

    def test_recreates_trashed_root_and_missing_files(self):
        self.connect()
        self.upload()
        root_id = self.config['google_drive']['root_folder_id']
        self.fake.files[root_id]['trashed'] = True
        job = self.upload()
        self.assertEqual(job['uploaded'], 2)
        self.assertNotEqual(self.config['google_drive']['root_folder_id'], root_id)

    def test_large_file_is_chunked_and_resumes_after_server_error(self):
        self.connect()
        payload = os.urandom(gd.CHUNK_SIZE * 2 + 1234)
        (self.course / 'lecture.mp4').write_bytes(payload)
        self.fake.fail_next_chunk = True
        job = self.upload()
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(self.fake.tree()['Canvas Offline Archive/Fall 2026/Bio 101/lecture.mp4'], payload)
        self.assertEqual(job['bytes_done'], job['bytes_total'])

    def test_requires_connection(self):
        with self.assertRaises(gd.NotConnected):
            self.service.start([('Bio 101', str(self.course), ['Bio 101'])])

    def test_disconnect_revokes_and_forgets(self):
        self.connect()
        self.service.disconnect()
        self.assertIn(('REVOKE', 'refresh-1'), self.fake.calls)
        self.assertFalse((self.root / '.secrets' / 'google_drive_token.json').exists())


class DriveRouteTests(DriveTestCase):
    def test_routes_and_drive_path(self):
        from canvas_app import server
        from tests.test_launcher_api import asgi_request
        with patch.object(server, '_drive', self.service), \
             patch.object(server, 'get_effective_search_dirs', return_value=[(self.root / 'Archive').resolve()]):
            self.assertEqual(server._drive_path_for(self.course), ['Fall 2026', 'Bio 101'])
            status, _, body = asyncio.run(asgi_request('/api/drive/status'))
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)['connected'])
            status, _, body = asyncio.run(asgi_request('/api/drive/settings', 'PUT', body={'root_folder_name': '../x'}))
            self.assertEqual(status, 400)
            status, _, body = asyncio.run(asgi_request('/api/drive/settings', 'PUT',
                                                       body={'client_id': 'abc.apps.googleusercontent.com', 'auto_upload': True}))
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)['auto_upload'])
            self.assertEqual(self.config['google_drive']['client_id'], 'abc.apps.googleusercontent.com')
            status, _, body = asyncio.run(asgi_request('/api/drive/upload', 'POST', body={'all_courses': True}))
            self.assertIn(status, (400, 409))


if __name__ == '__main__':
    unittest.main()
