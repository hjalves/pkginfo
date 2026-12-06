#!/usr/bin/env python3
"""pkginfo: small HTTP/JSON service exposing Arch Linux package metadata and
file lists, read from a local mirror's <repo>.files databases.

Stdlib only. The *.files tarballs are indexed into SQLite; a background thread
re-indexes a repo whenever its .files database changes on disk.

Endpoints (all GET, JSON unless noted):
  /                                          web client (index.html, no auth)
  /healthz                                   liveness (no auth)
  /repos                                     indexed repos, package counts
  /search?q=TEXT[&repo=R][&limit=N]          name/description substring search
  /packages/NAME[?repo=R]                    package metadata
  /packages/NAME/files[?repo=R]              file list of the package
  /packages/NAME/files/PATH[?repo=R]         raw contents of one file
                                             (symlinks -> 302 to the target)
  /packages/NAME/archive?path=P[&path=P...][&format=tar|tar.gz|json][&repo=R]
                                             several files; each P is a file,
                                             a directory (whole subtree) or a
                                             glob. json carries base64 contents.
                                             .PKGINFO/.BUILDINFO/.MTREE/.INSTALL
                                             are also retrievable.

Without ?repo, stable repos win over testing/staging/unstable ones.
Auth: if the tokens file lists any tokens, every request except /healthz needs
"Authorization: Bearer <token>".  Tokens file format: "<client-name> <token>"
per line, '#' comments allowed.  It is re-read when it changes.
"""

import argparse
import base64
import fnmatch
import io
import json
import mimetypes
import logging
import os
import posixpath
import re
import sqlite3
import tarfile
import threading
import time
import zlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

log = logging.getLogger("pkginfo")

# Fields of the pacman sync-db "desc" file -> (json key, is_list)
DESC_FIELDS = {
    "FILENAME": ("filename", False), "NAME": ("name", False),
    "BASE": ("base", False), "VERSION": ("version", False),
    "DESC": ("desc", False), "GROUPS": ("groups", True),
    "CSIZE": ("csize", False), "ISIZE": ("isize", False),
    "SHA256SUM": ("sha256sum", False), "URL": ("url", False),
    "LICENSE": ("licenses", True), "ARCH": ("arch", False),
    "BUILDDATE": ("builddate", False), "PACKAGER": ("packager", False),
    "REPLACES": ("replaces", True), "CONFLICTS": ("conflicts", True),
    "PROVIDES": ("provides", True), "DEPENDS": ("depends", True),
    "OPTDEPENDS": ("optdepends", True), "MAKEDEPENDS": ("makedepends", True),
    "CHECKDEPENDS": ("checkdepends", True),
}
INT_FIELDS = {"csize", "isize", "builddate"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
    repo TEXT PRIMARY KEY, path TEXT, mtime REAL, size INTEGER,
    indexed_at REAL, packages INTEGER);
CREATE TABLE IF NOT EXISTS packages (
    repo TEXT NOT NULL, name TEXT NOT NULL, desc TEXT, info TEXT NOT NULL,
    files BLOB, PRIMARY KEY (repo, name));
