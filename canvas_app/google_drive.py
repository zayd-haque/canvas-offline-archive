"""Mirror local course archives to Google Drive.

Sign-in uses the OAuth "installed app" flow for a Desktop client: PKCE, a
one-shot loopback listener on a random 127.0.0.1 port, and the ``drive.file``
scope, so the app can only see the folders and files it creates itself.

Credentials are never stored in the repository:

* Client ID: ``google_drive.client_id`` in config.json, ``GOOGLE_OAUTH_CLIENT_ID``,
  or a Desktop client JSON file (``GOOGLE_OAUTH_CLIENT_JSON`` /
  ``google_drive.client_json_path`` / ``.secrets/google_oauth_client.json``).
* Client secret: ``GOOGLE_OAUTH_CLIENT_SECRET``, then the macOS Keychain
  (service ``canvas-offline-archive-google-oauth``, account ``client_secret``),
  then the client JSON file.
* Refresh token: ``.secrets/google_drive_token.json`` (owner-only, git-ignored).

Uploads mirror the course folder tree under one Drive folder (default
"Canvas Offline Archive"). Unchanged files are skipped by MD5, changed files
get a new revision of the same Drive file, and nothing in Drive is deleted.
"""

import base64
import hashlib
import html
import http.server
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlencode, urlparse, parse_qs

import requests

log = logging.getLogger(__name__)

SCOPE = 'https://www.googleapis.com/auth/drive.file'
AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
REVOKE_URL = 'https://oauth2.googleapis.com/revoke'
DRIVE_API = 'https://www.googleapis.com/drive/v3'
UPLOAD_API = 'https://www.googleapis.com/upload/drive/v3'
FOLDER_MIME = 'application/vnd.google-apps.folder'
KEYCHAIN_SERVICE = 'canvas-offline-archive-google-oauth'
KEYCHAIN_ACCOUNT = 'client_secret'
DEFAULT_ROOT_NAME = 'Canvas Offline Archive'
MANIFEST_NAME = '.drive_sync.json'
CHUNK_SIZE = 8 * 1024 * 1024  # Drive requires multiples of 256 KiB.
SIGN_IN_TIMEOUT = 600
TIMEOUT = (15, 120)


class DriveError(Exception):
    """A user-presentable Drive failure (never contains credentials)."""


class NotConnected(DriveError):
    pass


# ---------------------------------------------------------------- credentials

def _read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _client_json(path):
    data = _read_json(path) if path else None
    if not data:
        return {}
    section = data.get('installed') or data.get('web') or data
    return section if isinstance(section, dict) else {}


def keychain_secret(service=KEYCHAIN_SERVICE, account=KEYCHAIN_ACCOUNT):
    if sys.platform != 'darwin':
        return None
    try:
        result = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s', service, '-a', account, '-w'],
                                capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip() if result.returncode == 0 else ''
    return value or None


