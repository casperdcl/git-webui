"""git difftool: diff LOCAL against REMOTE.

Usage:
  git-webui-diff LOCAL REMOTE   # $LOCAL/$REMOTE from difftool.<tool>.cmd
  git-webui-diff DIR1 DIR2      # differing files, browsed via a selector
"""
import json
import os
import secrets
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

from .util import (EDITOR_OPTS_JS, EXIT_JS, HIDE_UNCHANGED_JS, MONACO_HEAD_JS, SETTINGS_CORE_JS,
                   THEME_JS, VIEW_CONTROLS_HTML, BaseHandler, ensure_monaco, guess_lang,
                   monaco_urls, read, read_body, run_server, serve_vs, stage_file)

HTML = '''<!doctype html><title>git-webui-diff</title><!-- # noqa: E501 -->
<meta charset=utf-8>
<style>[hidden]{display:none!important}:root{color-scheme:light dark}body{margin:0;font:14px Ubuntu,system-ui;background:var(--bg,#fff);color:var(--fg,#111)}@media(prefers-color-scheme:dark){:root{--bg:#1e1e1e;--fg:#d4d4d4}}header{display:flex;gap:8px;padding:8px;align-items:center;flex-wrap:wrap}
main{display:flex;flex-direction:column;height:calc(100vh - 52px)}#diff{flex:1;min-height:0}#multi-bar{display:flex;gap:8px;padding:4px 8px;align-items:center}</style>
<header><b>git-webui-diff</b><span id=status></span>
<button id=save-keep hidden>Save</button><button id=save>Save &amp; Exit</button><button id=exit>Exit without Saving</button>
__VIEW_CONTROLS_HTML__
</header>
<main><div id=multi-bar hidden><select id=files></select><span id=file-status></span></div><div id=diff></div></main>
<script src="__MONACO_SRC__"></script>
__MONACO_HEAD_JS__
require(['vs/editor/editor.main'], async () => {
__THEME_JS__
const opts = {view: 'side', hide: false, context: 3, wrap: false, minimap: false,
    sticky: false, fold: true, brackets: true, lines: true, resize: true};
__EDITOR_OPTS_JS__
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
     __HIDE_UNCHANGED_JS__});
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
    __HIDE_UNCHANGED_JS__}); syncSubEditors(); };
  const saveSettings = async () => { await fetch('/settings', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN,
    'Content-Type': 'application/json'}, body: JSON.stringify(opts)}); };
__SETTINGS_CORE_JS__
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
__EXIT_JS__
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
    token = secrets.token_urlsafe(16)
    vs_dir = ensure_monaco()
    monaco_src, monaco_path = monaco_urls(vs_dir)

    class Handler(BaseHandler):
        def do_GET(self):
            if self.path == '/settings':
                self.handle_settings_get('gitwebui-diff')
            elif self.path == '/':
                self.send_page(
                    HTML, {
                        '__VIEW_CONTROLS_HTML__': VIEW_CONTROLS_HTML,
                        '__MONACO_HEAD_JS__': MONACO_HEAD_JS, '__THEME_JS__': THEME_JS,
                        '__EDITOR_OPTS_JS__': EDITOR_OPTS_JS,
                        '__SETTINGS_CORE_JS__': SETTINGS_CORE_JS,
                        '__HIDE_UNCHANGED_JS__': HIDE_UNCHANGED_JS, '__EXIT_JS__': EXIT_JS,
                        '__TOKEN__': token, '__MONACO_SRC__': monaco_src,
                        '__MONACO_PATH__': monaco_path, '__MODE__': mode,
                        '__WORD_WRAP__': "opts.wrap ? 'on' : 'off'",
                        '__DIFF_WORD_WRAP__': "opts.wrap ? 'on' : 'inherit'",
                        '__FOLDING__': 'opts.fold', '__BRACKETS__': 'opts.brackets',
                        '__LINE_NUMBERS__': "opts.lines ? 'on' : 'off'",
                        '__HIDE_ENABLED__': 'opts.hide', '__EL__': 'document.getElementById(id)',
                        '__BIND_EXTRA__': '', '__SYNC_EXTRA__': '', '__FETCH_EXTRA__': ''})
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
            elif (vs := serve_vs(vs_dir, urlparse(self.path).path)):
                self.send_bytes(*vs)
            elif self.path == '/lang':
                self.send_text(lang)
            elif mode == 'dir' and self.path.startswith('/lang/'):
                rel = unquote(self.path[6:])
                if rel in files:
                    self.send_text(guess_lang(rel, next(iter(files[rel].values()))))
                else:
                    self.send_text('not found', 404)
            elif self.path == '/ping':
                self.handle_ping()
            else:
                self.send_text('not found', 404)

        def do_POST(self):
            if not self.require_token(token):
                return
            if self.path == '/settings':
                if self.handle_settings_post('gitwebui-diff'):
                    self.send_text('ok')
                return
            if self.path in ('/save', '/save-keep'):
                try:
                    body = read_body(self)
                except (KeyError, TypeError, ValueError):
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
                        if name in values:
                            tmps[name] = stage_file(target, values[name])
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
                    self.shutdown_server()
            elif self.path == '/exit':
                self.handle_exit()
            else:
                self.send_text('not found', 404)

    run_server(Handler, 'git-webui-diff: {anchor} — diff at {url}', anchor=anchor)
    return 0  # difftool: exiting without saving is not a failure


if __name__ == '__main__':
    sys.exit(main())
