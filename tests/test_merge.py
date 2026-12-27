import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager

import pytest

from gitwebui import merge as wm


@contextmanager
def serve(*args):
    proc = subprocess.Popen(
        [sys.executable, '-m', 'gitwebui.merge', *map(str, args)],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, 'GITWEBUI_NO_BROWSER': '1'},
    )
    lines = queue.Queue()
    threading.Thread(target=lambda: [lines.put(line) for line in proc.stdout], daemon=True).start()
    url = lines.get(timeout=60).split()[-1]
    assert url.startswith('http://127.0.0.1:'), url
    try:
        yield proc, url
    finally:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        proc.stdout.close()


def get(url, path):
    return urllib.request.urlopen(url + path, timeout=5).read().decode()


def post(url, path, data=b'', token='bad'):
    if token == 'auto':
        token = re.search(r"const TOKEN = '([^']+)'", get(url, '/')).group(1)
    req = urllib.request.Request(url + path, data=data, method='POST',
                                 headers={'X-Gitwebui-Token': token})
    return urllib.request.urlopen(req, timeout=5).read().decode()


def raw_post(url, request_bytes):
    from urllib.parse import urlparse
    u = urlparse(url)
    with socket.create_connection((u.hostname, u.port), timeout=5) as sock:
        sock.sendall(request_bytes)
        return sock.recv(4096).decode(errors='replace')


def make_files(tmp_path, **texts):
    paths = {}
    for name, text in texts.items():
        paths[name] = tmp_path / f'{name}.txt'
        paths[name].write_text(text, newline='')
    return paths


@pytest.mark.parametrize('path,text,expected', [
    ('x', '#!/usr/bin/env python3\n', 'python'),
    ('x', '#!/usr/bin/env -S python3 -u\n', 'python'),
    ('x', '#!/bin/bash\n', 'shell'),
    ('a.rs', '', 'rust'),
    ('a.toml', '', 'toml'),
    ('.gitconfig', '[user]\n', 'ini'),
    ('a.ini', '[x]\n', 'ini'),
    ('a.foo', '{"a": 1}', 'json'),
    ('a.foo', '<xml/>', 'xml'),
    ('a.foo', 'hello', 'plaintext'),])
def test_guess_lang(path, text, expected):
    assert wm.guess_lang(path, text) == expected


def test_read_missing_and_binary(tmp_path):
    assert wm.read(tmp_path / 'nope') == ''
    for data in (b'\x00\x01', b'a'*8193 + b'\x00', b'caf\xe9\n'):
        p = tmp_path / 'bin'
        p.write_bytes(data)
        with pytest.raises(ValueError):
            wm.read(p)


def test_usage():
    assert subprocess.run([sys.executable, '-m', 'gitwebui.merge'],
                          capture_output=True).returncode == 2


@pytest.mark.parametrize(
    'base,local,remote,expected',
    [
        ('1\n2\n3\n', 'L\n2\n3\n', '1\n2\nR\n', 'L\n2\nR\n'),  # disjoint changes
        ('1\n2\n', 'X\n2\n', 'X\n2\n', 'X\n2\n'),  # same change
        ('1\n2\n', 'L\n2\n', 'R\n2\n', '1\n2\n'),  # conflicting: keep base
        ('1\n', '1\nL\n', '1\n', '1\nL\n'),  # trailing insert
        ('1\n2\n3\n', '1\nX\n2\n3\n', '1\n2\n3\n', '1\nX\n2\n3\n'),  # middle insert
        ('1\n2\n3\n', '1\n2\n3\n', '1\nX\n2\n3\n', '1\nX\n2\n3\n'),  # remote insert
        ('1\n2\n3\n', '2\n3\n', '1\n2\n3\n', '2\n3\n'),  # local delete
        ('1\n2\n3\n', '1\n2\n3\n', '2\n3\n', '2\n3\n'),  # remote delete
        ('1\n2\n3\n', '1\nL\n2\n3\n', '1\nR\n2\n3\n', '1\n2\n3\n'),  # both insert differently
        ('', '', '', ''),])
def test_auto_merge(base, local, remote, expected):
    assert wm.auto_merge(base, local, remote) == expected


@pytest.mark.parametrize('text,expected', [('<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> side\n', True),
                                           ('||||||| base\n', True), ('a ======= b\n', False),
                                           ('========\n', False), ('x\n', False)])
def test_has_markers(text, expected):
    assert wm.has_markers(text) is expected


def test_merge_prefill(tmp_path):
    paths = make_files(tmp_path, local='L\n2\n3\n', base='1\n2\n3\n', remote='1\n2\nR\n',
                       merged='<<<<<<< HEAD\n1\n=======\n3\n>>>>>>> side\n')
    with serve(paths['local'], paths['base'], paths['remote'], paths['merged']) as (proc, url):
        assert get(url, '/file/merged') == 'L\n2\nR\n'  # pre-filled, no markers
        assert post(url, '/exit', token='auto') == 'ok'


def test_merge_save_with_markers_409(tmp_path):
    paths = make_files(tmp_path, local='local\n', base='base\n', remote='remote\n', merged='')
    with serve(paths['local'], paths['base'], paths['remote'], paths['merged']) as (proc, url):
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            post(url, '/save', b'<<<<<<< HEAD\nlocal\n', token='auto')
        assert excinfo.value.code == 409
        excinfo.value.close()
        assert paths['merged'].read_text() == ''  # not written, server still up
        assert post(url, '/save', b'resolved\n', token='auto') == 'ok'
    assert proc.wait(timeout=10) == 0
    assert paths['merged'].read_text() == 'resolved\n'


