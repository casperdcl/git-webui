#!/usr/bin/env python3
"""Browser-based git mergetool/difftool.

Usage:
  webmerge LOCAL BASE REMOTE MERGED  # git mergetool
  webmerge LEFT RIGHT                # git difftool
"""
import base64
import difflib
import http.client
import hashlib
import json
import os
import platformdirs
import secrets
import tarfile
import urllib.error
import urllib.request
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from tqdm import tqdm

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

# __MODE__: replaced with 'merge' or 'diff' by server
HTML = '''<!doctype html><title>webmerge</title><!-- # noqa: E501 -->
<meta charset=utf-8>
<style>[hidden]{display:none!important}:root{color-scheme:light dark}body{margin:0;font:14px system-ui;background:var(--bg,#fff);color:var(--fg,#111)}@media(prefers-color-scheme:dark){:root{--bg:#1e1e1e;--fg:#d4d4d4}}header{display:flex;gap:8px;padding:8px;align-items:center}
main{display:flex;flex-direction:column;height:calc(100vh - 52px)}
main>div{display:flex;flex-direction:column;border:1px solid #999;min-height:0}
main h2{margin:0;padding:4px 8px;font-size:12px;background:var(--pane,#eee)}@media(prefers-color-scheme:dark){:root{--pane:#2d2d2d}}
.ed{flex:1;min-height:0}.row{display:flex;flex:1;min-height:0}.row>div{flex:1;min-height:0}
#result-pane,#diff-pane{flex:1}</style>
<header><b>webmerge</b>
<span id=merge-controls><button id=local>Use LOCAL</button><button id=remote>Use REMOTE</button><button id=take-local>Take LOCAL hunk</button><button id=take-remote>Take REMOTE hunk</button></span><button id=save>Save &amp; Exit</button><button id=exit>Exit without Saving</button>
<label>View <select id=opt-view><option value=side>Side by side</option><option value=inline>Inline</option></select></label>
<label><input type=checkbox id=opt-hide> Hide unchanged</label><label>Context <input type=number id=opt-context min=0 max=50 value=3></label>
<label><input type=checkbox id=opt-wrap> Wrap</label><label><input type=checkbox id=opt-minimap> Minimap</label>
<label><input type=checkbox id=opt-sticky> Sticky scroll</label><label><input type=checkbox id=opt-fold checked> Folding</label>
<label><input type=checkbox id=opt-brackets checked> Brackets</label>
<label>Line numbers <select id=opt-lines><option value=on>On</option><option value=off>Off</option><option value=relative>Relative</option></select></label>
<label><input type=checkbox id=opt-resize checked> Resize panes</label><label><input type=checkbox id=opt-persist checked> Remember settings</label>
<span id=status></span></header>
<main>
<div id=diff-pane hidden><div id=multi-bar hidden><select id=files></select><span id=file-status></span></div><div class=ed id=diff></div></div>
<div class=row id=merge-panes>
<div><h2>BASE ↔ LOCAL</h2><div class=ed id=local-diff></div></div>
<div><h2>BASE ↔ REMOTE</h2><div class=ed id=remote-diff></div></div>
</div>
<div id=result-pane><h2>RESULT (editable)</h2><div class=ed id=result></div></div>
</main>
<script src="__MONACO_SRC__"></script>
<script>require.config({paths:{vs:'__MONACO_PATH__'}});
const TOKEN = '__TOKEN__';
require(['vs/editor/editor.main'], async () => {
  const scheme = window.matchMedia('(prefers-color-scheme: dark)');
  const applyTheme = () => monaco.editor.setTheme(scheme.matches ? 'vs-dark' : 'vs');
  applyTheme(); scheme.addEventListener('change', applyTheme);
  const lang = await (await fetch('/lang')).text();
  const get = async p => await (await fetch(p)).text();
  const opts = Object.assign({view: 'side', hide: false, context: 3, wrap: false, minimap: false,
    sticky: false, fold: true, brackets: true, lines: 'on', resize: true, persist: true},
    JSON.parse(localStorage.getItem('webmerge.opts') || '{}'));
  const allEditors = [], diffEditors = [];
  const editorOpts = () => ({automaticLayout: true, wordWrap: opts.wrap ? 'on' : 'off',
    diffWordWrap: opts.wrap ? 'on' : 'inherit', minimap: {enabled: opts.minimap},
    stickyScroll: {enabled: opts.sticky}, folding: opts.fold,
    bracketPairColorization: {enabled: opts.brackets}, lineNumbers: opts.lines,
    enableSplitViewResizing: opts.resize, quickSuggestions: {other: false, comments: false, strings: false},
    suggestions: {showStatusBar: false}});
  const applyOptions = () => {
    for (const e of allEditors) e.updateOptions(editorOpts());
    for (const e of diffEditors) e.updateOptions({renderSideBySide: opts.view === 'side',
      useInlineViewWhenSpaceIsLimited: opts.view === 'inline', hideUnchangedRegions: {enabled: opts.hide,
      contextLineCount: opts.context, minimumLineCount: 10, revealLineCount: 10}});
  };
  const saveOpts = () => { if (opts.persist) localStorage.setItem('webmerge.opts', JSON.stringify(opts));
    else localStorage.removeItem('webmerge.opts'); };
  const mkDiff = (id, a, b, editable = false) => {
    const e = monaco.editor.createDiffEditor(document.getElementById(id),
      {originalEditable: false, modifiedEditable: editable, ...editorOpts(),
       renderSideBySide: opts.view === 'side', useInlineViewWhenSpaceIsLimited: opts.view === 'inline',
       hideUnchangedRegions: {enabled: opts.hide, contextLineCount: opts.context,
         minimumLineCount: 10, revealLineCount: 10}});
    e.setModel({original: monaco.editor.createModel(a, lang), modified: monaco.editor.createModel(b, lang)});
    allEditors.push(e); diffEditors.push(e); return e; };
  const bind = (id, key, parse = v => v) => { const el = document.getElementById(id);
    el.value = opts[key]; if (el.type === 'checkbox') el.checked = !!opts[key];
    el.onchange = () => { opts[key] = parse(el.type === 'checkbox' ? el.checked : el.value);
      applyOptions(); saveOpts(); }; };
  bind('opt-view', 'view'); bind('opt-hide', 'hide'); bind('opt-context', 'context', Number);
  bind('opt-wrap', 'wrap'); bind('opt-minimap', 'minimap'); bind('opt-sticky', 'sticky');
  bind('opt-fold', 'fold'); bind('opt-brackets', 'brackets'); bind('opt-lines', 'lines');
  bind('opt-resize', 'resize'); bind('opt-persist', 'persist');
  if ('__MODE__' === 'multi') {
    document.getElementById('merge-controls').hidden = true;
    document.getElementById('result-pane').hidden = true;
    document.getElementById('save').hidden = true;
    document.getElementById('diff-pane').hidden = false;
    document.getElementById('multi-bar').hidden = false;
    const files = JSON.parse(await (await fetch('/files')).text());
    const sel = document.getElementById('files');
    for (const f of files) { const o = document.createElement('option'); o.value = f.name; o.textContent = f.name + ' (' + f.status + ')'; sel.appendChild(o); }
    const diff = mkDiff('diff', '', '', false);
    const show = async () => { const name = encodeURIComponent(sel.value);
      diff.setModel({original: monaco.editor.createModel(await get('/file/left/' + name), lang),
                     modified: monaco.editor.createModel(await get('/file/right/' + name), lang)});
      document.getElementById('file-status').textContent = sel.value; };
    sel.onchange = show; show();
  } else if ('__MODE__' === 'diff') {
    document.getElementById('merge-controls').hidden = true;
    document.getElementById('merge-panes').hidden = true;
    document.getElementById('result-pane').hidden = true;
    document.getElementById('diff-pane').hidden = false;
    const diff = mkDiff('diff', await get('/file/left'), await get('/file/right'), true);
    document.getElementById('save').onclick = async e => {  // write edited right side back to $REMOTE
      e.target.disabled = true;
      const res = await fetch('/save', {method: 'POST', headers: {'X-Webmerge-Token': TOKEN}, body: diff.getModifiedEditor().getValue()});
      document.getElementById('status').textContent = res.ok ? 'Saved — closing…' : 'Save failed';
      if (res.ok) setTimeout(() => window.close(), 300);
    };
  } else {
    const [b, l, r, m] = await Promise.all([get('/file/base'), get('/file/local'), get('/file/remote'), get('/file/merged')]);
    const localDiff = mkDiff('local-diff', b, l), remoteDiff = mkDiff('remote-diff', b, r);
    const result = monaco.editor.create(document.getElementById('result'),
      {value: m, language: lang, ...editorOpts()});
    allEditors.push(result);
    const takeHunk = async (diffEditor, side) => {  // splice the current change's side into RESULT
      const changes = await diffEditor.getLineChanges();
      if (!changes?.length) { document.getElementById('status').textContent = 'No changes to take'; return; }
      const pos = diffEditor.getOriginalEditor().getPosition()?.lineNumber ?? 1;
      const change = changes.find(c => pos >= c.originalRange.startLineNumber && pos <= c.originalRange.endLineNumber) || changes[0];
      const NL = String.fromCharCode(10);
      const baseLines = b.split(NL).slice(change.originalRange.startLineNumber - 1, change.originalRange.endLineNumber);
      const sideLines = (side === 'local' ? l : r).split(NL).slice(change.modifiedRange.startLineNumber - 1, change.modifiedRange.endLineNumber);
      const text = result.getValue(), at = text.indexOf(baseLines.join(NL));
      if (at < 0) { document.getElementById('status').textContent = 'Hunk not found in RESULT (already edited?)'; return; }
      result.setValue(text.slice(0, at) + sideLines.join(NL) + text.slice(at + baseLines.join(NL).length));
    };
    document.getElementById('take-local').onclick = () => takeHunk(localDiff, 'local');
    document.getElementById('take-remote').onclick = () => takeHunk(remoteDiff, 'remote');
    // Sync the two BASE panes with each other (each DiffEditor already syncs its own pair).
    let syncing = false;
    const sync = (from, to) => { if (syncing) return; syncing = true;
      to.getOriginalEditor().setScrollTop(from.getOriginalEditor().getScrollTop()); syncing = false; };
    localDiff.getOriginalEditor().onDidScrollChange(() => sync(localDiff, remoteDiff));
    remoteDiff.getOriginalEditor().onDidScrollChange(() => sync(remoteDiff, localDiff));
    document.getElementById('local').onclick = () => result.setValue(l);
    document.getElementById('remote').onclick = () => result.setValue(r);
    document.getElementById('save').onclick = async e => {
      e.target.disabled = true;
      const res = await fetch('/save', {method: 'POST', headers: {'X-Webmerge-Token': TOKEN}, body: result.getValue()});
      document.getElementById('status').textContent = res.ok ? 'Saved — closing…'
        : res.status === 409 ? 'Conflict markers remain — fix and save again' : 'Save failed';
      if (res.ok) setTimeout(() => window.close(), 300); else e.target.disabled = false;
    };
  }
  document.getElementById('exit').onclick = async () => {
    await fetch('/exit', {method: 'POST', headers: {'X-Webmerge-Token': TOKEN}}); window.close(); };
  setInterval(() => fetch('/ping'), 2000); // server exits once the tab closes
});</script>'''


