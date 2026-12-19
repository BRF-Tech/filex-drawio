#!/usr/bin/env python3
"""Build dist/ui.zip — draw.io as a filex app interface (no module).

    python build.py                    # fetch draw.io's pinned source, build dist/
    python build.py --repo ../drawio   # read it from a local clone of jgraph/drawio (still checked against the pin)
    python build.py --stamp            # also pin: the empty source fields of drawio.lock.json, then
                                       # ui.bundle.url + sha256 in filex-app.json

What goes into the bundle:

- draw.io's web application as its release tag publishes it: the directory
  src/main/webapp of github.com/jgraph/drawio at the commit drawio.lock.json
  pins, every file but WEB-INF/ and META-INF/ (the Java servlet parts a
  static interface does not use). It is what draw.io's own Docker image
  (jgraph/drawio) serves; from 33.0.3 on, draw.io's releases carry no
  draw.war. The lock pins the release tag, its commit, the git tree of
  src/main/webapp and the sha256 of its files; a source that does not match
  is refused. A lock with a draw.war url (draw.io 33.0.2 and earlier) builds
  from that draw.war, as before.
- js/PreConfig.js — the file draw.io loads first on a self-hosted domain —
  with two scripts appended: the filex interface SDK (vendor/, the
  @brftech/filex-app-ui IIFE build) and filex-adapter.js, which speaks
  draw.io's embed protocol to filex. Nothing of draw.io's own code changes.
- filex/blank.xml — the blank page a new .drawio file starts as
  (template/blank.xml; the manifest's new_documents template).
- LICENSE (draw.io's Apache License 2.0, LICENSES/drawio-Apache-2.0.txt) and
  NOTICE at the top of the bundle; draw.io's own license files stay where
  draw.io put them (img/, shapes/, stencils/, templates/, js/libavoid-js/).

The zip is REPRODUCIBLE, byte for byte, on any machine: filex-app.json pins
its sha256 and a GitHub install checks it, so the bundle CI builds at a tag
must be the very bundle the manifest was stamped with. draw.io's files are
read from git's objects, not from a checkout (whose line endings depend on
the machine), in the order of their paths, and compressed with zlib's
deflate at its default level (zlib-ng, which compresses differently, is
refused). The four entries this build writes are stored uncompressed.
Every entry gets the same timestamp and attributes.
"""
import argparse
import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import time
import urllib.request
import zipfile
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCK_FILE = HERE / 'drawio.lock.json'
LOCK = json.loads(LOCK_FILE.read_text(encoding='utf-8'))
MANIFEST = HERE / 'filex-app.json'
SDK = HERE / 'vendor' / 'filex-app-ui.iife.js'
ADAPTER = HERE / 'filex-adapter.js'
REPO = 'BRF-Tech/filex-drawio'
DRAWIO_GIT = 'https://github.com/jgraph/drawio.git'
SOURCE = HERE / 'dist' / 'drawio-src'  # the partial clone of draw.io's source
WEBAPP = 'src/main/webapp'
PINS = ('commit', 'tree', 'sha256')

# 1980-01-01 00:00:00 in MS-DOS time/date: the earliest a zip can say.
DOS_TIME, DOS_DATE = 0, (0 << 9) | (1 << 5) | 1
SKIP = ('WEB-INF/', 'META-INF/')
EXTRA = (('filex/blank.xml', HERE / 'template' / 'blank.xml'),
         ('LICENSE', HERE / 'LICENSES' / 'drawio-Apache-2.0.txt'),
         ('NOTICE', HERE / 'NOTICE'))
# What NOTICE says draw.io's files came from, and what a bundle made from a draw.war says instead.
NOTICE_SOURCE = ("   its release - src/main/webapp of its release tag; the tag, its commit, the\n"
                 "   tree and the sha256 of its files are pinned in drawio.lock.json.\n")
NOTICE_WAR = "   its release - draw.war, version and sha256 pinned in drawio.lock.json.\n"


def lf(b: bytes) -> bytes:
    """This repository's own text as LF, whatever the checkout made of it
    (a Windows checkout may hold CRLF): the bundle must not depend on it."""
    return b.replace(b'\r\n', b'\n')


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def preconfig(pre: bytes) -> bytes:
    sdk = lf(SDK.read_bytes()).decode('utf-8')
    adapter = lf(ADAPTER.read_bytes()).decode('utf-8')
    return (pre.decode('utf-8') + '\n' + sdk + '\n' + adapter).encode('utf-8')


# ------------------------------------------------------------------ the source