CREATE INDEX IF NOT EXISTS packages_name ON packages(name);
"""


def repo_rank(repo):
    """Lower is preferred when a package exists in several repos."""
    stable = ["core", "extra", "multilib"]
    if repo in stable:
        return stable.index(repo)
    for i, suffix in enumerate(["-testing", "-unstable", "-staging"]):
        if repo.endswith(suffix):
            return 10 * (i + 1)
    return 100


def parse_desc(text):
    info, key = {}, None
    for line in text.splitlines():
        m = re.fullmatch(r"%([A-Z0-9]+)%", line)
        if m:
            key = DESC_FIELDS.get(m.group(1))
            if key and key[1]:
                info[key[0]] = []
            continue
        if not line or key is None:
            if not line:
                key = None
            continue
        name, is_list = key
        if is_list:
            info[name].append(line)
        else:
            info[name] = int(line) if name in INT_FIELDS and line.isdigit() else line
    return info


def parse_files(text):
    lines = text.splitlines()
    if lines and lines[0] == "%FILES%":
        lines = lines[1:]
    return [l for l in lines if l]


def read_files_db(path):
    """Yield (info dict, [files]) for every package in a <repo>.files tarball."""
    pkgs = {}
    with tarfile.open(path, "r:*") as tar:
        for member in tar:
            if not member.isfile():
                continue
            d, _, kind = member.name.rpartition("/")
            if kind not in ("desc", "files"):
                continue
            data = tar.extractfile(member).read().decode("utf-8", "replace")
            entry = pkgs.setdefault(d, [None, []])
            if kind == "desc":
                entry[0] = parse_desc(data)
            else:
                entry[1] = parse_files(data)
    for info, files in pkgs.values():
        if info and "name" in info:
            yield info, files


def find_repos(mirror, arch):
    """Map repo name -> path of its .files db under <mirror>/<repo>/os/<arch>/."""
    repos = {}
    for repo in sorted(os.listdir(mirror)):
        p = os.path.join(mirror, repo, "os", arch, f"{repo}.files")
        if os.path.isfile(p):
            repos[repo] = p
    return repos


class Index:
    def __init__(self, db_path, mirror, arch):
        self.db_path, self.mirror, self.arch = db_path, mirror, arch
        self._local = threading.local()
        with self.conn() as c:
            c.executescript(SCHEMA)

    def conn(self):
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.db_path, timeout=30)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            self._local.conn = c
        return c

    def refresh(self):
        """Re-index repos whose .files db changed; drop repos that vanished."""
        c = self.conn()
        found = find_repos(self.mirror, self.arch)
        known = {r["repo"]: r for r in c.execute("SELECT * FROM repos")}
        for repo in set(known) - set(found):
            log.info("repo %s disappeared, dropping", repo)
            with c:
                c.execute("DELETE FROM packages WHERE repo=?", (repo,))
                c.execute("DELETE FROM repos WHERE repo=?", (repo,))
        for repo, path in found.items():
            st = os.stat(path)  # follows the symlink to the tarball
            k = known.get(repo)
            if k and k["mtime"] == st.st_mtime and k["size"] == st.st_size:
                continue
            t0 = time.time()
            try:
                rows = [
                    (repo, info["name"], info.get("desc"),
                     json.dumps(info, separators=(",", ":")),
                     zlib.compress("\n".join(files).encode(), 6))
                    for info, files in read_files_db(path)
                ]
            except (OSError, tarfile.TarError, EOFError) as e:
                # Most likely caught mid-sync; retry on the next pass.
                log.warning("cannot read %s: %s", path, e)
                continue
            with c:
                c.execute("DELETE FROM packages WHERE repo=?", (repo,))
                c.executemany("INSERT INTO packages VALUES (?,?,?,?,?)", rows)
                c.execute("INSERT OR REPLACE INTO repos VALUES (?,?,?,?,?,?)",
                          (repo, path, st.st_mtime, st.st_size, time.time(), len(rows)))
            log.info("indexed %s: %d packages in %.1fs", repo, len(rows), time.time() - t0)

    def run_forever(self, interval):
        while True:
            try:
                self.refresh()
            except Exception:
                log.exception("refresh failed")
            time.sleep(interval)

    def package_path(self, repo, filename):
        """Path of a package file on the mirror, or None if missing/invalid."""
        if not filename or "/" in filename or filename.startswith("."):
            return None
        p = os.path.join(self.mirror, repo, "os", self.arch, filename)
        return p if os.path.isfile(p) else None

    # --- queries -----------------------------------------------------------
    def repos(self):
        return [
            {"repo": r["repo"], "packages": r["packages"],
             "db_mtime": int(r["mtime"]), "indexed_at": int(r["indexed_at"])}
            for r in sorted(self.conn().execute("SELECT * FROM repos"),
                            key=lambda r: (repo_rank(r["repo"]), r["repo"]))
        ]

    def lookup(self, name, repo=None):
        q, args = "SELECT * FROM packages WHERE name=?", [name]
        if repo:
            q, args = q + " AND repo=?", args + [repo]
        rows = sorted(self.conn().execute(q, args), key=lambda r: repo_rank(r["repo"]))
        return rows[0] if rows else None, [r["repo"] for r in rows]

    def search(self, text, repo=None, limit=50):
        like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        q = ("SELECT repo, name, desc, info FROM packages "
             "WHERE (name LIKE ? ESCAPE '\\' OR desc LIKE ? ESCAPE '\\')")
        args = [like, like]
        if repo:
            q, args = q + " AND repo=?", args + [repo]
        rows = self.conn().execute(q, args).fetchall()
        lt = text.lower()
        rows.sort(key=lambda r: (r["name"] != text, lt not in r["name"].lower(),
                                 repo_rank(r["repo"]), r["name"]))
        return [
            {"repo": r["repo"], "name": r["name"],
             "version": json.loads(r["info"]).get("version"), "desc": r["desc"]}
            for r in rows[:limit]
        ], len(rows)


# Metadata members present in every package but absent from the files list.
PKG_META = (".PKGINFO", ".BUILDINFO", ".MTREE", ".INSTALL", ".CHANGELOG")
MAX_JSON_BYTES = 64 * 1024 * 1024
# Decompressing big packages is CPU/disk heavy; cap concurrent extractions.
EXTRACT_SLOTS = threading.BoundedSemaphore(4)


class PathError(Exception):
    pass


def select_paths(file_list, requested):
    """Resolve requested paths/dirs/globs against a package's file list.

    Returns the set of tar member names (no trailing '/') to extract.
    Raises PathError naming the first request that matches nothing.
    """
    entries = set(file_list) | set(PKG_META)
    wanted = set()
    for req in requested:
        p = req.strip().lstrip("/")
        if not p:
            raise PathError("empty path")
        if any(c in p for c in "*?["):
            hits = {e for e in entries if fnmatch.fnmatchcase(e.rstrip("/"), p.rstrip("/"))}
            # a matched directory pulls in its subtree
            for h in list(hits):
                if h.endswith("/"):
                    hits |= {e for e in entries if e.startswith(h)}
        elif p.rstrip("/") + "/" in entries:  # directory
            d = p.rstrip("/") + "/"
            hits = {e for e in entries if e.startswith(d)}
        elif p in entries:
            hits = {p}
        else:
            hits = set()
        if not hits:
            raise PathError(req)
        wanted |= hits
    return {w.rstrip("/") for w in wanted}


def iter_members(pkg_path, wanted):
    """Yield (tar, member) for wanted members, stopping once all were seen.

    Only the .PKG_META names may legitimately be missing from a package, so
    they don't hold up the early stop.
    """
    pending = set(wanted)
    must = {w for w in pending if w not in PKG_META}
    with EXTRACT_SLOTS, tarfile.open(pkg_path, "r:*") as tar:
        for m in tar:
            name = m.name.rstrip("/")
            if name in pending:
                pending.discard(name)
                must.discard(name)
                yield tar, m
                if not must and not (pending & set(PKG_META)):
                    return
            if not pending:
                return


def _as_regular(member, size):
    """Copy of a hardlink TarInfo turned into a regular file entry."""
    ti = tarfile.TarInfo(member.name)
    ti.size, ti.mode, ti.mtime = size, member.mode, member.mtime
    ti.uid, ti.gid, ti.uname, ti.gname = member.uid, member.gid, member.uname, member.gname
    return ti


def symlink_target(member):
    """Package-relative path a symlink member points to, or None if it escapes."""
    base = posixpath.dirname(member.name)
    t = member.linkname
    p = posixpath.normpath(t.lstrip("/") if t.startswith("/") else posixpath.join(base, t))
    return None if p.startswith("..") or p == "." else p


class Tokens:
    def __init__(self, path):
        self.path, self._stamp, self._tokens = path, None, {}
        self._lock = threading.Lock()

    def get(self):
        """token -> client name; empty dict means auth disabled."""
        try:
            st = os.stat(self.path)
            stamp = (st.st_mtime, st.st_size)
        except FileNotFoundError:
            stamp = None
        with self._lock:
            if stamp != self._stamp:
                tokens = {}
                if stamp:
                    with open(self.path) as f:
                        for line in f:
                            parts = line.split("#", 1)[0].split()
                            if len(parts) == 2:
                                tokens[parts[1]] = parts[0]
                self._tokens, self._stamp = tokens, stamp
            return self._tokens


class Handler(BaseHTTPRequestHandler):
    server_version = "pkginfo/1.0"
    index: Index
    tokens: Tokens
    page_path: str

    def log_message(self, fmt, *args):
        log.info("%s %s %s", self.address_string(), getattr(self, "client", "-"), fmt % args)

    def send_json(self, status, obj):
        body = json.dumps(obj, indent=None, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def error(self, status, msg, **extra):
        self.send_json(status, {"error": msg, **extra})

    def authorized(self):
        tokens = self.tokens.get()
        if not tokens:
            self.client = "anonymous"
            return True
        auth = self.headers.get("Authorization", "")
        token = auth[7:].strip() if auth[:7].lower() == "bearer " else None
        if token and token in tokens:
            self.client = tokens[token]
            return True
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Bearer realm="pkginfo"')
        body = b'{"error":"missing or invalid bearer token"}'
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def serve_file(self, repo, info, files, pkg_path, path):
        """Raw contents of one file; symlinks redirect, directories are refused."""
        p = path.lstrip("/")
        if not p:
            return self.error(400, "no file path given")
        if p.rstrip("/") + "/" in files:
            return self.error(400, "is a directory; use /archive?path=... to fetch a subtree",
                              path=p)
        if p not in files and p not in PKG_META:
            return self.error(404, "file not in package", path=p)
        found = None
        for tar, m in iter_members(pkg_path, {p}):
            if m.issym():
                target = symlink_target(m)
                if target is None:
                    return self.error(404, "symlink points outside the package",
                                      path=p, target=m.linkname)
                loc = "/packages/%s/files/%s?repo=%s" % (
                    quote(info["name"]), quote(target), quote(repo))
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", loc)
                self.send_header("X-Symlink-Target", m.linkname)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not (m.isfile() or m.islnk()):
                return self.error(400, "not a regular file", path=p)
            f, size = tar.extractfile(m), m.size
            if m.islnk():  # hardlink entries carry size 0; read the target's data
                f = io.BytesIO(f.read())
                size = len(f.getvalue())
            ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition",
                             "inline; filename*=UTF-8''" + quote(posixpath.basename(p)))
            self.send_header("X-Package", "%s/%s %s" % (repo, info["name"], info.get("version")))
            self.send_header("X-File-Mode", "%o" % m.mode)
            self.end_headers()
            if self.command != "HEAD":
                while chunk := f.read(256 * 1024):
                    self.wfile.write(chunk)
            found = m
        if found is None:
            return self.error(404, "file not found in package archive", path=p)

    def serve_archive(self, repo, info, files, pkg_path, paths, fmt):
        """Several files/dirs/globs as tar, tar.gz or JSON (base64 contents)."""
        if fmt not in ("tar", "tar.gz", "json"):
            return self.error(400, "format must be tar, tar.gz or json")
        if not paths:
            return self.error(400, "give one or more ?path= (file, directory or glob)")
        try:
            wanted = select_paths(files, paths)
        except PathError as e:
            return self.error(404, "path matches nothing in package", path=str(e))
        stem = "%s-%s" % (info["name"], info.get("version", ""))

        if fmt == "json":
            out, total = [], 0
            for tar, m in iter_members(pkg_path, wanted):
                item = {"path": m.name.rstrip("/"), "mode": "%o" % m.mode}
                if m.isdir():
                    item["type"] = "dir"
                elif m.issym():
                    item.update(type="symlink", target=m.linkname)
                elif m.isfile() or m.islnk():
                    data = tar.extractfile(m).read()
                    total += len(data)
                    if total > MAX_JSON_BYTES:
                        return self.error(413, "selection too large for json; use format=tar",
                                          limit_bytes=MAX_JSON_BYTES)
                    item.update(type="file", size=len(data),
                                content_base64=base64.b64encode(data).decode())
                else:
                    item["type"] = "other"
                out.append(item)
            return self.send_json(200, {"repo": repo, "name": info["name"],
                                        "version": info.get("version"),
                                        "count": len(out), "files": out})

        # Stream the tar: no Content-Length, the connection close ends the body.
        self.send_response(200)
        self.send_header("Content-Type", "application/gzip" if fmt == "tar.gz" else "application/x-tar")
        self.send_header("Content-Disposition", 'attachment; filename="%s.%s"' % (stem, fmt))
        self.send_header("X-Package", "%s/%s %s" % (repo, info["name"], info.get("version")))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if self.command == "HEAD":
            return
        with tarfile.open(fileobj=self.wfile, mode="w|gz" if fmt == "tar.gz" else "w|") as out:
            for tar, m in iter_members(pkg_path, wanted):
                if m.islnk():  # hardlink: store as a regular file (target may not be selected)
                    data = tar.extractfile(m).read()
                    out.addfile(_as_regular(m, len(data)), io.BytesIO(data))
                elif m.isfile():
                    out.addfile(m, tar.extractfile(m))
                else:
                    out.addfile(m)

    def serve_page(self):
        """The bundled web client (static, no auth: its API calls are checked)."""
        try:
            with open(self.page_path, "rb") as f:
                body = f.read()
        except OSError:
            return self.error(404, "web client not installed")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlsplit(self.path)
        parts = [unquote(p) for p in url.path.split("/") if p]
        qs = {k: v[-1] for k, v in parse_qs(url.query).items()}
        if parts == ["healthz"]:
            return self.send_json(200, {"ok": True})
        if parts in ([], ["index.html"]):
            return self.serve_page()
        if not self.authorized():
            return
        try:
            if parts == ["repos"]:
                return self.send_json(200, {"repos": self.index.repos()})
            if parts == ["search"]:
                text = qs.get("q", "").strip()
                if not text:
                    return self.error(400, "missing ?q=")
                try:
                    limit = max(1, min(int(qs.get("limit", 50)), 500))
                except ValueError:
                    return self.error(400, "bad ?limit=")
                results, total = self.index.search(text, qs.get("repo"), limit)
                return self.send_json(200, {"total": total, "results": results})
            if len(parts) >= 2 and parts[0] == "packages":
                sub = parts[2:]
                if not (sub == [] or sub[0] == "files" or sub == ["archive"]):
                    return self.error(404, "no such endpoint")
                row, repos = self.index.lookup(parts[1], qs.get("repo"))
                if row is None:
                    return self.error(404, "package not found", name=parts[1])
                info = json.loads(row["info"])
                if not sub:
                    return self.send_json(200, {"repo": row["repo"], "found_in": repos, **info})
                files = zlib.decompress(row["files"]).decode().split("\n") if row["files"] else []
                files = [f for f in files if f]
                if sub == ["files"]:
                    return self.send_json(200, {
                        "repo": row["repo"], "name": info["name"], "version": info.get("version"),
                        "count": len(files), "files": files})
                pkg_path = self.index.package_path(row["repo"], info.get("filename", ""))
                if pkg_path is None:
                    return self.error(503, "package file not present on the mirror",
                                      filename=info.get("filename"))
                if sub[0] == "files":
                    return self.serve_file(row["repo"], info, files, pkg_path, "/".join(sub[1:]))
                return self.serve_archive(row["repo"], info, files, pkg_path,
                                          parse_qs(url.query).get("path", []),
                                          qs.get("format", "tar"))
            return self.error(404, "no such endpoint")
        except BrokenPipeError:
            pass  # client went away mid-download
        except Exception:
            log.exception("error handling %s", self.path)
            return self.error(500, "internal error")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--mirror", default="/srv/www/archlinux")
    ap.add_argument("--arch", default="x86_64")
    ap.add_argument("--db", default="/var/lib/pkginfo/index.sqlite")
    ap.add_argument("--tokens", default="/etc/pkginfo/tokens")
    ap.add_argument("--listen", default="127.0.0.1:8301", help="HOST:PORT")
    ap.add_argument("--web", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"),
                    help="web client page served at / (default: index.html next to this script)")
    ap.add_argument("--interval", type=int, default=60, help="seconds between mirror checks")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    index = Index(args.db, args.mirror, args.arch)
    threading.Thread(target=index.run_forever, args=(args.interval,), daemon=True).start()

    Handler.index, Handler.tokens, Handler.page_path = index, Tokens(args.tokens), args.web
    host, _, port = args.listen.rpartition(":")
    srv = ThreadingHTTPServer((host.strip("[]") or "0.0.0.0", int(port)), Handler)
    srv.daemon_threads = True
    log.info("listening on %s (auth %s)", args.listen,
             "on" if Handler.tokens.get() else "OFF: no tokens configured")
    srv.serve_forever()


if __name__ == "__main__":
    main()
