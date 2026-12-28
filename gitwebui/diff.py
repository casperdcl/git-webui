"""git difftool: diff LOCAL against REMOTE.

Usage:
  git-webui-diff LOCAL REMOTE   # $LOCAL/$REMOTE from difftool.<tool>.cmd
  git-webui-diff DIR1 DIR2      # differing files, browsed via a selector
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import unquote

from .util import (MONACO_VERSION, bind_server, ensure_monaco, guess_lang, load_settings, read,
                   save_settings)

HTML = '''<!doctype html><title>git-webui-diff</title><!-- # noqa: E501 -->
<meta charset=utf-8>
<style>[hidden]{display:none!important}:root{color-scheme:light dark}body{margin:0;font:14px system-ui;background:var(--bg,#fff);color:var(--fg,#111)}@media(prefers-color-scheme:dark){:root{--bg:#1e1e1e;--fg:#d4d4d4}}header{display:flex;gap:8px;padding:8px;align-items:center;flex-wrap:wrap}
main{display:flex;flex-direction:column;height:calc(100vh - 52px)}#diff{flex:1;min-height:0}#multi-bar{display:flex;gap:8px;padding:4px 8px;align-items:center}</style>
<header><b>git-webui-diff</b><span id=status></span>
<button id=save-keep hidden>Save</button><button id=save>Save &amp; Exit</button><button id=exit>Exit without Saving</button>
<label>View <select id=opt-view><option value=side>Side by side</option><option value=inline>Inline</option></select></label>
<label><input type=checkbox id=opt-hide> Hide unchanged</label><label>Context <input type=number id=opt-context min=0 max=50 value=3></label>
<label><input type=checkbox id=opt-wrap> Wrap</label><label><input type=checkbox id=opt-minimap> Minimap</label>
<label><input type=checkbox id=opt-sticky> Sticky headers</label><label><input type=checkbox id=opt-fold checked> Folding</label>
<label><input type=checkbox id=opt-brackets checked> Brackets</label>
<label><input type=checkbox id=opt-lines checked> Linenums</label>
<label><input type=checkbox id=opt-resize checked> Resize panes</label><button id=save-settings>Save settings</button>
</header>
<main><div id=multi-bar hidden><select id=files></select><span id=file-status></span></div><div id=diff></div></main>
<script src="__MONACO_SRC__"></script>
<script>require.config({paths:{vs:'__MONACO_PATH__'}});
const TOKEN = '__TOKEN__';
require(['vs/editor/editor.main'], async () => {
  const scheme = window.matchMedia('(prefers-color-scheme: dark)');
  const applyTheme = () => monaco.editor.setTheme(scheme.matches ? 'vs-dark' : 'vs');
  applyTheme(); scheme.addEventListener('change', applyTheme);
  const lang = await (await fetch('/lang')).text();
  const get = async p => await (await fetch(p)).text();
const opts = {view: 'side', hide: false, context: 3, wrap: false, minimap: false,
    sticky: false, fold: true, brackets: true, lines: true, resize: true};
  const editorOpts = () => ({automaticLayout: true, wordWrap: opts.wrap ? 'on' : 'off',
    diffWordWrap: opts.wrap ? 'on' : 'inherit', minimap: {enabled: opts.minimap}, scrollbar: {vertical: opts.minimap ? 'hidden' : 'auto'},
    stickyScroll: {enabled: opts.sticky}, folding: opts.fold,
    bracketPairColorization: {enabled: opts.brackets}, lineNumbers: opts.lines ? 'on' : 'off',
    enableSplitViewResizing: opts.resize, quickSuggestions: {other: false, comments: false, strings: false},
    suggestions: {showStatusBar: false}});
  let diff, fileSel, show;
  if ('__MODE__' === 'dir') {
    document.getElementById('multi-bar').hidden = false;
    document.getElementById('save-keep').hidden = false;
    fileSel = document.getElementById('files');
    for (const f of JSON.parse(await (await fetch('/files')).text())) {
      const o = document.createElement('option'); o.value = f.name;
      o.textContent = f.name + ' (' + f.status + ')'; fileSel.appendChild(o); }
    show = async () => {  // per-file language; missing side serves ''
      const name = encodeURIComponent(fileSel.value);
      const lang = await (await fetch('/lang/' + name)).text();
      diff.setModel({original: monaco.editor.createModel(await get('/file/local/' + name), lang),
                     modified: monaco.editor.createModel(await get('/file/remote/' + name), lang)});
      document.getElementById('file-status').textContent = fileSel.value; };
    fileSel.onchange = show;
  }
  diff = monaco.editor.createDiffEditor(document.getElementById('diff'),
    {originalEditable: true, modifiedEditable: true, ...editorOpts(),
     renderSideBySide: opts.view === 'side', useInlineViewWhenSpaceIsLimited: opts.view === 'inline',
     hideUnchangedRegions: {enabled: opts.hide, contextLineCount: opts.context,
       minimumLineCount: 10, revealLineCount: 10}});
  if ('__MODE__' === 'dir') await show();
  else await diff.setModel({original: monaco.editor.createModel(await get('/file/local'), lang),
                 modified: monaco.editor.createModel(await get('/file/remote'), lang)});
  const syncSubEditors = () => {  // DiffEditor forces folding off (sticky too with hideUnchanged)
    for (const sub of [diff.getOriginalEditor(), diff.getModifiedEditor()])
      sub.updateOptions({minimap: {enabled: opts.minimap}, scrollbar: {vertical: opts.minimap ? 'hidden' : 'auto'}, folding: opts.fold,
        bracketPairColorization: {enabled: opts.brackets},
        stickyScroll: {enabled: opts.sticky && !opts.hide}}); };
  syncSubEditors();
  const applyOptions = () => { diff.updateOptions({...editorOpts(),
    renderSideBySide: opts.view === 'side', useInlineViewWhenSpaceIsLimited: opts.view === 'inline',
    hideUnchangedRegions: {enabled: opts.hide, contextLineCount: opts.context,
      minimumLineCount: 10, revealLineCount: 10}}); syncSubEditors(); };
  const saveSettings = async () => { await fetch('/settings', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN,
    'Content-Type': 'application/json'}, body: JSON.stringify(opts)}); };
  const BINDINGS = [];
  const bind = (id, key, parse = v => v) => { const el = document.getElementById(id); BINDINGS.push([el, key]);
    el.value = opts[key]; if (el.type === 'checkbox') el.checked = !!opts[key];
    el.onchange = () => { opts[key] = parse(el.type === 'checkbox' ? el.checked : el.value);
      applyOptions(); }; };
  const syncControls = () => { for (const [el, key] of BINDINGS) {
      el.value = opts[key]; if (el.type === 'checkbox') el.checked = !!opts[key]; }
    applyOptions(); };
  fetch('/settings').then(r => r.json()).then(s => { Object.assign(opts, s); syncControls(); }).catch(() => {});
  bind('opt-view', 'view'); bind('opt-hide', 'hide'); bind('opt-context', 'context', Number);
  bind('opt-wrap', 'wrap'); bind('opt-minimap', 'minimap'); bind('opt-sticky', 'sticky');
  bind('opt-fold', 'fold'); bind('opt-brackets', 'brackets'); bind('opt-lines', 'lines');
  bind('opt-resize', 'resize');
    document.getElementById('save-settings').onclick = saveSettings;
  const doSave = async (exit) => {  // write both shown sides back; Save keeps the server up for more files
    const res = await fetch(exit ? '/save' : '/save-keep', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN,
      'Content-Type': 'application/json'},
      body: JSON.stringify({local: diff.getOriginalEditor().getValue(),
                            remote: diff.getModifiedEditor().getValue(),
                            ...('__MODE__' === 'dir' ? {file: fileSel.value} : {})})});
    document.getElementById('status').textContent = res.ok ? (exit ? 'Saved — closing…' : 'Saved') : 'Save failed';
    if (exit && res.ok) setTimeout(() => window.close(), 300);
  };
  document.getElementById('save-keep').onclick = () => doSave(false);
  document.getElementById('save').onclick = () => doSave(true);
  document.getElementById('exit').onclick = async () => {
    await fetch('/exit', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN}}); window.close(); };
  setInterval(() => fetch('/ping'), 2000); // server exits once the tab closes
});</script>'''


def main():
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    args = list(map(Path, sys.argv[1:]))
    if any(p.is_dir() for p in args):
        if not all(p.is_dir() for p in args):
            print(__doc__, file=sys.stderr)
            return 2
        mode, roots, paths, texts = 'dir', dict(zip(('local', 'remote'), args)), {}, {}
        files = {}
        for side, root in roots.items():
            for p in root.rglob('*'):
                if p.is_file():
                    files.setdefault(p.relative_to(root).as_posix(), {})[side] = p
        for rel in sorted(files):
            try:
                sides = {side: read(p) for side, p in files[rel].items()}
            except ValueError:
                del files[rel]  # binary / non-UTF-8
                continue
            if len(sides) == 1 or sides.get('local') != sides.get('remote'):
                files[rel] = sides
            else:
                del files[rel]
        if not files:
            print('git-webui-diff: no differing files', file=sys.stderr)
            return 2
        anchor = roots[
            'remote']  # /lang/<rel> gives per-file language; /lang falls back to first file
        rel0 = next(iter(files))
        lang = guess_lang(rel0, next(iter(files[rel0].values())))
    else:
        mode, files = 'single', None
        names = ('local', 'remote')
        paths = dict(zip(names, args))
        try:
            texts = {name: read(p) for name, p in paths.items()}
        except ValueError as e:
            print(f'git-webui-diff: {e}', file=sys.stderr)
            return 2
        anchor, lang = paths['remote'], guess_lang(paths['remote'], texts['remote'])
    last_ping = None  # idle-exit only after the page has pinged once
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
            if self.path == '/settings':
                self.send_text(json.dumps(load_settings('gitwebui-diff')))
            elif self.path == '/':
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(
                    HTML.replace('__MODE__', mode).replace('__TOKEN__', token).replace(
                        '__MONACO_SRC__', monaco_src).replace('__MONACO_PATH__',
                                                              monaco_path).encode())
            elif mode == 'dir' and self.path == '/files':
                self.send_text(
                    json.dumps([{
                        'name': rel, 'status': ('modified' if len(sides) == 2 else
                                                'added' if 'remote' in sides else 'deleted')}
                                for rel, sides in sorted(files.items())]))
            elif mode == 'dir' and self.path.startswith('/file/'):
                parts = self.path.split('/', 3)
                if len(parts) == 4 and parts[2] in roots and (rel := unquote(parts[3])) in files:
                    self.send_text(files[rel].get(parts[2], ''))
                else:
                    self.send_text('not found', 404)
            elif self.path.startswith('/file/') and self.path[6:] in texts:
                self.send_text(texts[self.path[6:]])
            elif vs_dir and self.path.startswith('/vs/'):
                target = (vs_dir / unquote(self.path[4:])).resolve()
                if target.is_relative_to(vs_dir) and target.is_file():
                    types = {
                        '.js': 'text/javascript', '.css': 'text/css', '.ttf': 'font/ttf',
                        '.wasm': 'application/wasm'}
                    self.send_bytes(target.read_bytes(),
                                    types.get(target.suffix, 'application/octet-stream'))
                else:
                    self.send_text('not found', 404)
            elif self.path == '/lang':
                self.send_text(lang)
            elif mode == 'dir' and self.path.startswith('/lang/'):
                rel = unquote(self.path[6:])
                if rel in files:
                    self.send_text(guess_lang(rel, next(iter(files[rel].values()))))
                else:
                    self.send_text('not found', 404)
            elif self.path == '/ping':
                last_ping = time.time()
                self.send_text('ok')
            else:
                self.send_text('not found', 404)

        def do_POST(self):
            if self.headers.get('X-Gitwebui-Token') != token:
                self.send_text('forbidden', 403)
                return
            if self.path == '/settings':
                try:
                    save_settings('gitwebui-diff',
                                  json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                except (KeyError, ValueError, TypeError):
                    self.send_text('bad request', 400)
                    return
                self.send_text('ok')
                return
            if self.path in ('/save', '/save-keep'):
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
                try:
                    payload = json.loads(body)
                    if mode == 'dir':
                        if (not isinstance(payload, dict) or payload.get('file') not in files
                                or set(payload) - {'file', 'local', 'remote'} or not all(
                                    isinstance(v, str)
                                    for k, v in payload.items() if k != 'file')):
                            raise ValueError
                        targets = {
                            name: roots['remote' if name == 'remote' else 'local'] /
                            payload['file']
                            for name in ('local', 'remote')}
                    else:
                        if (not isinstance(payload, dict) or not payload
                                or set(payload) - set(paths)
                                or not all(isinstance(v, str) for v in payload.values())):
                            raise ValueError
                        targets = paths
                    values = {name: v.encode() for name, v in payload.items() if name != 'file'}
                except (ValueError, TypeError):
                    self.send_text('bad request', 400)
                    return
                tmps = {}
                try:  # stage all temp files first, then replace them one by one
                    for name, target in targets.items():
                        if name not in values:
                            continue
                        target.parent.mkdir(parents=True, exist_ok=True)
                        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + '.',
                                                   suffix='.tmp')
                        with os.fdopen(fd, 'wb') as fh:
                            fh.write(values[name])
                        tmps[name] = tmp
                    for name, tmp in list(tmps.items()):
                        os.replace(tmp, targets[name])
                        del tmps[name]
                except OSError:
                    for tmp in tmps.values():
                        os.unlink(tmp)
                    self.send_text('save failed', 500)
                    return
                if mode == 'dir':  # re-visiting a saved file must show the saved text
                    for name in values:
                        files[payload['file']][name] = payload[name]
                self.send_text('ok')
                if self.path == '/save':  # /save-keep stays up for further files
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
            elif self.path == '/exit':
                self.send_text('ok')
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self.send_text('not found', 404)

    server = bind_server(Handler)
    url = f'http://127.0.0.1:{server.server_address[1]}/'
    print(f'git-webui-diff: {anchor} — diff at {url}', flush=True)
    opener = next((w for n in ('termux-open', 'xdg-open', 'open') if (w := shutil.which(n))), None)
    if opener and not os.environ.get('GITWEBUI_NO_BROWSER'):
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
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Ctrl+C")
    return 0  # difftool: exiting without saving is not a failure


if __name__ == '__main__':
    sys.exit(main())