# git run from a hook or a worktree may carry these, and they would point -C at another repository
GIT_ENV = {k: v for k, v in os.environ.items()
           if k not in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY',
                        'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_COMMON_DIR')}


def git(repo: Path, *args: str, inp: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(['git', '-C', str(repo), *args], input=inp, capture_output=True, env=GIT_ENV)
    if check and r.returncode != 0:
        sys.exit(f"git {' '.join(args)}: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r


def retried(repo: Path, *args: str) -> None:
    """A fetch from GitHub, which fails now and then: three tries."""
    for n in range(3):
        r = git(repo, *args, check=False)
        if r.returncode == 0:
            return
        print(f"git ({n + 1}/3): {r.stderr.decode('utf-8', 'replace').strip()}", file=sys.stderr)
        if n < 2:
            time.sleep(10 * (n + 1))
    sys.exit(f"git {' '.join(args)} failed three times")


def tag_commit(lock: dict) -> str:
    """The commit the release tag names on GitHub today (a tag that moved is refused)."""
    tag = lock['tag']
    r = subprocess.run(['git', 'ls-remote', lock['repo'], f'refs/tags/{tag}', f'refs/tags/{tag}^{{}}'],
                       capture_output=True, text=True, env=GIT_ENV)
    if r.returncode != 0:
        sys.exit(f"git ls-remote {lock['repo']}: {r.stderr.strip()}")
    refs = {ref: oid for oid, ref in (line.split('\t') for line in r.stdout.splitlines())}
    commit = refs.get(f'refs/tags/{tag}^{{}}') or refs.get(f'refs/tags/{tag}')
    if not commit:
        sys.exit(f"{lock['repo']} has no tag {tag}")
    return commit


def fetch(lock: dict) -> Path:
    """The pinned commit's src/main/webapp, in a partial clone under dist/ (only that directory's files
    are downloaded); a clone that already holds the commit is used as it is."""
    repo = SOURCE
    if not (repo / '.git').exists():
        repo.mkdir(parents=True, exist_ok=True)
        git(repo, 'init', '-q')
        git(repo, 'remote', 'add', 'origin', lock['repo'])
    git(repo, 'remote', 'set-url', 'origin', lock['repo'])
    head = git(repo, 'rev-parse', '-q', '--verify', 'HEAD^{commit}', check=False).stdout.decode().strip()
    if head != lock['commit']:
        print(f"fetching {lock['repo']} {lock['commit']} ({WEBAPP})")
        retried(repo, '-c', 'protocol.version=2', 'fetch', '-q', '--no-tags', '--depth', '1',
                '--filter=blob:none', 'origin', lock['commit'])
        git(repo, 'sparse-checkout', 'set', '--no-cone', f'/{WEBAPP}/')
        # The checkout downloads the files of the sparse directory in one batch.
        retried(repo, '-c', 'advice.detachedHead=false', '-c', 'core.autocrlf=false', 'checkout', '-q',
                '--detach', lock['commit'])
    return repo


def read_source(repo: Path, commit: str) -> tuple[dict[str, bytes], str, str]:
    """{path: bytes} of src/main/webapp at the commit, read from git's objects; its tree id and the
    sha256 of its files (of the `sha256sum` lines of every file, sorted by path)."""
    got = git(repo, 'rev-parse', '-q', '--verify', f'{commit}^{{commit}}', check=False).stdout.decode().strip()
    if got != commit:
        sys.exit(f'{repo}: no commit {commit}')
    tree = git(repo, 'rev-parse', f'{commit}:{WEBAPP}').stdout.decode().strip()
    entries = []
    for rec in git(repo, 'ls-tree', '-r', '-z', tree).stdout.split(b'\0'):
        if not rec:
            continue
        meta, path = rec.split(b'\t', 1)
        mode, kind, oid = meta.decode().split()
        if kind != 'blob' or mode not in ('100644', '100755'):
            sys.exit(f'{WEBAPP}/{path.decode()}: a {kind} of mode {mode}; the bundle holds plain files only')
        entries.append((path.decode('utf-8'), oid))
    out = git(repo, 'cat-file', '--batch', inp=''.join(f'{oid}\n' for _, oid in entries).encode()).stdout
    files: dict[str, bytes] = {}
    pos = 0
    for path, oid in entries:
        nl = out.index(b'\n', pos)
        head = out[pos:nl].split()
        if len(head) != 3 or head[0].decode() != oid or head[1] != b'blob':
            sys.exit(f'git cat-file: {path}: {out[pos:nl][:200]!r}')
        size = int(head[2])
        files[path] = out[nl + 1:nl + 1 + size]
        pos = nl + 1 + size + 1
    listing = ''.join(f'{sha256(files[p])}  {p}\n' for p in sorted(files))
    return files, tree, sha256(listing.encode('utf-8'))


# ------------------------------------------------------------------ the zip

class Writer:
    """A zip written by hand, so every byte is decided here."""

    def __init__(self) -> None:
        self.out = bytearray()
        self.central = bytearray()
        self.count = 0

    def add(self, name: str, method: int, crc: int, csize: int, usize: int, payload: bytes) -> None:
        nb = name.encode('utf-8')
        flags = 0x0800  # names are UTF-8
        offset = len(self.out)
        self.out += struct.pack('<IHHHHHIIIHH', 0x04034B50, 20, flags, method, DOS_TIME, DOS_DATE,
                                crc, csize, usize, len(nb), 0)
        self.out += nb + payload
        self.central += struct.pack('<IHHHHHHIIIHHHHHII', 0x02014B50, (3 << 8) | 20, 20, flags, method,
                                    DOS_TIME, DOS_DATE, crc, csize, usize, len(nb), 0, 0, 0, 0,
                                    0o100644 << 16, offset)
        self.central += nb
        self.count += 1

    def stored(self, name: str, data: bytes) -> None:
        self.add(name, 0, zlib.crc32(data) & 0xFFFFFFFF, len(data), len(data), data)

    def deflated(self, name: str, data: bytes) -> None:
        c = zlib.compressobj(6, zlib.DEFLATED, -15, 8, zlib.Z_DEFAULT_STRATEGY)
        payload = c.compress(data) + c.flush()
        self.add(name, 8, zlib.crc32(data) & 0xFFFFFFFF, len(payload), len(data), payload)

    def extras(self, names: set[str], war: bool = False) -> None:
        for name, path in EXTRA:
            if name in names:
                sys.exit(f'draw.io already has {name}; choose another name for it')
            data = lf(path.read_bytes())
            if war and name == 'NOTICE':
                if NOTICE_SOURCE.encode() not in data:
                    sys.exit('NOTICE does not say where draw.io comes from as build.py expects (NOTICE_SOURCE)')
                data = data.replace(NOTICE_SOURCE.encode(), NOTICE_WAR.encode())
            self.stored(name, data)

    def finish(self) -> bytes:
        cd_off = len(self.out)
        self.out += self.central
        self.out += struct.pack('<IHHHHIIH', 0x06054B50, 0, 0, self.count, self.count,
                                len(self.central), cd_off, 0)
        return bytes(self.out)


def build(files: dict[str, bytes]) -> tuple[bytes, int]:
    if 'ng' in zlib.ZLIB_RUNTIME_VERSION.lower():
        sys.exit(f'zlib {zlib.ZLIB_RUNTIME_VERSION}: zlib-ng compresses differently from zlib, '
                 'and the bundle would not be the one filex-app.json pins; build with a Python on zlib')
    w = Writer()
    names = set()
    for name in sorted(files):
        if name.startswith(SKIP):
            continue
        names.add(name)
        if name == 'js/PreConfig.js':
            w.stored(name, preconfig(files[name]))
        else:
            w.deflated(name, files[name])
    w.extras(names)
    return w.finish(), w.count


# ------------------------------------------- draw.war (draw.io 33.0.2 and earlier)

def fetch_war(local: str | None) -> bytes:
    if local:
        data = Path(local).read_bytes()
    else:
        cache = HERE / 'dist' / f"draw-{LOCK['version']}.war"
        if cache.exists():
            data = cache.read_bytes()
        else:
            print(f"downloading {LOCK['url']}")
            with urllib.request.urlopen(LOCK['url']) as r:
                data = r.read()
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(data)
    got = sha256(data)
    if got != LOCK['sha256']:
        sys.exit(f"draw.war sha256 {got} is not the pinned {LOCK['sha256']} (drawio.lock.json)")
    return data


def raw_entry(war: bytes, info: zipfile.ZipInfo) -> bytes:
    """The compressed bytes of one entry, as draw.war holds them."""
    off = info.header_offset
    sig, = struct.unpack('<I', war[off:off + 4])
    if sig != 0x04034B50:
        sys.exit(f'draw.war: no local header for {info.filename}')
    nlen, xlen = struct.unpack('<HH', war[off + 26:off + 30])
    start = off + 30 + nlen + xlen
    return war[start:start + info.compress_size]


def build_war(war: bytes) -> tuple[bytes, int]:
    """draw.war's entries in its order, with their compressed bytes as they are."""
    src = zipfile.ZipFile(io.BytesIO(war))
    w = Writer()
    names = set()
    for info in src.infolist():
        name = info.filename
        if name.startswith(SKIP) or name.endswith('/'):
            continue
        names.add(name)
        if name == 'js/PreConfig.js':
            w.stored(name, preconfig(src.read(name)))
            continue
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            sys.exit(f'draw.war: {name} uses compression {info.compress_type}; filex serves stored or deflate')
        w.add(name, info.compress_type, info.CRC, info.compress_size, info.file_size, raw_entry(war, info))
    w.extras(names, war=True)
    return w.finish(), w.count


# ------------------------------------------------------------------ main

def from_source(args) -> tuple[bytes, int]:
    # The lock as this build writes it: a lock a bump edited (filex-apps-bot sets version, tag and
    # commit, empties tree and sha256) keeps the keys of the draw.war it replaced until --stamp.
    lock = {'version': LOCK['version'], 'repo': LOCK.get('repo') or DRAWIO_GIT,
            'tag': LOCK.get('tag') or f"v{LOCK['version']}", **{k: LOCK.get(k, '') for k in PINS}}
    if lock['tag'] != f"v{lock['version']}":
        sys.exit(f"drawio.lock.json: tag {lock['tag']} is not v{lock['version']}")
    if args.stamp:
        named = tag_commit(lock)
        if not lock.get('commit'):
            lock['commit'] = named
        elif named != lock['commit']:
            sys.exit(f"{lock['repo']} tag {lock['tag']} names {named}, drawio.lock.json pins {lock['commit']}")
    elif not all(lock.get(k) for k in PINS):
        sys.exit('drawio.lock.json does not pin ' + ', '.join(k for k in PINS if not lock.get(k))
                 + ' - run: python build.py --stamp')
    repo = Path(args.repo) if args.repo else fetch(lock)
    files, tree, digest = read_source(repo, lock['commit'])
    for key, got in (('tree', tree), ('sha256', digest)):
        if lock.get(key) and lock[key] != got:
            sys.exit(f"draw.io {lock['commit'][:12]} {WEBAPP}: {key} {got}, drawio.lock.json pins {lock[key]}")
        lock[key] = got
    if args.stamp and lock != LOCK:
        LOCK_FILE.write_text(json.dumps(lock, indent=2) + '\n', encoding='utf-8', newline='\n')
        print(f"drawio.lock.json: pinned {lock['tag']} = {lock['commit']}, tree {tree}")
    return build(files)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--repo', help='a local clone of jgraph/drawio holding the pinned commit')
    ap.add_argument('--war', help='a local draw.war, for a lock that pins one (checked against it)')
    ap.add_argument('--stamp', action='store_true',
                    help="pin the lock's empty source fields, write ui.bundle.url and sha256 into filex-app.json")
    args = ap.parse_args()

    if 'commit' in LOCK:
        zipped, files = from_source(args)
    else:
        zipped, files = build_war(fetch_war(args.war))
    digest = sha256(zipped)
    dist = HERE / 'dist'
    dist.mkdir(exist_ok=True)
    (dist / 'ui.zip').write_bytes(zipped)
    (dist / 'ui.zip.sha256').write_text(f'{digest}  ui.zip\n', encoding='utf-8')

    manifest = json.loads(MANIFEST.read_text(encoding='utf-8'))
    if manifest['version'] != LOCK['version']:
        sys.exit(f"filex-app.json version {manifest['version']} is not draw.io {LOCK['version']} (drawio.lock.json)")
    url = f"https://github.com/{REPO}/releases/download/v{manifest['version']}/ui.zip"
    if args.stamp:
        manifest['ui']['bundle'] = {'url': url, 'sha256': digest}
        MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
    (dist / 'filex-app.json').write_bytes(MANIFEST.read_bytes())

    pinned = manifest['ui'].get('bundle', {}).get('sha256', '')
    print(f'dist/ui.zip: {files} files, {len(zipped) / (1 << 20):.1f} MiB, sha256 {digest} (zlib {zlib.ZLIB_RUNTIME_VERSION})')
    if pinned and pinned != digest:
        sys.exit(f'filex-app.json pins ui.bundle.sha256 {pinned}, this tree builds {digest} - run: python build.py --stamp')


if __name__ == '__main__':
    main()