def _atomic_private_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, prefix='.drive-', delete=False) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            json.dump(payload, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class Credentials:
    """Resolves the OAuth client and owns the stored refresh token."""

    def __init__(self, secrets_dir, read_config, keychain=keychain_secret):
        self.secrets_dir = Path(secrets_dir)
        self.token_path = self.secrets_dir / 'google_drive_token.json'
        self.read_config = read_config
        self.keychain = keychain
        self._lock = threading.Lock()
        self._access = None  # (token, expires_monotonic)

    def settings(self):
        config = self.read_config() or {}
        value = config.get('google_drive')
        return value if isinstance(value, dict) else {}

    def _client_json_path(self):
        for candidate in (os.environ.get('GOOGLE_OAUTH_CLIENT_JSON'), self.settings().get('client_json_path'),
                          self.secrets_dir / 'google_oauth_client.json'):
            if candidate and Path(candidate).expanduser().is_file():
                return Path(candidate).expanduser()
        return None

    def client(self):
        """Return (client_id, client_secret, secret_source)."""
        file_client = _client_json(self._client_json_path())
        client_id = (os.environ.get('GOOGLE_OAUTH_CLIENT_ID') or self.settings().get('client_id')
                     or file_client.get('client_id') or '').strip()
        secret, source = os.environ.get('GOOGLE_OAUTH_CLIENT_SECRET'), 'environment'
        if not secret:
            secret, source = self.keychain(), 'macOS Keychain'
        if not secret:
            secret, source = file_client.get('client_secret'), 'client JSON file'
        if not secret:
            source = None
        return client_id or None, (secret or None), source

    def refresh_token(self):
        data = _read_json(self.token_path) or {}
        token = data.get('refresh_token')
        return token if isinstance(token, str) and token else None

    def account(self):
        return (_read_json(self.token_path) or {}).get('account')

    def store(self, refresh_token, account=None):
        with self._lock:
            payload = {'refresh_token': refresh_token, 'scope': SCOPE}
            if account:
                payload['account'] = account
            _atomic_private_write(self.token_path, payload)

    def set_account(self, account):
        token = self.refresh_token()
        if token:
            self.store(token, account)

    def cache_access(self, token, expires_in):
        self._access = (token, time.monotonic() + max(60, int(expires_in or 3600)) - 60)

    def clear(self):
        with self._lock:
            self._access = None
            self.token_path.unlink(missing_ok=True)

    def access_token(self, http, force=False):
        if not force and self._access and time.monotonic() < self._access[1]:
            return self._access[0]
        refresh = self.refresh_token()
        if not refresh:
            raise NotConnected('Google Drive is not connected')
        client_id, client_secret, _ = self.client()
        if not client_id:
            raise DriveError('Google OAuth client ID is not configured')
        data = {'client_id': client_id, 'refresh_token': refresh, 'grant_type': 'refresh_token'}
        if client_secret:
            data['client_secret'] = client_secret
        response = http.post(TOKEN_URL, data=data, timeout=TIMEOUT)
        if response.status_code in (400, 401):
            body = _safe_json(response)
            if body.get('error') == 'invalid_grant':
                self.clear()
                raise NotConnected('Google Drive sign-in expired; connect again')
            raise DriveError(f"Google rejected the sign-in ({body.get('error', response.status_code)})")
        if response.status_code != 200:
            raise DriveError(f'Google sign-in service returned HTTP {response.status_code}')
        body = _safe_json(response)
        self.cache_access(body.get('access_token'), body.get('expires_in'))
        return self._access[0]


def _safe_json(response):
    try:
        data = response.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


# ---------------------------------------------------------------- sign-in

_RESULT_PAGE = """<!doctype html><meta charset="utf-8"><title>Canvas Offline Archive</title>
<body style="font-family:-apple-system,Segoe UI,sans-serif;margin:15vh auto;max-width:32em;text-align:center">
<h2>{title}</h2><p>{body}</p></body>"""


class SignInFlow:
    """One pending loopback sign-in at a time."""

    def __init__(self, credentials, http=None, on_connected=None):
        self.credentials = credentials
        self.http = http or requests.Session()
        self.on_connected = on_connected
        self._lock = threading.Lock()
        self._server = None
        self.state = {'status': 'idle'}

    def start(self):
        client_id, client_secret, _ = self.credentials.client()
        if not client_id:
            raise DriveError('Add your Google OAuth client ID first')
        with self._lock:
            self._shutdown_locked()
            verifier = secrets.token_urlsafe(64)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
            state = secrets.token_urlsafe(32)
            flow = self

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    query = parse_qs(urlparse(self.path).query)
                    ok, title, body = flow._complete(query, state, verifier, redirect_uri)
                    page = _RESULT_PAGE.format(title=html.escape(title), body=html.escape(body)).encode()
                    self.send_response(200 if ok is not None else 404)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Content-Length', str(len(page)))
                    self.end_headers()
                    self.wfile.write(page)
                    if ok is not None:
                        threading.Thread(target=flow.cancel, daemon=True).start()

            server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
            server.timeout = 1
            redirect_uri = f'http://127.0.0.1:{server.server_address[1]}/'
            self._server = server
            deadline = time.monotonic() + SIGN_IN_TIMEOUT

            def serve():
                while self._server is server and time.monotonic() < deadline:
                    server.handle_request()
                with self._lock:
                    if self._server is server:
                        self._shutdown_locked()
                        if self.state.get('status') == 'waiting':
                            self.state = {'status': 'error', 'message': 'Sign-in timed out; try again'}

            self.state = {'status': 'waiting'}
            threading.Thread(target=serve, name='drive-oauth', daemon=True).start()
        params = {
            'client_id': client_id, 'redirect_uri': redirect_uri, 'response_type': 'code', 'scope': SCOPE,
            'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256',
            'access_type': 'offline', 'prompt': 'consent',
        }
        return AUTH_URL + '?' + urlencode(params)

    def _complete(self, query, state, verifier, redirect_uri):
        """Return (ok|None, title, body). None means: not our callback, keep waiting."""
        if query.get('state', [''])[0] != state:
            return None, 'Not found', 'This sign-in link is not active.'
        if 'error' in query:
            message = 'Google sign-in was cancelled' if query['error'][0] == 'access_denied' else 'Google sign-in failed'
            self.state = {'status': 'error', 'message': message}
            return False, message, 'You can close this tab and try again from the app.'
        code = query.get('code', [''])[0]
        client_id, client_secret, _ = self.credentials.client()
        data = {'client_id': client_id, 'code': code, 'code_verifier': verifier,
                'grant_type': 'authorization_code', 'redirect_uri': redirect_uri}
        if client_secret:
            data['client_secret'] = client_secret
        try:
            response = self.http.post(TOKEN_URL, data=data, timeout=TIMEOUT)
            body = _safe_json(response)
            if response.status_code != 200 or not body.get('refresh_token'):
                raise DriveError(f"Google did not return a sign-in token ({body.get('error', response.status_code)})")
            if SCOPE not in str(body.get('scope', SCOPE)).split():
                raise DriveError('Google Drive access was not granted')
            self.credentials.store(body['refresh_token'])
            self.credentials.cache_access(body.get('access_token'), body.get('expires_in'))
        except (DriveError, requests.RequestException) as error:
            message = str(error) if isinstance(error, DriveError) else 'Could not reach Google to finish sign-in'
            self.state = {'status': 'error', 'message': message}
            return False, 'Sign-in failed', message
        self.state = {'status': 'connected'}
        if self.on_connected:
            try:
                self.on_connected()
            except Exception:
                log.exception('Drive post-connect hook failed')
        return True, 'Google Drive connected', 'You can close this tab and return to Canvas Offline Archive.'

    def _shutdown_locked(self):
        server, self._server = self._server, None
        if server is not None:
            try:
                server.server_close()
            except OSError:
                pass

    def cancel(self):
        with self._lock:
            self._shutdown_locked()


# ---------------------------------------------------------------- Drive API

def _q(value):
    return "'" + str(value).replace('\\', '\\\\').replace("'", "\\'") + "'"


def file_md5(path):
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


class DriveClient:
    def __init__(self, credentials, http=None, sleep=time.sleep):
        self.credentials = credentials
        self.http = http or requests.Session()
        self.sleep = sleep

    def request(self, method, url, *, retry_body=True, **kwargs):
        refreshed = False
        for attempt in range(6):
            headers = dict(kwargs.pop('headers', None) or {})
            headers['Authorization'] = 'Bearer ' + self.credentials.access_token(self.http)
            try:
                response = self.http.request(method, url, headers=headers, timeout=TIMEOUT, **kwargs)
            except requests.RequestException:
                if attempt == 5 or not retry_body:
                    raise DriveError('Could not reach Google Drive') from None
                self.sleep(min(30, 2 ** attempt))
                kwargs['headers'] = headers
                continue
            kwargs['headers'] = headers
            if response.status_code == 401 and not refreshed:
                refreshed = True
                self.credentials.access_token(self.http, force=True)
                continue
            rate_limited = response.status_code == 403 and 'rateLimit' in response.text
            if (response.status_code in (429, 500, 502, 503, 504) or rate_limited) and attempt < 5 and retry_body:
                self.sleep(min(30, 2 ** attempt))
                continue
            return response
        return response

    def _check(self, response, action):
        if response.status_code >= 400:
            reason = (_safe_json(response).get('error') or {})
            message = reason.get('message') if isinstance(reason, dict) else None
            raise DriveError(f'{action} failed (HTTP {response.status_code}{": " + message if message else ""})')
        return _safe_json(response)

    def account_email(self):
        response = self.request('GET', DRIVE_API + '/about', params={'fields': 'user(emailAddress)'})
        return (self._check(response, 'Reading account').get('user') or {}).get('emailAddress')

    def get(self, file_id):
        response = self.request('GET', f'{DRIVE_API}/files/{file_id}', params={'fields': 'id,trashed,mimeType'})
        if response.status_code == 404:
            return None
        data = self._check(response, 'Reading Drive item')
        return None if data.get('trashed') else data

    def children(self, parent_id):
        items, token = [], None
        while True:
            params = {'q': f'{_q(parent_id)} in parents and trashed = false', 'pageSize': 1000,
                      'fields': 'nextPageToken,files(id,name,mimeType,md5Checksum,size)', 'spaces': 'drive'}
            if token:
                params['pageToken'] = token
            data = self._check(self.request('GET', DRIVE_API + '/files', params=params), 'Listing Drive folder')
            items.extend(data.get('files', []))
            token = data.get('nextPageToken')
            if not token:
                return items

    def create_folder(self, name, parent_id=None):
        body = {'name': name, 'mimeType': FOLDER_MIME}
        if parent_id:
            body['parents'] = [parent_id]
        response = self.request('POST', DRIVE_API + '/files', json=body, params={'fields': 'id'}, retry_body=False)
        return self._check(response, f'Creating folder "{name}"')['id']

    def upload(self, path, name, parent_id=None, file_id=None, progress=None):
        """Resumable upload; creates a file or adds a new revision to ``file_id``."""
        size = Path(path).stat().st_size
        metadata = {'name': name}
        if file_id:
            method, url = 'PATCH', f'{UPLOAD_API}/files/{file_id}'
        else:
            method, url = 'POST', UPLOAD_API + '/files'
            metadata['parents'] = [parent_id]
        response = self.request(method, url, params={'uploadType': 'resumable', 'fields': 'id,md5Checksum'},
                                json=metadata, headers={'X-Upload-Content-Length': str(size)})
        self._check(response, f'Starting upload of "{name}"')
        session = response.headers.get('Location')
        if not session:
            raise DriveError(f'Drive did not start the upload of "{name}"')
        offset = 0
        with open(path, 'rb') as stream:
            while True:
                stream.seek(offset)
                chunk = stream.read(CHUNK_SIZE)
                end = offset + len(chunk) - 1
                content_range = f'bytes {offset}-{end}/{size}' if chunk else f'bytes */{size}'
                response = self._put_chunk(session, chunk, content_range)
                if response.status_code in (200, 201):
                    if progress:
                        progress(size - offset)
                    return self._check(response, f'Uploading "{name}"')
                if response.status_code != 308:
                    self._check(response, f'Uploading "{name}"')
                    raise DriveError(f'Uploading "{name}" failed')
                received = response.headers.get('Range')
                new_offset = int(received.rsplit('-', 1)[1]) + 1 if received else 0
                if progress:
                    progress(max(0, new_offset - offset))
                offset = new_offset

    def _put_chunk(self, session, chunk, content_range):
        for attempt in range(6):
            try:
                response = self.http.put(session, data=chunk, headers={'Content-Range': content_range}, timeout=TIMEOUT)
            except requests.RequestException:
                response = None
            if response is not None and response.status_code not in (429, 500, 502, 503, 504):
                return response
            if attempt == 5:
                break
            self.sleep(min(30, 2 ** attempt))
            # Ask where the interrupted upload stopped before resending.
            try:
                probe = self.http.put(session, data=b'', headers={'Content-Range': 'bytes */' + content_range.rsplit('/', 1)[1]},
                                      timeout=TIMEOUT)
                if probe.status_code in (200, 201, 308):
                    return probe
            except requests.RequestException:
                pass
        raise DriveError('Upload was interrupted; try again')


# ---------------------------------------------------------------- mirroring

def local_tree(base):
    """Folders and files to mirror, skipping hidden entries and symlinks like the app's own inventory."""
    base = Path(base).resolve()
    folders, files = [], []
    for root, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not (Path(root) / d).is_symlink())
        relative_root = Path(root).relative_to(base).as_posix()
        if relative_root != '.':
            folders.append(relative_root)
        for name in sorted(names):
            path = Path(root) / name
            if name.startswith('.') or path.is_symlink() or not path.is_file():
                continue
            files.append(path.relative_to(base).as_posix())
    return folders, files


