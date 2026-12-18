"""Resolve recipe repositories to local roots in their declared lookup order.

Local paths (including file URIs) are used in place. Git HEAD and HTTP
``gnbrepo.json`` manifests are cached under ``cache/repos/<sha256(url)>``;
remove that URL's cache to refresh. Repository URLs have no revision suffix:
package versions pin their own sources, which this module never downloads.
"""

import json
import os
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .. import GnbError, log, utils
from . import archive, download
from .cache import Cache
from .download import GIT_COMMIT_RE, SHA256_RE, DownloadSettings, GitDownloader


@dataclass(frozen=True)
class Repo:
    """One recipe repository."""

    def local_dir(
        self, cache: Cache, settings: DownloadSettings, *, fetch: bool = True
    ) -> Path:
        """The local directory holding the repository's package recipes."""
        raise NotImplementedError


@dataclass(frozen=True)
class LocalRepo(Repo):
    path: Path

    def local_dir(
        self, cache: Cache, settings: DownloadSettings, *, fetch: bool = True
    ) -> Path:
        log.debug(f"repository {self.path}: local, used in place")
        return self.path


def _read_refs(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        refs = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise GnbError(
            f"cannot read repository cache {path}: {e}; delete its repository cache to refresh"
        ) from e
    if not isinstance(refs, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and GIT_COMMIT_RE.fullmatch(v)
        for k, v in refs.items()
    ):
        raise GnbError(
            f"invalid repository cache {path}; delete its repository cache to refresh"
        )
    return refs


def _snapshot_of(root: Path) -> bool:
    """Whether `root` holds a usable snapshot (a recorded head that is a directory)."""
    try:
        head = _read_refs(root / "refs.json").get("head")
        return bool(head) and (root / "snapshots" / head).is_dir()
    except GnbError:
        return False


def _check_links(root: Path, where: str) -> None:
    if root.is_symlink():
        raise GnbError(f"{where}: unsafe repository snapshot symlink {root}")
    boundary = root.resolve()
    for directory, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(directory) / name
            if path.is_symlink():
                try:
                    path.resolve().relative_to(boundary)
                except (ValueError, RuntimeError, OSError) as e:
                    raise GnbError(
                        f"{where}: unsafe repository symlink {path.relative_to(root)}: {e}"
                    ) from e


@dataclass(frozen=True)
class RemoteRepo(Repo):
    """A repository cached as an immutable HEAD snapshot under cache/repos/<sha256(url)>."""

    url: str

    def snapshot(self, dest: Path, temp: Path, settings: DownloadSettings) -> str:
        """Place the repository content at `dest`; return its identity (commit or sha256)."""
        raise NotImplementedError

    def local_dir(
        self, cache: Cache, settings: DownloadSettings, *, fetch: bool = True
    ) -> Path:
        url = self.url
        # the primary cache's entry when it has the repository, else the fallback's
        root = cache.repo_dir(url)
        primary = cache.repos_dir / root.name
        if cache.fallback is not None and root != primary and not _snapshot_of(root):
            root = primary  # the fallback's entry is incomplete: fetch into the primary
        refs_path = root / "refs.json"
        refs = _read_refs(refs_path)
        snapshots = root / "snapshots"
        head = refs.get("head")
        try:
            if head and (snapshots / head).is_dir():
                target = snapshots / head
                _check_links(target, url)
                log.debug(f"repository {url}: cached snapshot {head[:12]}")
                return target
            if not fetch:
                raise GnbError(
                    f"{url}: remote repository is not cached; run `gnb config` without `--skip`"
                )
            cache.ensure()
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="snapshot.tmp-", dir=root) as temporary:
                temp = Path(temporary)
                snapshot = temp / "snapshot"
                log.debug(f"repository {url}: fetching a snapshot")
                identity = self.snapshot(snapshot, temp, settings)
                _check_links(snapshot, url)
                target = snapshots / identity
                snapshots.mkdir(exist_ok=True)
                if target.exists():
                    if not target.is_dir():
                        raise GnbError(
                            f"invalid repository cache snapshot {target}; "
                            "delete its cache to refresh"
                        )
                    _check_links(target, url)
                else:
                    try:
                        os.rename(snapshot, target)
                    except OSError:
                        # Windows refuses to rename onto an existing directory.
                        if not target.is_dir():
                            raise
                        _check_links(target, url)
                refs["head"] = identity
                staged_refs = temp / "refs.json"
                staged_refs.write_text(json.dumps(refs, sort_keys=True) + "\n")
                os.replace(staged_refs, refs_path)
                return target
        except OSError as e:
            raise GnbError(f"cannot cache repository {url}: {e}") from e


@dataclass(frozen=True)
class GitRepo(RemoteRepo):
    def snapshot(self, dest: Path, temp: Path, settings: DownloadSettings) -> str:
        return GitDownloader().checkout(self.url, dest, self.url, None, settings)


