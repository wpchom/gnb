"""Package cache layout: recipe snapshots, downloaded archives and extracted package sources."""

import hashlib
from pathlib import Path
from urllib.parse import quote, unquote

from .. import GnbError, utils


class Cache:
    """Directory layout under one cache root (project `.gnb` or global `~/.gnb`).

        repos/\u003csha256(url)\u003e/                       recipe repository snapshots
        downloads/\u003cname\u003e/\u003cversion\u003e/\u003csha\u003e.\u003cext\u003e     downloaded archives
        packages/\u003cname\u003e/\u003cversion\u003e/                 package sources (+ .gnb marker)

    `fallback` is a second cache (None: this one only). An entry is looked up there when
    this one lacks it, and used in place; nothing is written to it, and a new entry
    always lands in this one.
    """

    def __init__(self, root: Path, fallback: Path | None = None):
        self.root = Path(root).expanduser().resolve()
        self.fallback = None if fallback is None else Cache(fallback)
        if self.fallback is not None and self.fallback.root == self.root:
            self.fallback = None  # the two are one cache: nothing to fall back to

    @classmethod
    def with_fallback(cls, root: Path) -> "Cache":
        """The cache at `root`, reading the global `~/.gnb` as its fallback when `root` is
        another directory (one that is the global cache itself has nothing to fall back to)."""
        global_root = (Path.home() / ".gnb").resolve()
        return cls(root, None if Path(root).expanduser().resolve() == global_root else global_root)

    @property
    def packages_dir(self) -> Path:
        return self.root / "packages"

    @property
    def downloads_dir(self) -> Path:
        return self.root / "downloads"

    @property
    def repos_dir(self) -> Path:
        return self.root / "repos"

    @staticmethod
    def subdirectories(directory: Path) -> list[Path]:
        """Sorted real subdirectories, or none when `directory` does not exist."""
        if directory.is_symlink() or not directory.is_dir():
            return []
        return sorted(
            path for path in directory.iterdir()
            if path.is_dir() and not path.is_symlink()
        )

    def ensure(self) -> None:
        utils.ensure_ignored_dir(self.root)

    def repo_dir(self, url: str) -> Path:
        """repos/<sha256(url)>; refuses ancestors replaced by symlinks."""
        directory = self.repos_dir / hashlib.sha256(url.encode()).hexdigest()
        self._check_links(directory)
        return self._with_fallback(directory)

    def _with_fallback(self, path: Path) -> Path:
        """`path` under this cache, or the same entry under the fallback when only it
        has the directory."""
        if self.fallback is not None and not path.is_dir():
            other = self.fallback.root / path.relative_to(self.root)
            if other.is_dir():
                return other
        return path

    def _check_links(self, directory: Path) -> None:
        """Refuse ancestors replaced by symlinks."""
        for path in (directory.parent, directory, directory / "snapshots"):
            if path.is_symlink():
                raise GnbError(f"unsafe repository cache ancestor symlink: {path}")

    @staticmethod
    def _name(name: str) -> str:
        if not utils.PACKAGE_NAME_RE.fullmatch(name):
            raise GnbError(f"invalid package name {name!r}")
        return name

    @staticmethod
    def version_name(version: str) -> str:
        """Directory name of a version under packages/<name> and downloads/<name>."""
        return quote(version, safe="")

    def package_root(self, name: str) -> Path:
        """packages/<name>: every cached version of one package."""
        return self.packages_dir / self._name(name)

    def package_dir(self, name: str, version: str) -> Path:
        """packages/<name>/<version>: extraction directory of one package source, under
        this cache whatever the fallback holds (a new entry lands here; `sources.fetch`
        looks at the fallback itself)."""
        return self.package_root(name) / self.version_name(version)

    def download_root(self, name: str) -> Path:
        """downloads/<name>: every downloaded archive of one package."""
        return self.downloads_dir / self._name(name)

    def download_path(self, name: str, version: str, digest: str, ext: str) -> Path:
        """downloads/<name>/<version>/<sha>.<ext>: this cache's own file, else the fallback's
        when only it has it (an archive is then extracted from there, not downloaded again)."""
        file = f"{digest}.{ext}"
        own = self.download_root(name) / self.version_name(version)
        if self.fallback is not None and not (own / file).is_file():
            other = self.fallback.downloads_dir / own.relative_to(self.downloads_dir)
            if (other / file).is_file():
                return other / file
        return own / file

    @staticmethod
    def delete_versions(
        root: Path, name: str, version: str | None, all_versions: bool, action: str
    ) -> list[Path]:
        """Delete one version of package `name` under `root` (`packages/<name>` or
        `downloads/<name>`), or every version; `action` is the command, for messages.
        Returns the directories deleted; the package directory goes with its last version."""
        for path in (root.parent, root):
            if path.is_symlink():
                raise GnbError(f"unsafe cache symlink: {path}")
        if not root.is_dir():
            raise GnbError(f"package {name!r} not found in {root.parent}")
        for entry in root.iterdir():
            if entry.is_symlink():
                raise GnbError(f"unsafe cache symlink: {entry}")
        cached = [unquote(path.name) for path in Cache.subdirectories(root)]
        # a version becomes a directory name: `.` and `..` would name the package directory
        # itself or its parent, and the wrong one would be deleted below
        if not all_versions and version in (".", ".."):
            raise GnbError(
                f"{name} {version} not found in {root} "
                f"(cached: {', '.join(cached) or 'none'})"
            )
        if all_versions and version:
            raise GnbError(f"{action} {name}: give a version or --all, not both")
        if not all_versions and not version:
            raise GnbError(
                f"{action} {name}: name a version or pass --all "
                f"(cached: {', '.join(cached) or 'none'})"
            )
        if all_versions:
            targets = Cache.subdirectories(root)
        else:
            target = root / Cache.version_name(version)
            if target.is_symlink() or not target.is_dir():
                raise GnbError(
                    f"{name} {version} not found in {root} "
                    f"(cached: {', '.join(cached) or 'none'})"
                )
            targets = [target]
        try:
            for directory in targets:
                utils.remove_tree(directory)
            if not any(root.iterdir()):
                root.rmdir()
        except OSError as e:
            raise GnbError(f"cannot remove from {root}: {e}") from e
        return targets