class Mirror:
    """Upload one course folder into ``<root>/<drive_path...>`` on Drive."""

    def __init__(self, client, course_dir, drive_path, root_id, report=None, should_stop=None):
        self.client = client
        self.course_dir = Path(course_dir).resolve()
        self.drive_path = [p for p in drive_path if p] or [self.course_dir.name]
        self.root_id = root_id
        self.report = report or (lambda **_: None)
        self.should_stop = should_stop or (lambda: False)
        self.manifest_path = self.course_dir / MANIFEST_NAME
        manifest = _read_json(self.manifest_path) or {}
        self.hashes = manifest.get('hashes') if isinstance(manifest.get('hashes'), dict) else {}
        self._listings = {}

    def _listing(self, folder_id):
        if folder_id not in self._listings:
            entries = {}
            for item in self.client.children(folder_id):
                # Keep the first match; Drive allows duplicate names.
                entries.setdefault((item.get('name'), item.get('mimeType') == FOLDER_MIME), item)
            self._listings[folder_id] = entries
        return self._listings[folder_id]

    def _folder(self, parent_id, name):
        existing = self._listing(parent_id).get((name, True))
        if existing:
            return existing['id']
        folder_id = self.client.create_folder(name, parent_id)
        self._listing(parent_id)[(name, True)] = {'id': folder_id, 'name': name, 'mimeType': FOLDER_MIME}
        self._listings[folder_id] = {}
        return folder_id

    def _md5(self, relative, path):
        stat = path.stat()
        key = [stat.st_size, stat.st_mtime_ns]
        cached = self.hashes.get(relative)
        if isinstance(cached, dict) and cached.get('sig') == key:
            return cached['md5']
        digest = file_md5(path)
        self.hashes[relative] = {'sig': key, 'md5': digest}
        return digest

    def _save_manifest(self):
        try:
            _atomic_private_write(self.manifest_path, {'version': 1, 'hashes': self.hashes})
        except OSError:
            log.warning('Could not save Drive manifest for %s', self.course_dir)

    def run(self):
        folders, files = local_tree(self.course_dir)
        total_bytes = sum((self.course_dir / f).stat().st_size for f in files)
        self.report(files_total=len(files), bytes_total=total_bytes)
        course_id = self.root_id
        for name in self.drive_path:
            course_id = self._folder(course_id, name)
        ids = {'.': course_id}
        for relative in folders:
            parent, _, name = relative.rpartition('/')
            ids[relative] = self._folder(ids[parent or '.'], name)
        stats = {'uploaded': 0, 'updated': 0, 'unchanged': 0, 'failed': 0, 'errors': []}
        try:
            for index, relative in enumerate(files):
                if self.should_stop():
                    stats['cancelled'] = True
                    break
                path = self.course_dir / relative
                parent, _, name = relative.rpartition('/')
                folder_id = ids[parent or '.']
                self.report(current=relative)
                try:
                    digest = self._md5(relative, path)
                    remote = self._listing(folder_id).get((name, False))
                    if remote and remote.get('md5Checksum') == digest:
                        stats['unchanged'] += 1
                        self.report(bytes_done_add=path.stat().st_size)
                    else:
                        result = self.client.upload(path, name, folder_id, remote['id'] if remote else None,
                                                    progress=lambda n: self.report(bytes_done_add=n))
                        self._listing(folder_id)[(name, False)] = {'id': result.get('id') or (remote or {}).get('id'),
                                                                   'name': name, 'md5Checksum': result.get('md5Checksum')}
                        stats['updated' if remote else 'uploaded'] += 1
                except NotConnected:
                    raise
                except (DriveError, OSError) as error:
                    stats['failed'] += 1
                    if len(stats['errors']) < 20:
                        stats['errors'].append(f'{relative}: {error if isinstance(error, DriveError) else "could not read file"}')
                self.report(files_done=index + 1, stats=stats)
                if index % 25 == 24:
                    self._save_manifest()
        finally:
            self._save_manifest()
        return stats


