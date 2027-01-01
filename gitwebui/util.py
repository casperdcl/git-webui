"""Shared helpers for gitwebui: Monaco cache, language guessing, git subprocess."""
import base64
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import unquote

import platformdirs
from tqdm import tqdm


def settings_path(app):
    return platformdirs.user_config_path('gitwebui', 'git') / f'{app}.json'


def load_settings(app):
    try:
        return json.loads(settings_path(app).read_text())
    except (OSError, ValueError):
        return {}


def stage_file(path, data):
    """Write bytes to a temp file next to `path`; return its path (caller replaces it)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return tmp


def write_atomic(path, data):
    """Write bytes via a temp file in the same directory, then os.replace."""
    tmp = stage_file(path, data)
    try:
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def save_settings(app, data):
    write_atomic(settings_path(app), json.dumps(data).encode())


class _Server(ThreadingHTTPServer):
    def server_bind(self):
        # skip socket.getfqdn(host) as
        # reverse DNS hangs ~35s on macos
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def bind_server(handler_class, start=44884):
    for port in range(start, start + 100):
        try:
            return _Server(('127.0.0.1', port), handler_class)
        except OSError:
            continue
    raise RuntimeError(f'no free port from {start}')


LANGS = {
    '.py': 'python', '.js': 'javascript', '.mjs': 'javascript', '.ts': 'typescript',
    '.json': 'json', '.html': 'html', '.htm': 'html', '.css': 'css', '.md': 'markdown',
    '.sh': 'shell', '.bash': 'shell', '.yaml': 'yaml', '.yml': 'yaml', '.toml': 'toml', '.c': 'c',
    '.h': 'c', '.cpp': 'cpp', '.cc': 'cpp', '.rs': 'rust', '.go': 'go', '.java': 'java',
    '.rb': 'ruby', '.php': 'php', '.lua': 'lua', '.xml': 'xml', '.sql': 'sql', '.csv': 'plaintext',
    '.txt': 'plaintext'}

SHEBANG = {
    'python': 'python', 'python3': 'python', 'bash': 'shell', 'sh': 'shell', 'zsh': 'shell',
    'node': 'javascript', 'ruby': 'ruby', 'perl': 'perl', 'php': 'php', 'lua': 'lua'}

MONACO_VERSION = '0.58.0'
MONACO_URL = f'https://registry.npmjs.org/monaco-editor/-/monaco-editor-{MONACO_VERSION}.tgz'
MONACO_SHA512 = (
    'Lj5hlfT4zdM5GSG9VxTHslWnwibGBvO6d9Mq/+9zmb1CkTZnib4+uAZUKl1zg+tMHRgY2OGax6hHKZNBtldR1g==')


def ensure_monaco():
    """Fetch Monaco min/vs once into the user cache; None for CDN fallback."""
    cache = platformdirs.user_cache_path('gitwebui', 'git') / 'monaco'
    dest = cache / f'monaco-{MONACO_VERSION}' / 'min' / 'vs'
    if (dest / 'loader.js').is_file():
        return dest
    tmpdir = cache / f'.monaco-{MONACO_VERSION}.tmp'
    tgz = tmpdir.with_suffix('.tgz')
    try:
        cache.mkdir(parents=True, exist_ok=True)
        offset, total = 0, None  # resume with Range requests if the connection drops
        with tqdm(total=None, unit='B', unit_scale=True, desc='Downloading Monaco') as bar:
            for attempt in range(5):
                try:
                    req = urllib.request.Request(
                        MONACO_URL, headers={'Range': f'bytes={offset}-'} if offset else {})
                    with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310
                        if resp.status == 206:  # resumed: Content-Range carries the full size
                            total = int(resp.headers['Content-Range'].rsplit('/', 1)[-1])
                        else:  # server ignored Range: restart from scratch
                            total = int(resp.headers.get('Content-Length') or 0)
                            offset = 0
                        bar.total = total or None
                        bar.n = offset
                        with open(tgz, 'ab' if offset else 'wb') as fh:
                            while chunk := resp.read(65536):
                                fh.write(chunk)
                                bar.update(len(chunk))
                    if total and tgz.stat().st_size < total:  # silent early EOF
                        raise OSError('incomplete download')
                    break
                except (OSError, urllib.error.URLError, http.client.HTTPException):
                    offset = tgz.stat().st_size if tgz.exists() else 0
                    if offset >= (total or 1 << 62) or attempt == 4:
                        raise
                    time.sleep(2**attempt)
        if hashlib.sha512(tgz.read_bytes()).digest() != base64.b64decode(MONACO_SHA512):
            raise ValueError('Monaco checksum mismatch')
        tmpdir.mkdir(exist_ok=True)
        with tarfile.open(tgz) as tar:
            members = [m for m in tar.getmembers() if m.name.startswith('package/min/vs/')]
            tar.extractall(tmpdir, members=members)  # nosec B202
            # filter='data' # py>=3.12
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmpdir / 'package' / 'min' / 'vs', dest)
        for old in cache.glob('monaco-*'):  # drop stale versions
            if old != dest.parent.parent:
                shutil.rmtree(old, ignore_errors=True)
    except (OSError, ValueError, urllib.error.URLError, tarfile.TarError):
        shutil.rmtree(tmpdir, ignore_errors=True)
        tgz.unlink(missing_ok=True)
        return None
    finally:
        tgz.unlink(missing_ok=True)
    return dest


def monaco_urls(vs_dir):
    # local cache when present; CDN only if the download failed
    if vs_dir:
        return '/vs/loader.js', '/vs'
    return (f'https://cdn.jsdelivr.net/npm/monaco-editor@{MONACO_VERSION}/min/vs/loader.js',
            f'https://cdn.jsdelivr.net/npm/monaco-editor@{MONACO_VERSION}/min/vs')


# Shared page fragments, interpolated into each tool's HTML via send_page.
# Placeholders in a fragment (e.g. __TOKEN__) are substituted after the
# fragment itself, so fragments must come first in the replacements dict.
MONACO_HEAD_JS = '''<script>require.config({paths:{vs:'__MONACO_PATH__'}});
const TOKEN = '__TOKEN__';'''

THEME_JS = '''// # noqa: E501
  const scheme = window.matchMedia('(prefers-color-scheme: dark)');
  const applyTheme = () => monaco.editor.setTheme(scheme.matches ? 'vs-dark' : 'vs');
  applyTheme(); scheme.addEventListener('change', applyTheme);
  const lang = await (await fetch('/lang')).text();
  const get = async p => await (await fetch(p)).text();'''

VIEW_CONTROLS_HTML = '''<!-- # noqa: E501 -->
<label>View <select id=opt-view><option value=side>Side by side</option><option value=inline>Inline</option></select></label>
<label><input type=checkbox id=opt-hide> Hide unchanged</label><label>Context <input type=number id=opt-context min=0 max=50 value=3></label>
<label><input type=checkbox id=opt-wrap> Wrap</label><label><input type=checkbox id=opt-minimap> Minimap</label>
<label><input type=checkbox id=opt-sticky> Sticky headers</label><label><input type=checkbox id=opt-fold checked> Folding</label>
<label><input type=checkbox id=opt-brackets checked> Brackets</label>
<label><input type=checkbox id=opt-lines checked> Linenums</label>
<label><input type=checkbox id=opt-resize checked> Resize panes</label><button id=save-settings>Save settings</button>'''

EDITOR_OPTS_JS = '''// # noqa: E501
const editorOpts = () => ({fontFamily: '"Ubuntu Mono", ui-monospace, monospace', automaticLayout: true, wordWrap: __WORD_WRAP__,
    diffWordWrap: __DIFF_WORD_WRAP__, minimap: {enabled: opts.minimap}, scrollbar: {vertical: opts.minimap ? 'hidden' : 'auto'},
    stickyScroll: {enabled: opts.sticky}, folding: __FOLDING__,
    bracketPairColorization: {enabled: __BRACKETS__}, lineNumbers: __LINE_NUMBERS__,
    enableSplitViewResizing: opts.resize, quickSuggestions: {other: false, comments: false, strings: false},
    suggestions: {showStatusBar: false}});'''

SETTINGS_CORE_JS = '''// # noqa: E501
const BINDINGS = [], dirty = new Set();  // user edits before /settings lands must not be clobbered
const bind = (id, key, parse = v => v) => { const el = __EL__; BINDINGS.push([el, key]);
  el.value = opts[key]; if (el.type === 'checkbox') el.checked = !!opts[key];
  el.onchange = () => { dirty.add(key); opts[key] = parse(el.type === 'checkbox' ? el.checked : el.value);
    applyOptions();__BIND_EXTRA__}; };
const syncControls = () => { for (const [el, key] of BINDINGS) {
    el.value = opts[key]; if (el.type === 'checkbox') el.checked = !!opts[key]; }
  applyOptions();__SYNC_EXTRA__};
fetch('/settings').then(r => r.json()).then(s => {
  for (const [k, v] of Object.entries(s)) if (!dirty.has(k)) opts[k] = v;__FETCH_EXTRA__syncControls();
}).catch(() => syncControls());  // keep defaults, but still mark settings as loaded'''

HIDE_UNCHANGED_JS = (
    'hideUnchangedRegions: {enabled: __HIDE_ENABLED__, contextLineCount: opts.context, '
    'minimumLineCount: 10, revealLineCount: 10}')

EXIT_JS = '''// # noqa: E501
  document.getElementById('exit').onclick = async () => {
    await fetch('/exit', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN}}); window.close(); };'''


def read(path):
    p = Path(path)
    data = p.read_bytes() if p.is_file() else b''
    if b'\x00' in data:
        raise ValueError(f'binary file: {path}')
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError(f'non-UTF-8 file: {path}') from None


def guess_lang(path, text):
    if text.startswith('#!'):
        tokens = text.splitlines()[0][2:].split()  # e.g. ['/usr/bin/env', '-S', 'python3', '-u']
        interp = next((t.rsplit('/', 1)[-1] for t in reversed(tokens) if not t.startswith('-')),
                      '')
        if interp in SHEBANG:
            return SHEBANG[interp]
    if lang := LANGS.get(Path(path).suffix.lower()):
        return lang
    if Path(path).name == '.gitconfig' or Path(path).suffix.lower() == '.ini':
        return 'ini'
    if first := text.lstrip().splitlines()[:1]:
        if first[0].startswith(('{', '[')):
            return 'json'
        if first[0].startswith('<'):
            return 'xml'
    return 'plaintext'


class BaseHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_bytes(self, data, content_type, status=200):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_text(self, body, status=200):
        data = body.encode() if isinstance(body, str) else body
        self.send_bytes(data, 'text/plain; charset=utf-8', status)

    def send_json(self, obj, status=200):
        self.send_bytes(json.dumps(obj).encode(), 'application/json; charset=utf-8', status)

    def send_page(self, html, replacements):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        for placeholder, value in replacements.items():
            html = html.replace(placeholder, value)
        self.wfile.write(html.encode())

    def shutdown_server(self):
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def require_token(self, token):
        if self.headers.get('X-Gitwebui-Token') != token:
            self.send_text('forbidden', 403)
            return False
        return True

    def handle_settings_get(self, app):
        self.send_json(load_settings(app))

    def handle_settings_post(self, app):
        try:
            save_settings(app, read_json_body(self))
        except (KeyError, ValueError, TypeError):
            self.send_text('bad request', 400)
            return False
        return True

    def handle_ping(self):
        self.server.last_ping = time.time()
        self.send_text('ok')

    def handle_exit(self):
        self.send_text('ok')
        self.shutdown_server()


def serve_vs(vs_dir, path):
    """(data, content_type) for a cached Monaco file under /vs/, else None."""
    if not vs_dir or not path.startswith('/vs/'):
        return None
    target = (vs_dir / unquote(path[4:])).resolve()
    if not target.is_relative_to(vs_dir) or not target.is_file():
        return None
    return (target.read_bytes(), {
        '.js': 'text/javascript', '.css': 'text/css', '.ttf': 'font/ttf',
        '.wasm': 'application/wasm'}.get(target.suffix, 'application/octet-stream'))


def read_body(handler):
    """Raw request body; raises KeyError/ValueError/TypeError on bad input."""
    length = int(handler.headers['Content-Length'])
    if length < 0:
        raise ValueError
    body = handler.rfile.read(length)
    if len(body) != length:
        raise ValueError
    return body


def read_json_body(handler):
    """Parsed JSON request body; raises KeyError/ValueError/TypeError on bad input."""
    return json.loads(read_body(handler))


def open_browser(url):
    import shutil
    import subprocess
    opener = next((w for n in ('termux-open', 'xdg-open', 'open') if (w := shutil.which(n))), None)
    if opener and not os.environ.get('GITWEBUI_NO_BROWSER'):
        subprocess.Popen([opener, url], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)  # nosec B603


def start_idle_watch(server, last_ping):
    """Shutdown `server` once the page has not pinged for 6s (or never loaded in 10s)."""
    started = time.time()
    while True:
        if last_ping() is None and time.time() - started > 10:
            break
        if last_ping() is not None and time.time() - last_ping() >= 6:
            break
        time.sleep(1)
    server.shutdown()


def run_server(handler_class, label, **fmt):
    """Bind, announce, open the browser, idle-watch, and serve until shutdown."""
    server = bind_server(handler_class)
    server.last_ping = None  # idle-exit only after the page has pinged once
    url = f'http://127.0.0.1:{server.server_address[1]}/'
    print(label.format(url=url, **fmt), flush=True)
    open_browser(url)
    threading.Thread(target=start_idle_watch, args=(server, lambda: server.last_ping),
                     daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('Ctrl+C')
    return server


def run_git(repo, *args, check=True, text=True):
    """Run git in repo; return stdout (str/bytes) or raise RuntimeError(stderr)."""
    res = subprocess.run(['git', *args], cwd=repo, capture_output=True)  # nosec B603, B607
    if check and res.returncode:
        raise RuntimeError(res.stderr.decode('utf-8', errors='replace').strip())
    return res.stdout.decode('utf-8', errors='replace') if text else res.stdout


def verify_rev(repo, rev):
    """Return the full commit hash for rev, or None if it is not a commit."""
    try:
        return run_git(repo, 'rev-parse', '--verify', f'{rev}^{{commit}}').strip() or None
    except RuntimeError:
        return None
