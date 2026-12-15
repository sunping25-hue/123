#!/usr/bin/env python3
"""ShinoX review/production service. Intake is closed until policy acceptance."""
from __future__ import annotations
import argparse
import gzip
import hashlib
import mimetypes
import secrets
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import urlsplit, urlunsplit
import uuid

# Teach the stdlib mapper the types this site actually serves.
mimetypes.add_type('image/webp', '.webp')
mimetypes.add_type('image/avif', '.avif')
mimetypes.add_type('video/webm', '.webm')
mimetypes.add_type('model/gltf-binary', '.glb')
from legal_policy import PRIVACY_POLICY_VERSION, load_policy_state
from production_api import (ProductionConfig, prepare_store, add_lead, deliver_pending,
                            list_leads, export_csv)

ROOT = Path(__file__).resolve().parent
SITE = ROOT / 'shinox-v2-site'
MAX_BODY = 16_384
RETENTION_DAYS = 30


def validate_request(payload, booking=False):
    if not isinstance(payload, dict):
        raise ValueError('請提供有效表單資料。')
    if payload.get('website'):
        raise ValueError('無法接受此申請，請改用電話聯絡。')
    if payload.get('consent') is not True:
        raise ValueError('請閱讀並同意個資使用說明。')
    if payload.get('privacyPolicyVersion') != PRIVACY_POLICY_VERSION:
        raise ValueError('隱私權政策版本已更新，請重新載入頁面並確認。')
    try:
        confirmed = datetime.fromisoformat(payload.get('consentConfirmedAt', ''))
        if confirmed.tzinfo is None:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError('請重新確認本次諮詢的資料使用同意。') from None
    limits = {'name': 80, 'phone': 30, 'email': 254, 'region': 100,
              'subject': 160, 'message': 3000}
    if booking:
        limits.update(location=160, preferredDate=10, preferredTime=100)
    clean = {}
    for key, limit in limits.items():
        value = payload.get(key, '')
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError('欄位內容過長或格式不正確。')
        clean[key] = value.strip()
    if not clean['name']:
        raise ValueError('請填寫姓名。')
    if not clean['phone'] and not clean['email']:
        raise ValueError('請提供電話或 Email，方便後續聯絡。')
    if clean['phone'] and not re.fullmatch(r'[+\d()\s.-]{7,30}', clean['phone']):
        raise ValueError('請檢查電話格式。')
    if clean['email'] and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', clean['email']):
        raise ValueError('請檢查 Email 格式。')
    if booking and clean.get('preferredDate'):
        try:
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', clean['preferredDate']):
                raise ValueError
            requested = date.fromisoformat(clean['preferredDate'])
        except ValueError:
            raise ValueError('請選擇有效日期。') from None
        # Taiwan is the service location. Avoid rejecting tomorrow across time zones.
        taiwan_today = datetime.now(timezone(timedelta(hours=8))).date()
        if requested < taiwan_today:
            raise ValueError('希望日期不得早於今天。')
    clean['consent'] = True
    clean['consentVersion'] = PRIVACY_POLICY_VERSION
    clean['privacyPolicyVersion'] = PRIVACY_POLICY_VERSION
    clean['consentConfirmedAt'] = confirmed.astimezone(timezone.utc).isoformat()
    clean['consentRecordedAt'] = datetime.now(timezone.utc).isoformat()
    return clean


class RequestStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.execute('CREATE TABLE IF NOT EXISTS requests '
                '(id TEXT PRIMARY KEY, kind TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL)')
            cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat()
            connection.execute('DELETE FROM requests WHERE created_at < ?', (cutoff,))
        os.chmod(self.path, 0o600)

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def add(self, kind, payload):
        identifier = str(uuid.uuid4())
        with self.connect() as connection:
            connection.execute('INSERT INTO requests VALUES (?, ?, ?, ?)',
                (identifier, kind, datetime.now(timezone.utc).isoformat(), json.dumps(payload, ensure_ascii=False)))
        return identifier


STATIC_EXT = {
    '.css', '.js', '.mjs', '.png', '.jpg', '.jpeg', '.webp', '.avif', '.gif', '.svg',
    '.mp4', '.webm', '.woff', '.woff2', '.glb', '.ico',
}
TEXT_EXT = {'.html', '.css', '.js', '.mjs', '.svg', '.txt', '.xml', '.webmanifest'}
SKIP_REWRITE = {'model-viewer.min.js', 'meshopt_decoder.js'}
_FINGERPRINT = re.compile(r'\.[0-9a-f]{12}(?=\.[A-Za-z0-9]+$)')
_ATTR = re.compile(
    r'(\b(?:href|src(?!set)|poster|data-src|data-element-src|data-contact-src)\s*=\s*)'
    r'(?P<q>["\'])(?P<url>[^"\']+)(?P=q)', re.I)
