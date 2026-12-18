"""Bring one package source into the cache: a Git checkout or a checksummed archive.

The url decides the source kind: a git url (git://, ssh://, git+..., or a path
ending in .git) is checked out at the pinned tag or commit; a local directory
(bare path or file://) is used in place; anything else is an archive, downloaded
and sha256-checked. Cache-managed sources carry a `.gnb` marker (url, hash,
version); an entry is reused only when its url and hash match.
"""

import hashlib
import os
import tempfile
import time
import tomllib
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .. import GnbError, log, utils
from . import archive, download
from .cache import Cache
from .download import SHA256_RE, DownloadSettings, GitDownloader

MARKER_FILE = ".gnb"


def kind_of(url: str) -> str:
    """"path", "git" or "archive", by the shape of the url alone."""
    parsed = urlsplit(url)
    if (
        parsed.scheme == "file"
        or os.path.isabs(url)
        or (not parsed.scheme and ":" not in url.split("/")[0])
    ):
        return "path"
    if (
        parsed.scheme in ("git", "ssh")
        or parsed.scheme.startswith("git+")
        or parsed.path.endswith(".git")
    ):
        return "git"
    return "archive"


def local_dir(url: str, base: Path, planned: Path, name: str) -> Path:
    """The local directory of an in-place source, else `planned` (cache-managed)."""
    parsed = utils.parse_url(url, f"package {name!r}")
    if kind_of(url) != "path":
        return planned
    if parsed.scheme == "file":
        if parsed.netloc not in ("", "localhost"):
            raise GnbError(f"package {name!r}: nonlocal file source {url!r}")
        source = Path(urllib.request.url2pathname(parsed.path))
    else:
        source = Path(url)
    if not source.is_absolute():
        source = base / source
    source = source.resolve()
    if not source.is_dir():
        raise GnbError(f"package {name!r}: local source directory not found: {source}")
    return source


def read_marker(directory: Path) -> dict | None:
    """Fields of a cached package's marker, or None when absent or unreadable."""
    try:
        return tomllib.loads((directory / MARKER_FILE).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None


def _complete(target: Path, fields: dict, where: str) -> bool:
    marker = read_marker(target)
    if marker is None:
        return False
    if any(marker.get(key) != fields[key] for key in ("url", "hash")):
        raise GnbError(
            f"{where}: cached package identity differs; delete {target} before replacing it"
        )
    return True


@contextmanager
def _entry_lock(root: Path, *, entry: Path) -> Iterator[None]:
    """Hold the lock of one cache entry, waiting for another process publishing the same
    one: two `gnb config` runs may fetch a package at the same time, and only one may write
    its download file and entry. Locks live under `<cache>/.locks`, never inside a package
    directory: an entry is published by renaming a whole directory into place."""
    path = root / ".locks" / hashlib.sha256(str(entry).encode()).hexdigest()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a+b")
    except OSError:  # an unwritable cache reports that when it fetches, not here
        yield
        return
    with handle:
        if os.name == "nt":
            import msvcrt

            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            while True:  # LK_LOCK gives up after 10 s; wait like flock does
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.2)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def fetch(
    name: str,
    version: str,
    url: str,
    digest: str,
    cache: Cache,
    base: Path,
    settings: DownloadSettings = DownloadSettings(),
) -> Path:
    """Make one package source available; returns its ready source directory.

    `base` anchors relative local urls (the recipe directory). `digest` is the
    sha256 of an archive, or the tag/commit of a Git source.
    """
    where = f"{name} {version}"
    kind = kind_of(url)
    if kind == "git" and not digest:
        raise GnbError(f"{where}: git rev must be a non-empty tag or full commit ID")
    if kind == "archive" and not SHA256_RE.fullmatch(digest):
        raise GnbError(f"{where}: sha256 must be 64 hexadecimal digits, got {digest!r}")
    digest = digest.lower() if kind == "archive" else digest
    fields = {"url": url, "hash": digest, "version": version}
    # the primary cache's entry when it holds the source, else the fallback's (used in
    # place, never written to); a new entry always lands in the primary
    target = cache.package_dir(name, version)
    local = local_dir(url, base, target, name)
    if local != target:
        return local
    if version in ("", ".", "..") or "\0" in version:
        raise GnbError(f"{where}: invalid cache-managed version {version!r}")
    if not _complete(target, fields, where):
        if cache.fallback is not None and _complete(
            cache.fallback.package_dir(name, version), fields, where
        ):
            return cache.fallback.package_dir(name, version)
        if os.path.lexists(target):
            log.warn(f"{where}: incomplete cache entry {target}, fetching it again")
        cache.ensure()
        try:
            with _entry_lock(cache.root, entry=target), log.progress(
                f"fetching {where} ({kind})"
            ):
                # another process may have published this entry while we waited
                if not _complete(target, fields, where):
                    _install(kind, name, version, url, digest, fields, cache, target, settings)
        except (GnbError, OSError, KeyboardInterrupt) as e:
            # leave no empty package/download directories behind a failed or interrupted fetch
            downloads = cache.download_root(name)
            for directory in (target.parent, downloads / target.name, downloads):
                try:
                    directory.rmdir()
                except OSError:
                    pass
            if isinstance(e, OSError):
                raise GnbError(f"{where}: cannot fetch into {target}: {e}") from e
            raise
    else:
        log.info(f"cached {where}")
    return target


def _install(kind, name, version, url, digest, fields, cache, target, settings) -> None:
    where = f"{name} {version}"
    if os.path.lexists(target):
        if target.is_symlink() or not target.is_dir():
            target.unlink()
        else:
            utils.remove_tree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"{target.name}.tmp-", dir=target.parent) as tmp:
        source = Path(tmp) / "source"
        _populate(kind, name, version, url, digest, source, cache, settings)
        if os.path.lexists(source / MARKER_FILE):
            raise GnbError(f"{where}: source contains the reserved cache marker {MARKER_FILE}")
        (source / MARKER_FILE).write_text(_marker_text(fields), encoding="utf-8")
        try:
            os.rename(source, target)
        except OSError as e:
            # another process may have published the same entry meanwhile
            if not _complete(target, fields, where):
                raise GnbError(f"{where}: cannot publish package {target}: {e}") from e
            utils.remove_tree(source)


def _populate(kind, name, version, url, digest, dest, cache, settings) -> None:
    where = f"{name} {version}"
    if kind == "git":
        log.debug(f"cloning {url} @ {digest}")
        GitDownloader().checkout(url.removeprefix("git+"), dest, where, digest, settings)
        return
    ext = archive.extension_of(unquote(urlsplit(url).path).rsplit("/", 1)[-1])
    log.debug(f"archive {url}" + (f" via proxy {settings.proxy}" if settings.proxy else ""))
    file = download.download_file(
        url, digest, cache.download_path(name, version, digest, ext), where,
        settings,
    )
    log.debug(f"extracting {file}")
    archive.extract(file, dest)


def _toml_str(text: str) -> str:
    escapes = {'"': '\\"', "\\": "\\\\"}
    return '"' + "".join(
        escapes.get(c) or (f"\\u{ord(c):04X}" if c < " " or c == "\x7f" else c) for c in text
    ) + '"'


def _marker_text(fields: dict) -> str:
    return "".join(f"{key} = {_toml_str(value)}\n" for key, value in fields.items())