class DriveService:
    """Owns sign-in, the Drive root folder, and the single background upload job."""

    def __init__(self, secrets_dir, read_config, update_config, http=None, keychain=keychain_secret, sleep=time.sleep):
        self.read_config = read_config
        self.update_config = update_config
        self.credentials = Credentials(secrets_dir, read_config, keychain)
        self.http = http or requests.Session()
        self.client = DriveClient(self.credentials, self.http, sleep)
        self.sign_in = SignInFlow(self.credentials, self.http, on_connected=self._remember_account)
        self._job_lock = threading.Lock()
        self.job = None
        self._cancel = threading.Event()

    # -- status / settings
    def _remember_account(self):
        try:
            self.credentials.set_account(self.client.account_email())
        except DriveError:
            pass

    def status(self):
        client_id, secret, source = self.credentials.client()
        settings = self.credentials.settings()
        return {
            'client_id_configured': bool(client_id),
            'client_id': client_id or '',
            'client_secret_source': source,
            'connected': bool(self.credentials.refresh_token()),
            'account': self.credentials.account(),
            'sign_in': dict(self.sign_in.state),
            'root_folder_name': settings.get('root_folder_name') or DEFAULT_ROOT_NAME,
            'auto_upload': bool(settings.get('auto_upload')),
            'job': self.job_status(),
        }

    def update_settings(self, **values):
        settings = dict(self.credentials.settings())
        for key, value in values.items():
            if value is not None:
                settings[key] = value
        self.update_config({'google_drive': settings})
        return self.status()

    def disconnect(self):
        token = self.credentials.refresh_token()
        self.sign_in.cancel()
        self.credentials.clear()
        if token:
            try:
                self.http.post(REVOKE_URL, data={'token': token}, timeout=TIMEOUT)
            except requests.RequestException:
                pass
        return self.status()

    # -- root folder
    def root_folder(self):
        settings = self.credentials.settings()
        root_id = settings.get('root_folder_id')
        if root_id and self.client.get(root_id):
            return root_id
        root_id = self.client.create_folder(settings.get('root_folder_name') or DEFAULT_ROOT_NAME)
        self.update_config({'google_drive': {**self.credentials.settings(), 'root_folder_id': root_id}})
        return root_id

    # -- upload jobs
    def job_status(self):
        job = self.job
        if not job:
            return None
        return {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in job.items()}

    def start(self, courses):
        """courses: list of (display_name, course_dir, drive_path_parts)."""
        if not self.credentials.refresh_token():
            raise NotConnected('Connect Google Drive first')
        with self._job_lock:
            if self.job and self.job.get('status') == 'running':
                raise DriveError('An upload is already running')
            self._cancel.clear()
            self.job = {'status': 'running', 'started_at': time.time(), 'courses_total': len(courses),
                        'courses_done': 0, 'course': None, 'current': None, 'files_total': 0, 'files_done': 0,
                        'bytes_total': 0, 'bytes_done': 0, 'uploaded': 0, 'updated': 0, 'unchanged': 0,
                        'failed': 0, 'errors': [], 'message': None}
            job = self.job
        threading.Thread(target=self._run, args=(job, courses), name='drive-upload', daemon=True).start()
        return self.job_status()

    def cancel(self):
        self._cancel.set()
        return self.job_status()

    def _run(self, job, courses):
        try:
            root_id = self.root_folder()
            for name, course_dir, drive_path in courses:
                if self._cancel.is_set():
                    break
                job.update(course=name, current=None, files_total=0, files_done=0, bytes_total=0, bytes_done=0)
                base = dict(uploaded=job['uploaded'], updated=job['updated'], unchanged=job['unchanged'],
                            failed=job['failed'], errors=list(job['errors']))

                def report(stats=None, bytes_done_add=0, **values):
                    job.update(values)
                    if bytes_done_add:
                        job['bytes_done'] = min(job['bytes_total'], job['bytes_done'] + bytes_done_add)
                    if stats:
                        for key in ('uploaded', 'updated', 'unchanged', 'failed'):
                            job[key] = base[key] + stats[key]
                        job['errors'] = (base['errors'] + [f'{name}: {e}' for e in stats['errors']])[:20]

                Mirror(self.client, course_dir, drive_path, root_id, report, self._cancel.is_set).run()
                job['courses_done'] += 1
            job['status'] = 'cancelled' if self._cancel.is_set() else ('done_with_errors' if job['failed'] else 'done')
        except NotConnected as error:
            job.update(status='error', message=str(error))
        except DriveError as error:
            job.update(status='error', message=str(error))
        except Exception:
            log.exception('Drive upload failed')
            job.update(status='error', message='Upload stopped unexpectedly')
        finally:
            job['current'] = None
            job['finished_at'] = time.time()