_SRCSET = re.compile(r'(\bsrcset\s*=\s*)(?P<q>["\'])(?P<body>[^"\']+)(?P=q)', re.I)
_CSS_URL = re.compile(r'url\(\s*(?P<q>["\']?)(?P<url>[^)\'"]+)(?P=q)\s*\)', re.I)
_JS_URL = re.compile(
    r'(?P<q>["\'])(?P<url>(?:(?:\./|\.\./|/|lassets/|media/)[^"\'\\\s]{0,220}?)\.'
    r'(?:css|js|mjs|png|jpe?g|webp|avif|gif|svg|mp4|webm|woff2?|glb))(?P<query>\?[^"\']*)?(?P=q)')


def strip_fingerprint(url_path):
    head, sep, name = url_path.rpartition('/')
    return f'{head}{sep}{_FINGERPRINT.sub("", name, count=1)}'


def cache_header(path, fingerprinted):
    """Public cache so Cloudflare can store static files. API routes set no-store themselves."""
    ext = path.suffix.lower()
    if ext in STATIC_EXT:
        if fingerprinted:
            return 'public, max-age=31536000, immutable'
        return 'public, max-age=604800'
    if ext == '.html':
        return 'public, max-age=300'
    return 'no-cache'


def _stamp_path(url_path, digest):
    return re.sub(r'(\.[A-Za-z0-9]+)$', rf'.{digest}\1', url_path, count=1)


def version_url(url, base_dir, root, hashes):
    raw = url.strip()
    if not raw or raw.startswith(('http://', 'https://', '//', 'data:', 'mailto:', 'tel:', '#', 'javascript:')):
        return None
    path_part, sep, query = raw.partition('?')
    frag = None
    if '#' in path_part:
        path_part, frag = path_part.split('#', 1)
    if not path_part or path_part.endswith('/'):
        return None
    if path_part.startswith('/'):
        candidate = (root / path_part.lstrip('/')).resolve()
    else:
        candidate = (base_dir / path_part).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    digest = hashes.get(candidate)
    if not digest or candidate.suffix.lower() not in STATIC_EXT:
        return None
    stamped = _stamp_path(path_part, digest)
    if stamped == path_part:
        return None
    out = stamped
    if sep:
        out += '?' + query
    if frag is not None:
        out += '#' + frag
    return out


def rewrite_text(text, suffix, base_dir, root, hashes):
    def attr(match):
        stamped = version_url(match.group('url'), base_dir, root, hashes)
        if not stamped:
            return match.group(0)
        return f"{match.group(1)}{match.group('q')}{stamped}{match.group('q')}"

    def css(match):
        stamped = version_url(match.group('url'), base_dir, root, hashes)
        if not stamped:
            return match.group(0)
        quote = match.group('q') or ''
        return f'url({quote}{stamped}{quote})'

    def js(match):
        raw = match.group('url') + (match.group('query') or '')
        stamped = version_url(raw, base_dir, root, hashes)
        if not stamped:
            return match.group(0)
        quote = match.group('q')
        return f'{quote}{stamped}{quote}'

    def srcset(match):
        changed = False
        parts = []
        for item in match.group('body').split(','):
            piece = item.strip()
            if not piece:
                continue
            bits = piece.split()
            stamped = version_url(bits[0], base_dir, root, hashes)
            if stamped:
                changed = True
                bits[0] = stamped
            parts.append(' '.join(bits))
        if not changed:
            return match.group(0)
        return f"{match.group(1)}{match.group('q')}{', '.join(parts)}{match.group('q')}"

    if suffix == '.html':
        text = _SRCSET.sub(srcset, text)
        text = _ATTR.sub(attr, text)
        text = _CSS_URL.sub(css, text)
    elif suffix in {'.css', '.svg'}:
        text = _CSS_URL.sub(css, text)
        if suffix == '.svg':
            text = _ATTR.sub(attr, text)
    elif suffix in {'.js', '.mjs'}:
        text = _JS_URL.sub(js, text)
    return text