MONACO_VERSION = '0.52.2'
MONACO_URL = f'https://registry.npmjs.org/monaco-editor/-/monaco-editor-{MONACO_VERSION}.tgz'
MONACO_SHA512 = ('GEQWEZmfkOGLdd3XK8ryrfWz3AIP8YymVXiPHEdewrUq7mh0qrKrfHLNCXcbB6sTnMLnOZ3zt'
                 'SiKcciFUkIJwQ==')


def ensure_monaco():
    """Fetch Monaco min/vs once into the user cache; return its dir, or None for CDN fallback."""
    cache = Path(platformdirs.user_cache_dir('webmerge', 'python'))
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
                    with urllib.request.urlopen(req, timeout=30) as resp:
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
                    time.sleep(2 ** attempt)
        if hashlib.sha512(tgz.read_bytes()).digest() != base64.b64decode(MONACO_SHA512):
            raise ValueError('Monaco checksum mismatch')
        tmpdir.mkdir(exist_ok=True)
        with tarfile.open(tgz) as tar:
            members = [m for m in tar.getmembers() if m.name.startswith('package/min/vs/')]
            tar.extractall(tmpdir, members=members, filter='data')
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
        interp = next((t.rsplit('/', 1)[-1] for t in reversed(tokens)
                       if not t.startswith('-')), '')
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


