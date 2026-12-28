# git-webui

Browser-based tools (intended for termux, but also works on linux/mac/win).

- runs on <http://127.0.0.1:44884> (no server, no build step)
- editor: [Monaco](https://microsoft.github.io/monaco-editor/) is cached [from `npm`](https://www.npmjs.com/package/monaco-editor) at runtime

## k

Web UI port of [`gitk`](https://git-scm.com/docs/gitk).

```sh
git k [<repo>] [--limit <num commits>]
```

- repo: default `.`
- limit: default `200`

Has some extra features:

- per-file enhanced diff (e.g. syntax highlighting)
- editable unstaged changes
- image diff

## merge

```sh
git mergetool
```

- editable result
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
- BASE↔LOCAL & BASE↔REMOTE diff editors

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
