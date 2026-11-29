"""Package cache layout: recipe snapshots, downloaded archives and extracted package sources."""

import hashlib
import shutil
from pathlib import Path
from urllib.parse import quote, unquote

from .. import GnbError, utils


class Cache:
    """Directory layout under one cache root (project `.gnb` or global `~/.gnb`).

        repos/<sha256(url)>/                       recipe repository snapshots
        downloads/<name>/<version>/<sha>.<ext>     downloaded archives
        packages/<name>/<version>/                 package sources (+ .gnb marker)
    """

    def __init__(self, root: Path):
        self.root = Path(root).expanduser().resolve()

    @staticmethod
    def default_root(global_cache: bool = False) -> Path:
        """`./.gnb` of the current directory, or the shared `~/.gnb`."""
        return Path.home() / ".gnb" if global_cache else Path.cwd() / ".gnb"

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
        """Sorted subdirectories, or none when `directory` does not exist."""
        if not directory.is_dir():
            return []
        return sorted(path for path in directory.iterdir() if path.is_dir())

    def ensure(self) -> None:
        utils.ensure_ignored_dir(self.root)

    def repo_dir(self, url: str) -> Path:
        """repos/<sha256(url)>; refuses ancestors replaced by symlinks."""
        directory = self.repos_dir / hashlib.sha256(url.encode()).hexdigest()
        for path in (directory.parent, directory, directory / "snapshots"):
            if path.is_symlink():
                raise GnbError(f"unsafe repository cache ancestor symlink: {path}")
        return directory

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
        """packages/<name>/<version>: extraction directory of one package source."""
        return self.package_root(name) / self.version_name(version)

    def download_root(self, name: str) -> Path:
        """downloads/<name>: every downloaded archive of one package."""
        return self.downloads_dir / self._name(name)

    def download_path(self, name: str, version: str, digest: str, ext: str) -> Path:
        return self.download_root(name) / self.version_name(version) / f"{digest}.{ext}"

    @staticmethod
    def delete_versions(
        root: Path, name: str, version: str | None, all_versions: bool, action: str
    ) -> list[Path]:
        """Delete one version of package `name` under `root` (`packages/<name>` or
        `downloads/<name>`), or every version; `action` is the command, for messages.
        Returns the directories deleted; the package directory goes with its last version."""
        if not root.is_dir():
            raise GnbError(f"package {name!r} not found in {root.parent}")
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
            if not target.is_dir():
                raise GnbError(
                    f"{name} {version} not found in {root} "
                    f"(cached: {', '.join(cached) or 'none'})"
                )
            targets = [target]
        try:
            for directory in targets:
                shutil.rmtree(directory)
            if not any(root.iterdir()):
                root.rmdir()
        except OSError as e:
            raise GnbError(f"cannot remove from {root}: {e}") from e
        return targets
