# pkginfo

A small HTTP/JSON service that serves Arch Linux package metadata, file lists
and file contents from a local Arch mirror.

- Python 3.14+ standard library only: no dependencies. One script, plus an
  optional `index.html` web client served from the same directory.
- Indexes each repo's `<repo>.files` database into SQLite and re-indexes a repo
  when its database changes (checked every 60 s), so it follows mirror syncs.
- File contents are read straight out of the `.pkg.tar.zst` packages on the
  mirror. Decompression stops as soon as the requested files have been found.

## Web client

`index.html` is a small single-page client (plain HTML/JS, no dependencies or
CDNs), served by pkginfo at `/`. It covers search, package details with
clickable dependencies, a filterable file list, viewing text files in the
browser, and downloading selected files and directories as tar/tar.gz. Every
view has its own URL (`#/pkg/core/pacman/etc/pacman.conf`), so links can be
shared. It follows the system light/dark theme.

The page itself needs no token, but its API calls do. If you turn on
authentication, the web client won't work unless a proxy in front adds the
header.

## API

All endpoints are `GET` (and `HEAD`). Add `?repo=R` to pick a repo; without it,
stable repos (core, extra, multilib) win over testing/staging/unstable ones.

| Endpoint | Returns |
|---|---|
| `/` | the web client (`index.html`) |
| `/healthz` | `{"ok": true}` |
| `/repos` | indexed repos, package counts, db mtime, last index time |
| `/search?q=TEXT[&limit=N]` | packages whose name or description contains TEXT (exact name first) |
| `/packages/NAME` | metadata: version, desc, sizes, dates, packager, licenses, depends, optdepends, provides, conflicts, sha256sum, …; `found_in` lists all repos carrying it |
| `/packages/NAME/files` | the package's file list |
| `/packages/NAME/files/PATH` | raw contents of one file; a symlink answers `302` to its target (use `curl -L`), a directory `400` |
| `/packages/NAME/archive?path=P[&path=P…][&format=tar\|tar.gz\|json]` | several files at once; each `P` is a file, a directory (whole subtree) or a glob. `json` gives base64 contents (64 MiB cap) |

`.PKGINFO`, `.BUILDINFO`, `.MTREE` and `.INSTALL` can be fetched too.

```sh
curl http://host:8301/packages/pacman
curl http://host:8301/packages/pacman/files
curl http://host:8301/packages/bash/files/etc/bash.bashrc
curl -L http://host:8301/packages/bash/files/usr/bin/sh
curl -o docs.tar.gz 'http://host:8301/packages/bash/archive?path=usr/share/doc/bash&format=tar.gz'
curl 'http://host:8301/packages/pacman/archive?path=etc/*.conf&format=json'
```

Paths are matched against the index first, so unknown paths fail fast. Fetching
a file near the end of a multi-GB package means decompressing everything before
it, which can take tens of seconds. At most 4 extractions run at once.

## Running

```
pkginfo.py [--mirror /srv/www/archlinux] [--arch x86_64]
           [--db /var/lib/pkginfo/index.sqlite] [--tokens /etc/pkginfo/tokens]
           [--listen 127.0.0.1:8301] [--interval 60] [--web PATH/index.html]
```

The mirror must use the standard layout `<mirror>/<repo>/os/<arch>/` with the
`<repo>.files` databases and the package files (or symlinks to them).

`pkginfo.service` is a systemd unit (`DynamicUser`, state in
`/var/lib/pkginfo`, read-only access to the mirror):

```sh
sudo install -Dm755 pkginfo.py /opt/pkginfo/pkginfo.py
sudo install -Dm644 index.html /opt/pkginfo/index.html
sudo install -Dm644 pkginfo.service /etc/systemd/system/pkginfo.service
sudo systemctl daemon-reload && sudo systemctl enable --now pkginfo
```

The first index of `extra` takes about 20 s; the API answers in the meantime with
whatever has been indexed so far.

## Authentication (optional)

If the tokens file has entries, every endpoint except `/healthz` requires
`Authorization: Bearer <token>`. One `<client-name> <token>` per line, `#`
comments allowed. The file is re-read when it changes, so no restart is needed.
If the file is missing or empty, the API is open.

## License

MIT