def has_markers(text):
    return any(line[:7] in ('<<<<<<<', '=======', '>>>>>>>', '|||||||')
               and (len(line) == 7 or line[7] in ' \t') for line in text.splitlines())


def auto_merge(base, local, remote):
    """3-way merge; conflicts fallback to base"""
    bl, ll, rl = (t.splitlines(keepends=True) for t in (base, local, remote))

    def matched(other):
        return {a + i: b + i for a, b, size in
                difflib.SequenceMatcher(a=bl, b=other, autojunk=False).get_matching_blocks()
                for i in range(size)}

    lm, rm = matched(ll), matched(rl)
    out, i, j, k = [], 0, 0, 0
    while i < len(bl):
        if i in lm and i in rm:  # line unchanged on both sides
            out.append(bl[i])
            i, j, k = i + 1, lm[i] + 1, rm[i] + 1
            continue
        i1, j1, k1 = i, j, k
        while i < len(bl) and not (i in lm and i in rm):
            i, j, k = i + 1, j + 1, k + 1
        seg_b, seg_l, seg_r = bl[i1:i], ll[j1:j], rl[k1:k]
        out.extend(seg_r if seg_l == seg_b else seg_l if seg_r == seg_b
                   else seg_l if seg_l == seg_r else seg_b)
    out.extend(ll[j:] if ll[j:] == rl[k:] else ll[j:] if rl[k:] == bl[i:]
               else rl[k:] if ll[j:] == bl[i:] else bl[i:])
    return ''.join(out)