def _manifest(url: str, settings: DownloadSettings) -> tuple[str, str, int | None]:
    parsed = utils.parse_url(url, "repository")
    if not parsed.path.endswith(".json"):
        parsed = parsed._replace(path=parsed.path.rstrip("/") + "/gnbrepo.json")
    manifest_url = urllib.parse.urlunsplit(parsed)
    try:
        with download.open_url(manifest_url, proxy=settings.proxy) as response:
            final_url = response.geturl()
            data = json.load(response)
    except (OSError, ValueError) as e:
        raise GnbError(f"cannot read repository manifest {manifest_url}: {e}") from e
    if not isinstance(data, dict) or set(data) - {"url", "sha256", "strip"}:
        raise GnbError(
            f"{manifest_url}: repository manifest must contain url, sha256 and optional strip"
        )
    if not isinstance(data.get("url"), str) or not data["url"]:
        raise GnbError(f"{manifest_url}: url must be a non-empty string")
    sha = data.get("sha256")
    if not isinstance(sha, str) or not SHA256_RE.fullmatch(sha):
        raise GnbError(f"{manifest_url}: sha256 must be a 64-digit hexadecimal digest")
    strip = data.get("strip")
    if "strip" in data and (
        isinstance(strip, bool) or not isinstance(strip, int) or strip < 0
    ):
        raise GnbError(f"{manifest_url}: strip must be a non-negative integer")
    try:
        archive_url = urllib.parse.urljoin(final_url, data["url"])
    except ValueError as e:
        raise GnbError(f"{manifest_url}: invalid snapshot url: {e}") from e
    parsed = utils.parse_url(archive_url, "repository")
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.fragment:
        raise GnbError(
            f"{manifest_url}: snapshot url must use HTTP or HTTPS without a fragment"
        )
    return archive_url, sha.lower(), strip


@dataclass(frozen=True)
class ManifestRepo(RemoteRepo):
    """A gnbrepo.json manifest naming a checksummed snapshot archive."""

    def snapshot(self, dest: Path, temp: Path, settings: DownloadSettings) -> str:
        archive_url, identity, strip = _manifest(self.url, settings)
        extension = archive.extension_of(
            urllib.parse.unquote(utils.parse_url(archive_url, "repository").path)
        )
        file = download.download_file(
            archive_url, identity, temp / f"archive.{extension}", self.url, settings
        )
        archive.extract(file, dest, strip)
        return identity


def _is_git(parsed: urllib.parse.SplitResult) -> bool:
    return parsed.scheme in ("git", "ssh") or parsed.path.endswith(".git")


def parse_repo(value: str, base: Path) -> Repo:
    """Classify one `repos` entry; `base` anchors relative local paths."""
    if not isinstance(value, str) or not value:
        raise GnbError("repository must be a non-empty string")
    if os.path.isabs(value):
        if "#" in value:
            raise GnbError(
                f"{value}: repository paths take no revision; pin versions "
                "in the package's gnb.toml instead"
            )
        local = Path(value)
    else:
        parsed = utils.parse_url(value, "repository")
        if not parsed.scheme:
            if ":" in value.split("/", 1)[0]:
                raise GnbError(f"{value}: use an explicit ssh:// URL for a Git repository")
            local = base / Path(value).expanduser()
        elif parsed.scheme == "file":
            if (
                parsed.netloc.lower() not in ("", "localhost")
                or not parsed.path.startswith("/")
                or parsed.query
                or parsed.fragment
            ):
                raise GnbError(
                    f"invalid local repository URI {value!r}; use a local absolute file URI"
                )
            local = Path(urllib.request.url2pathname(parsed.path))
        else:
            if parsed.scheme not in ("git", "ssh", "http", "https") or not parsed.hostname:
                raise GnbError(
                    f"unsupported repository URL {value!r}; use file, git, ssh, http or https"
                )
            if parsed.fragment:
                raise GnbError(
                    f"{value}: repository URLs take no revision; pin versions "
                    "in the package's gnb.toml instead"
                )
            cls = GitRepo if _is_git(parsed) else ManifestRepo
            return cls(value)
    try:
        return LocalRepo(local.resolve())
    except (OSError, RuntimeError) as e:
        raise GnbError(f"cannot resolve local repository {value!r}: {e}") from e


def local_dirs(
    values: list[str], base: Path, cache: Cache, settings: DownloadSettings = DownloadSettings(),
    *, fetch: bool = True,
) -> list[Path]:
    """Resolve all recipe inputs once, retaining first-repository lookup order; with
    `fetch=False` only what is already cached is used."""
    base = base.expanduser().resolve()
    repos = [parse_repo(value, base) for value in values]
    resolved: dict[Repo, Path] = {}
    for repo in repos:
        if repo not in resolved:
            resolved[repo] = repo.local_dir(cache, settings, fetch=fetch)
    return [resolved[repo] for repo in repos]


def existing_dirs(values: list[str], base: Path) -> list[Path]:
    """The directories of local recipe repositories, without fetching anything: a remote
    repository must have been resolved with `local_dirs` first."""
    base = base.expanduser().resolve()
    directories = []
    for value in values:
        repo = parse_repo(value, base)
        if not isinstance(repo, LocalRepo):
            raise GnbError(f"{value}: remote repository is not fetched; resolve it first")
        directories.append(repo.path)
    return directories