def test_multi_dir(tmp_path):
    left, right = tmp_path / 'left', tmp_path / 'right'
    (left / 'sub').mkdir(parents=True)
    (right / 'sub').mkdir(parents=True)
    (left / 'changed.txt').write_text('old\n', newline='')
    (right / 'changed.txt').write_text('new\n', newline='')
    (left / 'same.txt').write_text('same\n', newline='')
    (right / 'same.txt').write_text('same\n', newline='')
    (right / 'added.txt').write_text('added\n', newline='')
    (left / 'sub' / 'gone.txt').write_text('gone\n', newline='')
    with serve(left, right) as (proc, url):
        assert json.loads(get(url, '/files')) == [{'name': 'added.txt', 'status': 'added'},
                                                  {'name': 'changed.txt', 'status': 'modified'},
                                                  {'name': 'sub/gone.txt', 'status': 'deleted'}]
        assert get(url, '/file/left/changed.txt') == 'old\n'
        assert get(url, '/file/right/changed.txt') == 'new\n'
        assert get(url, '/file/right/added.txt') == 'added\n'
        assert post(url, '/exit', token='auto') == 'ok'


@pytest.mark.skipif(wm.ensure_monaco() is None,
                    reason='Monaco download unavailable (CDN fallback)')
def test_monaco_served_from_cache(tmp_path):
    paths = make_files(tmp_path, old='old\n', new='new\n')
    with serve(paths['old'], paths['new']) as (proc, url):
        assert 'src="/vs/loader.js"' in get(url, '/')
        loader = get(url, '/vs/loader.js')
        assert len(loader) > 1000 and 'AMDLoader' in loader
        with pytest.raises(urllib.error.HTTPError) as excinfo:  # path traversal blocked
            get(url, '/vs/../../merge.py')
        assert excinfo.value.code == 404
        excinfo.value.close()
        assert post(url, '/exit', token='auto') == 'ok'


@pytest.mark.skipif(not shutil.which('node'), reason='node not available')
def test_inline_js_parses(tmp_path):
    # regression: a literal newline inside a JS string once broke the whole script
    paths = make_files(tmp_path, old='old\n', new='new\n')
    with serve(paths['old'], paths['new']) as (proc, url):
        html = get(url, '/')
        script = re.findall(r'<script>(.*?)</script>', html, re.S)[-1]
        js = tmp_path / 'page.js'
        js.write_text(script, newline='')
        assert subprocess.run(['node', '--check', str(js)], capture_output=True).returncode == 0
        assert 'syncSubEditors' in html  # minimap/folding must reach sub-editors
        assert post(url, '/exit', token='auto') == 'ok'


def test_diff_mode(tmp_path):
    paths = make_files(tmp_path, old='old\n', new='new\n')
    with serve(paths['old'], paths['new']) as (proc, url):
        assert get(url, '/file/left') == 'old\n'
        assert get(url, '/file/right') == 'new\n'
        assert 'Save &amp; Exit' in get(url, '/')
        assert post(url, '/exit', token='auto') == 'ok'
    assert proc.wait(timeout=10) == 1  # exit without saving is not a resolution
    assert paths['old'].read_text() == 'old\n'


def test_diff_save(tmp_path):
    paths = make_files(tmp_path, old='old\n', new='new\n')
    with serve(paths['old'], paths['new']) as (proc, url):
        assert post(url, '/save', b'edited\n', token='auto') == 'ok'
    assert proc.wait(timeout=10) == 0
    assert paths['new'].read_text() == 'edited\n'
    assert paths['old'].read_text() == 'old\n'


def test_merge_save(tmp_path):
    paths = make_files(tmp_path, local='local\n', base='base\n', remote='remote\n',
                       merged='<<<<<<< HEAD\nlocal\n=======\nremote\n>>>>>>> side\n')
    with serve(paths['local'], paths['base'], paths['remote'], paths['merged']) as (proc, url):
        assert get(url, '/file/base') == 'base\n'
        assert post(url, '/save', b'resolved\n', token='auto') == 'ok'
    assert proc.wait(timeout=10) == 0
    assert paths['merged'].read_text() == 'resolved\n'


def test_merge_exit_without_saving(tmp_path):
    paths = make_files(tmp_path, local='conflict\n', base='conflict\n', remote='conflict\n',
                       merged='conflict\n')
    with serve(paths['local'], paths['base'], paths['remote'], paths['merged']) as (proc, url):
        assert post(url, '/exit', token='auto') == 'ok'
    assert proc.wait(timeout=10) == 1
    assert paths['merged'].read_text() == 'conflict\n'


def test_save_bad_requests(tmp_path):
    paths = make_files(tmp_path, old='old\n', new='new\n')
    with serve(paths['old'], paths['new']) as (proc, url):
        token = re.search(r"const TOKEN = '([^']+)'", get(url, '/')).group(1)
        auth = f'X-Gitwebui-Token: {token}\r\n'.encode()

        def req(extra, auth=auth):
            return b'POST /save HTTP/1.1\r\nHost: x\r\n' + auth + extra

        assert '400' in raw_post(url, req(b'Connection: close\r\n\r\nhi'))
        assert '400' in raw_post(url, req(b'Content-Length: abc\r\nConnection: close\r\n\r\n'))
        bad = b'X-Gitwebui-Token: bad\r\n'
        assert '403' in raw_post(url, req(b'Content-Length: 2\r\nConnection: close\r\n\r\nhi',
                                          bad))
        assert paths['new'].read_text() == 'new\n'  # server still up, file untouched
        assert post(url, '/exit', token='auto') == 'ok'


def test_no_ping_times_out(tmp_path):
    paths = make_files(tmp_path, old='old\n', new='new\n')
    with serve(paths['old'], paths['new']) as (proc, url):
        assert proc.wait(timeout=20) == 1  # no page ever pinged