def main():
    argv = sys.argv
    if len(argv) == 3 and Path(argv[1]).is_dir() and Path(argv[2]).is_dir():
        mode = 'multi'
        left, right = map(Path, argv[1:])
        paths = {'left': left, 'right': right}
    elif len(argv) == 3:
        mode = 'diff'
        left, right = map(Path, argv[1:])
        paths = {'left': left, 'right': right}
    elif len(argv) == 5:
        mode = 'merge'
        local, base, remote, merged = map(Path, argv[1:])
        paths = {'local': local, 'base': base, 'remote': remote, 'merged': merged}
    else:
        print(__doc__, file=sys.stderr)
        return 2
    if mode == 'multi':
        texts = {}
        for side, root in (('left', left), ('right', right)):
            for p in root.rglob('*'):
                if p.is_file():
                    texts.setdefault(p.relative_to(root).as_posix(), {})[side] = p
        for rel in sorted(texts):
            try:
                sides = {side: read(p) for side, p in texts[rel].items()}
            except ValueError:
                del texts[rel]  # binary / non-UTF-8
                continue
            if len(sides) == 1 or sides.get('left') != sides.get('right'):
                texts[rel] = sides
            else:
                del texts[rel]
        if not texts:
            print('webmerge: no differing files', file=sys.stderr)
            return 2
        rel0 = next(iter(texts))
        lang = guess_lang(rel0, next(iter(texts[rel0].values())))
        anchor = right
    else:
        try:
            texts = {name: read(p) for name, p in paths.items()}
        except ValueError as e:
            print(f'webmerge: {e}', file=sys.stderr)
            return 2
        if mode == 'merge':
            texts['merged'] = auto_merge(texts['base'], texts['local'], texts['remote'])
        anchor = paths.get('merged') or paths['right']  # language from the output/newer file
        lang = guess_lang(anchor, texts['merged' if mode == 'merge' else 'right'])
    last_ping = None  # idle-exit only after the page has pinged once
    saved = False
    token = secrets.token_urlsafe(16)
    vs_dir = ensure_monaco()
    if vs_dir:  # serve Monaco from the local cache; CDN only if the download failed
        monaco_src, monaco_path = '/vs/loader.js', '/vs'
    else:
        monaco_src = (f'https://cdn.jsdelivr.net/npm/monaco-editor@{MONACO_VERSION}'
                      '/min/vs/loader.js')
        monaco_path = f'https://cdn.jsdelivr.net/npm/monaco-editor@{MONACO_VERSION}/min/vs'

    class Handler(BaseHTTPRequestHandler):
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

        def do_GET(self):
            nonlocal last_ping
            if self.path == '/':
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                html = (HTML.replace('__MODE__', mode).replace('__TOKEN__', token)
                        .replace('__MONACO_SRC__', monaco_src)
                        .replace('__MONACO_PATH__', monaco_path))
                self.wfile.write(html.encode())
            elif mode == 'multi' and self.path == '/files':
                self.send_text(json.dumps([
                    {'name': rel,
                     'status': ('modified' if len(sides) == 2
                                else 'added' if 'right' in sides else 'deleted')}
                    for rel, sides in sorted(texts.items())]))
            elif mode == 'multi' and self.path.startswith(('/file/left/', '/file/right/')):
                _, _, side, rel = self.path.split('/', 3)
                self.send_text(texts.get(unquote(rel), {}).get(side, ''))
            elif self.path.startswith('/file/') and self.path[6:] in texts:
                self.send_text(texts[self.path[6:]])
            elif vs_dir and self.path.startswith('/vs/'):
                target = (vs_dir / unquote(self.path[4:])).resolve()
                if target.is_relative_to(vs_dir) and target.is_file():
                    types = {'.js': 'text/javascript', '.css': 'text/css',
                             '.ttf': 'font/ttf', '.wasm': 'application/wasm'}
                    self.send_bytes(target.read_bytes(),
                                    types.get(target.suffix, 'application/octet-stream'))
                else:
                    self.send_text('not found', 404)
            elif self.path == '/lang':
                self.send_text(lang)
            elif self.path == '/ping':
                last_ping = time.time()
                self.send_text('ok')
            else:
                self.send_text('not found', 404)

        def do_POST(self):
            nonlocal saved
            if self.headers.get('X-Webmerge-Token') != token:
                self.send_text('forbidden', 403)
                return
            if self.path == '/save':
                try:
                    length = int(self.headers['Content-Length'])
                    if length < 0:
                        raise ValueError
                except (KeyError, TypeError, ValueError):
                    self.send_text('bad request', 400)
                    return
                body = self.rfile.read(length)
                if len(body) != length:
                    self.send_text('bad request', 400)
                    return
                if mode == 'merge' and has_markers(body.decode('utf-8', errors='replace')):
                    self.send_text('conflict markers remain', 409)  # keep server up for a fix
                    return
                target = paths.get('merged') or paths['right']
                tmp = None
                try:  # atomic: never leave a half-written merged file
                    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + '.',
                                               suffix='.tmp')
                    with os.fdopen(fd, 'wb') as fh:
                        fh.write(body)
                    os.replace(tmp, target)
                    tmp = None
                except OSError:
                    if tmp:
                        os.unlink(tmp)
                    self.send_text('save failed', 500)
                    return
                saved = True
                self.send_text('ok')
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            elif self.path == '/exit':
                self.send_text('ok')
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self.send_text('not found', 404)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    url = f'http://127.0.0.1:{server.server_address[1]}/'
    print(f'webmerge: {anchor} — {mode} at {url}', flush=True)
    if not os.environ.get('WEBMERGE_NO_BROWSER'):
        if opener := next((w for n in ('termux-open', 'xdg-open', 'open')
                           if (w := shutil.which(n))), None):
            subprocess.Popen([opener, url], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)  # nosec B603

    def idle_watch():
        started = time.time()
        while True:
            if last_ping is None and time.time() - started > 10:
                break  # page never loaded (browser fail/CDN offline?)
            if last_ping is not None and time.time() - last_ping >= 6:
                break  # tab closed
            time.sleep(1)
        server.shutdown()

    threading.Thread(target=idle_watch, daemon=True).start()
    server.serve_forever()
    return 0 if saved else 1


if __name__ == '__main__':
    sys.exit(main())
