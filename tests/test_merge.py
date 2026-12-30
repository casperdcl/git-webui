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
    assert subprocess.run([sys.executable, '-m', 'gitwebui.merge', 'a', 'b'],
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
        ('a\nb\nc\n', 'a\nB\nc\n', 'a\nb\nC\n', 'a\nB\nC\n'),  # adjacent disjoint changes
        ('a\nb\nc\nd\n', 'a\nB\nc\nd\n', 'a\nb\nc\nD\n',
         'a\nB\nc\nD\n'),  # no both-unchanged line between edits
        ('a\nb\n', 'a\nX\nb\n', 'a\nY\nb\n', 'a\nb\n'),  # both insert differently at same point
        ('a\nb\nc\n', 'a\nX\nb\nc\n', 'a\nB\nc\n', 'a\nX\nB\nc\n'),  # insert next to other's edit
        ('a\nb\nc\n', 'a\nB\nc\n', 'a\nX\nb\nc\n', 'a\nX\nB\nc\n'),  # same, reversed sides
        ('', '', '', ''),])
def test_auto_merge(base, local, remote, expected):
    assert wm.auto_merge(base, local, remote) == expected


@pytest.mark.parametrize('text,expected', [
    ('<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> side\n', True),
    ('<<<<<<< HEAD\n||||||| base\nx\n=======\ny\n>>>>>>> side\n', True), ('||||||| base\n', False),
    ('=======\n', False), ('a ======= b\n', False), ('========\n', False), ('x\n', False),
    ('>>>>>>> stray\n<<<<<<< a\nx\n=======\ny\n>>>>>>> b\n', True),
    ('<<<<<<< a\nx\n>>>>>>> b\n=======\ny\n>>>>>>> c\n', False)])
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
            post(url, '/save', b'<<<<<<< HEAD\nlocal\n=======\nremote\n>>>>>>> side\n',
                 token='auto')
        assert excinfo.value.code == 409
        excinfo.value.close()
        assert paths['merged'].read_text() == ''  # not written, server still up
        assert post(url, '/save', b'resolved\n', token='auto') == 'ok'
    assert proc.wait(timeout=10) == 0
    assert paths['merged'].read_text() == 'resolved\n'


def test_monaco_served_from_cache(tmp_path):
    paths = make_files(tmp_path, local='old\n', base='old\n', remote='new\n', merged='')
    with serve(paths['local'], paths['base'], paths['remote'], paths['merged']) as (proc, url):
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
    paths = make_files(tmp_path, local='old\n', base='old\n', remote='new\n', merged='')
    with serve(paths['local'], paths['base'], paths['remote'], paths['merged']) as (proc, url):
        html = get(url, '/')
        script = re.findall(r'<script>(.*?)</script>', html, re.S)[-1]
        js = tmp_path / 'page.js'
        js.write_text(script, newline='')
        assert subprocess.run(['node', '--check', str(js)], capture_output=True).returncode == 0
        assert ('createDiffEditor' in html
                and 'worktreeModel' in html)  # two DiffEditors sharing one worktree model
        assert post(url, '/exit', token='auto') == 'ok'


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