def build_asset_index(root):
    """Hash static files and rewrite HTML/CSS/JS so each asset URL changes when its bytes change."""
    root = Path(root).resolve()
    hashes = {}
    files = [path for path in root.rglob('*') if path.is_file()]
    for path in files:
        if path.suffix.lower() in STATIC_EXT:
            hashes[path.resolve()] = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    bodies = {}

    def apply(path):
        if path.name in SKIP_REWRITE or path.suffix.lower() not in {'.html', '.css', '.js', '.mjs', '.svg'}:
            return
        try:
            original = path.read_text(encoding='utf-8')
        except UnicodeError:
            return
        rewritten = rewrite_text(original, path.suffix.lower(), path.parent.resolve(), root, hashes)
        if rewritten == original:
            return
        data = rewritten.encode('utf-8')
        bodies[path.resolve()] = data
        if path.suffix.lower() in STATIC_EXT:
            hashes[path.resolve()] = hashlib.sha256(data).hexdigest()[:12]

    for suffix in ('.svg', '.css', '.js', '.mjs'):
        for path in files:
            if path.suffix.lower() == suffix:
                apply(path)
    for path in files:
        if path.suffix.lower() == '.css':
            apply(path)
    for path in files:
        if path.suffix.lower() == '.html':
            apply(path)
    return {'hashes': hashes, 'bodies': bodies}


class PreviewServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, address, store, directory=SITE, production=None, *, allow_test_submissions=False):
        self.store = store
        self.production = production
        self.legal = load_policy_state(RETENTION_DAYS)
        self.allow_test_submissions = allow_test_submissions
        if production is not None:
            prepare_store(store)
        self.attempts = defaultdict(deque)
        self.rate_lock = threading.Lock()
        self.asset_index = build_asset_index(directory)
        super().__init__(address, partial(Handler, directory=str(directory)))

    def rate_allowed(self, client):
        now = time.monotonic()
        with self.rate_lock:
            # Bound inactive limiter memory during long preview sessions.
            if len(self.attempts) > 1000:
                self.attempts = defaultdict(deque, {key: queue for key, queue in self.attempts.items()
                    if queue and queue[-1] > now - 600})
            queue = self.attempts[client]
            while queue and queue[0] < now - 600:
                queue.popleft()
            if len(queue) >= 10:
                return False
            queue.append(now)
            return True


