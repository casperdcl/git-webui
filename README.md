# git-webui

[![Py-Versions](https://img.shields.io/pypi/pyversions/git-webui.svg?logo=python&logoColor=white)](https://pypi.org/project/git-webui)
[![PyPI](https://img.shields.io/pypi/v/git-webui.svg?logo=PyPI&logoColor=white)](https://pypi.org/project/git-webui)
[![CI](https://github.com/casperdcl/git-webui/actions/workflows/test.yml/badge.svg)](https://github.com/casperdcl/git-webui/actions/workflows/test.yml)
[![lint](https://results.pre-commit.ci/badge/github/casperdcl/git-webui/main.svg)](https://results.pre-commit.ci/latest/github/casperdcl/git-webui/main)
[![licence](https://img.shields.io/pypi/l/git-webui.svg?color=purple&logo=SPDX)](https://raw.githubusercontent.com/casperdcl/git-webui/main/LICENCE)
[![sponsor](https://img.shields.io/badge/sponsor-FOSS-dc10ff.svg?logo=Contactless%20Payment)](https://cdcl.ml/sponsor)

Browser-based tools.

- runs on <http://127.0.0.1:44884> (no server, no build step)
  + works with [SSH port forwarding](https://man.openbsd.org/ssh#L)
  + works on [Termux](https://termux.dev)
- editor: [Monaco](https://microsoft.github.io/monaco-editor/) is cached [from `npm`](https://www.npmjs.com/package/monaco-editor) at runtime

## k

Web UI port of [`gitk`](https://git-scm.com/docs/gitk).

```sh
git k [<repo>] [<rev1>..<rev2>] [--select-commit <rev>] [-- <path>...]
```

- repo: default `.`

Has some extra features:

- per-file enhanced diff (e.g. syntax highlighting)
- editable unstaged changes
- image diff

## merge

```sh
git mergetool
```

- diff highlighting
- scroll sync
- hide unchanged lines
- wrap lines
- minimap
- sticky headers
- code folding
- bracket matching
- line numbers
- syntax highlighting

## diff

```sh
git difftool
git difftool --dir-diff
# standalone (no git required):
git-webui-diff <file1> <file2>
git-webui-diff <dir1> <dir2>
```

Similar purpose as [webdiff](https://pypi.org/project/webdiff/).

## Install

```sh
pip install git-webui

git config --global merge.tool git-webui
git config --global mergetool.git-webui.cmd 'git-webui-merge "$LOCAL" "$BASE" "$REMOTE" "$MERGED"'
git config --global mergetool.git-webui.trustExitCode true

git config --global diff.tool git-webui
git config --global difftool.git-webui.cmd 'git-webui-diff "$LOCAL" "$REMOTE"'

git config --global alias.k webui-k
```

## Development

```sh
pre-commit install
pip install -e .
pre-commit run --all-files
```

[![hits](https://cgi.cdcl.ml/hits?q=git-webui&a=hidden)](https://cgi.cdcl.ml/hits?q=git-webui&a=plot&r=https://github.com/casperdcl/git-webui&style=social)