class Handler(SimpleHTTPRequestHandler):
    server_version = 'ShinoXPreview/1.0'
    protocol_version = 'HTTP/1.1'

    def log_message(self, format, *args):
        # Never print request bodies, query strings, or contact details.
        print('%s %s' % (self.command, urlsplit(self.path).path), flush=True)

    def end_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'strict-origin-when-cross-origin')
        self.send_header('X-Frame-Options', 'SAMEORIGIN')
        self.send_header('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        if not any(header.lower().startswith(b'cache-control:') for header in self._headers_buffer):
            self.send_header('Cache-Control', getattr(self, '_static_cache', 'no-store'))
        super().end_headers()

    def send_error(self, code, message=None, explain=None):
        # Render the real public error page without exposing filesystem details.
        if code == 404:
            public = Path(self.directory).resolve()
            page = (public / '404.html').resolve()
            if page.is_relative_to(public) and page.is_file():
                cached = getattr(self.server, 'asset_index', {}).get('bodies', {}).get(page)
                content = cached.decode('utf-8') if cached is not None else page.read_text(encoding='utf-8')
                # Relative CSS, logos and links must resolve at nested missing routes too.
                content = re.sub(r'<head\b[^>]*>', lambda match: match.group() + '<base href="/">', content, count=1, flags=re.I)
                body = content.encode('utf-8')
                self.send_response(404)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(body)
                return
        return super().send_error(code, message, explain)

    def json_response(self, code, body):
        content = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(content)

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == '/api/status':
            config = self.server.production
            if config:
                return self.json_response(200, {'mode': 'production', 'persistence': True,
                    'emailConfigured': True, 'acceptingLeads': config.live and self.server.legal['ready'],
                    'legalReviewAccepted': self.server.legal['ready'],
                    'privacyPolicyVersion': PRIVACY_POLICY_VERSION,
                    'bookingConfirmation': False, 'retentionDays': RETENTION_DAYS,
                    'retentionPurge': 'every_60_seconds'})
            return self.json_response(200, {'mode': 'local-preview', 'persistence': True,
                'emailConfigured': False, 'acceptingLeads': False, 'bookingConfirmation': False,
                'legalReviewAccepted': False, 'privacyPolicyVersion': PRIVACY_POLICY_VERSION,
                'retentionDays': RETENTION_DAYS, 'retentionPurge': 'on_startup'})
        if route in ('/api/admin/leads', '/api/admin/export.csv'):
            config = self.server.production
            if not config or not config.authorized(self.headers.get('Authorization', '')):
                self.send_response(401)
                self.send_header('WWW-Authenticate', 'Bearer realm="ShinoX admin"')
                self.send_header('Content-Length', '0')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                return
            records = list_leads(self.server.store, 200)
            if route == '/api/admin/leads':
                return self.json_response(200, {'ok': True, 'records': records})
            data = export_csv(records)
            self.send_response(200)
            self.send_header('Content-Type', 'text/csv; charset=utf-8')
            self.send_header('Content-Disposition', 'attachment; filename="shinox-leads.csv"')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(data)
            return
        if route.startswith('/api/'):
            return self.json_response(404, {'ok': False, 'message': '找不到此服務。'})
        return super().do_GET()

    def do_HEAD(self):
        if urlsplit(self.path).path.startswith('/api/'):
            return self.do_GET()
        return super().do_HEAD()

    def do_POST(self):
        route = urlsplit(self.path).path
        if route not in ('/api/leads', '/api/booking-requests'):
            return self.json_response(404, {'ok': False, 'message': '找不到此服務。'})
        config = self.server.production
        if ((config is not None and not (config.live and self.server.legal['ready']))
                or (config is None and not self.server.allow_test_submissions)):
            return self.json_response(503, {'ok': False, 'message': '表單尚未正式開放，請先使用電話或 Email。'})
        origin = self.headers.get('Origin', '')
        try:
            parsed = urlsplit(origin)
            valid_origin = (parsed.scheme in ('http', 'https') and bool(parsed.netloc)
                and not parsed.username and not parsed.password
                and not parsed.path and not parsed.query and not parsed.fragment)
        except ValueError:
            valid_origin = False
            parsed = urlsplit('')
        extras = {item.strip() for item in os.environ.get('SHINOX_ALLOWED_ORIGINS', '').split(',') if item.strip()}
        # Host is the browser-visible host; additional reverse proxy origins must be explicit.
        same_origin = valid_origin and parsed.netloc == self.headers.get('Host')
        if config is not None:
            origin_allowed = valid_origin and origin == config.origin
        else:
            origin_allowed = valid_origin and (same_origin or origin in extras)
        if not origin_allowed:
            return self.json_response(403, {'ok': False, 'message': '請從本站頁面送出表單。'})
        if not self.server.rate_allowed(self.client_address[0]):
            return self.json_response(429, {'ok': False, 'message': '送出次數過多，請稍後再試或電話聯絡。'})
        if self.headers.get_content_type() != 'application/json':
            return self.json_response(415, {'ok': False, 'message': '請使用 JSON 格式送出。'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            return self.json_response(413, {'ok': False, 'message': '表單內容大小不正確。'})
        try:
            payload = json.loads(self.rfile.read(length))
            booking = route == '/api/booking-requests'
            clean = validate_request(payload, booking)
        except (ValueError, UnicodeError) as error:
            message = str(error) if not isinstance(error, (json.JSONDecodeError, UnicodeError)) else '表單資料格式不正確。'
            return self.json_response(400, {'ok': False, 'message': message})
        try:
            kind = 'booking-request' if booking else 'lead'
            identifier = (add_lead(self.server.store, kind, clean) if config is not None
                          else self.server.store.add(kind, clean))
        except sqlite3.Error:
            return self.json_response(503, {'ok': False, 'message': '暫時無法儲存，請改用電話或 Email 聯絡。'})
        if config is not None:
            emailed = deliver_pending(self.server.store, config, identifier)
            message = ('展示洽詢已收到，展示地點與時段仍須專人確認。' if booking
                       else '您的設備與建場洽詢已收到，我們會盡快與您聯絡。')
            return self.json_response(201, {'ok': True, 'requestId': identifier,
                'status': 'received', 'emailSent': emailed, 'bookingConfirmed': False,
                'message': message})
        message = ('展示洽詢已儲存於本機預覽；尚未確認地點、日期或時段，也未通知業務。請電話聯絡完成安排。'
                   if booking else '詢問已儲存於本機預覽；尚未寄送或通知業務。請使用電話或 Email 完成聯絡。')
        return self.json_response(201, {'ok': True, 'requestId': identifier,
            'status': 'received_locally', 'emailSent': False, 'bookingConfirmed': False, 'message': message})

    def list_directory(self, path):
        self.send_error(404)
        return None

    def send_head(self):
        # Restrict symlinks and static access to the intended public site directory.
        parts = urlsplit(self.path)
        stripped = strip_fingerprint(parts.path)
        self._fingerprinted = stripped != parts.path
        if self._fingerprinted:
            self.path = urlunsplit(('', '', stripped, parts.query, ''))
        resolved = Path(self.translate_path(self.path)).resolve()
        public = Path(self.directory).resolve()
        if not resolved.is_relative_to(public):
            self.send_error(404)
            return None
        if resolved.is_dir():
            resolved = (resolved / 'index.html').resolve()
            if not resolved.is_file() or not resolved.is_relative_to(public):
                self.send_error(404)
                return None
        self._static_cache = cache_header(resolved, self._fingerprinted)
        ranged = self.command == 'GET' and bool(self.headers.get('Range'))
        if resolved.suffix.lower() in TEXT_EXT and resolved.is_file() and not ranged:
            cached = self.server.asset_index['bodies'].get(resolved)
            self._send_bytes(resolved, cached if cached is not None else resolved.read_bytes())
            return None
        # Range has meaning only for GET; HEAD describes the full representation.
        if self.command != 'GET' or not self.headers.get('Range') or not resolved.is_file():
            return super().send_head()
        size = resolved.stat().st_size
        match = re.fullmatch(r'bytes=(\d*)-(\d*)', self.headers['Range'].strip())
        if not match or not any(match.groups()) or any(len(part) > 20 for part in match.groups()):
            return self.range_error(size)
        first, last = match.groups()
        if not first:
            suffix = int(last)
            if suffix == 0:
                return self.range_error(size)
            start, end = max(0, size - suffix), size - 1
        else:
            start, end = int(first), min(int(last), size - 1) if last else size - 1
        if start >= size or start > end:
            return self.range_error(size)
        file = resolved.open('rb')
        file.seek(start)
        self._range_remaining = end - start + 1
        self.send_response(206)
        self.send_header('Content-Type', self.guess_type(str(resolved)))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.send_header('Content-Length', str(self._range_remaining))
        self.end_headers()
        return file

    def _send_bytes(self, resolved, payload):
        encoding = None
        accept = self.headers.get('Accept-Encoding', '')
        if len(payload) >= 256 and re.search(r'\bgzip\b', accept) and 'gzip;q=0' not in accept.replace(' ', ''):
            compressed = gzip.compress(payload, compresslevel=5)
            if len(compressed) + 16 < len(payload):
                payload = compressed
                encoding = 'gzip'
        self.send_response(200)
        ctype = self.guess_type(str(resolved))
        if ctype.startswith('text/') or ctype in ('application/javascript', 'text/javascript', 'image/svg+xml'):
            if 'charset' not in ctype:
                ctype += '; charset=utf-8'
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Vary', 'Accept-Encoding')
        if encoding:
            self.send_header('Content-Encoding', encoding)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(payload)

    def range_error(self, size):
        self.send_response(416)
        self.send_header('Content-Range', f'bytes */{size}')
        self.send_header('Content-Length', '0')
        self.end_headers()
        return None

    def copyfile(self, source, outputfile):
        remaining = getattr(self, '_range_remaining', None)
        if remaining is None:
            return super().copyfile(source, outputfile)
        try:
            while remaining:
                block = source.read(min(64 * 1024, remaining))
                if not block:
                    break
                outputfile.write(block)
                remaining -= len(block)
        finally:
            del self._range_remaining


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=3003)
    parser.add_argument('--db', default=str(ROOT.parent / 'work' / 'shinox-runtime' / 'requests.sqlite3'))
    parser.add_argument('--production', action='store_true',
                        help='Require HTTPS reverse proxy, durable private DB and SMTP secrets')
    args = parser.parse_args()
    config = ProductionConfig() if args.production else None
    db_path = Path(args.db).resolve()
    if config is not None:
        if db_path.is_relative_to(SITE.resolve()) or db_path.is_relative_to(ROOT.resolve()):
            parser.error('Production DB must live outside the repository and public site')
        if not os.environ.get('SHINOX_DB_PATH') or db_path != Path(os.environ['SHINOX_DB_PATH']).resolve():
            parser.error('Set SHINOX_DB_PATH to an explicit persistent-volume path and pass it as --db')
    store = RequestStore(db_path)
    server = PreviewServer((args.host, args.port), store, production=config)
    if config:
        def notification_worker():
            while True:
                try:
                    if config.live and server.legal['ready']:
                        deliver_pending(store, config)
                    cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat()
                    with store.connect() as db:
                        db.execute('DELETE FROM requests WHERE created_at < ?', (cutoff,))
                        db.execute('DELETE FROM notifications WHERE request_id NOT IN (SELECT id FROM requests)')
                except (OSError, sqlite3.Error):
                    pass  # Never log contact data or SMTP secrets.
                time.sleep(60)
        threading.Thread(target=notification_worker, daemon=True).start()
    print(('ShinoX production service: live=' + str(config.live) if config
           else 'ShinoX local review: no email or booking confirmation'), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
