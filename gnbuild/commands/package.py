"""Package cache commands: list, fetch, clean and remove."""

import argparse
from pathlib import Path

from .. import GnbError, log
from ..package import sources
from ..package.cache import Cache
from ..plan import recipes, tomlparse
from . import Command, add_download_args, read_download_settings


class _PackageAction(Command):
    """A cache action on a project's own cache: the one its `gnb.toml` names with `cache`
    (a path relative to it). The global `~/.gnb` is never the target, not even for a
    project that names no cache: deciding between the two by which directory the command
    was run from deletes the wrong one too easily. `list`, `clean` and `remove` read and
    write that cache only; `fetch` reads `~/.gnb` as its fallback, as a build does."""

    pkgname_nargs: str | None = None

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("pkgname", nargs=self.pkgname_nargs, help="package name")
        parser.add_argument(
            "-b", "--projectdir", type=Path, default=Path.cwd(),
            help="project directory (default: the current one)",
        )

    @staticmethod
    def cache(args: argparse.Namespace, *, fallback: bool = True) -> Cache:
        """The project's own cache, as `--projectdir` names it; a project with no `gnb.toml`,
        or one whose `gnb.toml` names no `cache`, has none: nothing is guessed."""
        root = Path(args.projectdir)
        if not (root / tomlparse.GNB_TOML).is_file():
            raise GnbError(
                f"{root} has no {tomlparse.GNB_TOML}; pass -b DIR to name the project"
            )
        cache = Cache(tomlparse.load_project(root).cache_root())
        global_cache = (Path.home() / ".gnb").resolve()
        overlaps = (
            cache.root == global_cache
            or cache.root.is_relative_to(global_cache)
            or global_cache.is_relative_to(cache.root)
        )
        if overlaps:
            raise GnbError(
                f"{root / tomlparse.GNB_TOML}: cache {cache.root} overlaps the global "
                f"cache {global_cache}; `gnb package` acts on a project cache only. Name "
                'one with cache = ".gnb" to keep the package cache beside the project'
            )
        return Cache.with_fallback(cache.root) if fallback else cache


class PackageListCommand(_PackageAction):
    name = "list"
    help = "list cached packages and versions"
    pkgname_nargs = "?"

    def run(self, args: argparse.Namespace) -> None:
        cache = self.cache(args, fallback=False)
        names = [d.name for d in Cache.subdirectories(cache.packages_dir)]
        if args.pkgname:
            if args.pkgname not in names:
                raise GnbError(f"package {args.pkgname!r} not found in {cache.packages_dir}")
            names = [args.pkgname]
        if not names:
            log.result(f"no packages cached under {cache.root}")
        for name in names:
            versions = Cache.subdirectories(cache.package_root(name))
            for directory in versions:
                marker = sources.read_marker(directory)
                if marker is None:
                    log.result(f"{name} {directory.name}: no marker (incomplete?)")
                    continue
                line = f"{name} {marker.get('version', directory.name)}"
                if args.verbose:
                    line += f"  url={marker.get('url', '?')} hash={marker.get('hash', '?')}"
                log.result(line)
            if not versions:
                log.result(f"{name}: no versions")


class PackageFetchCommand(_PackageAction):
    name = "fetch"
    help = "fetch a package source into the cache"

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        super().add_args(parser)
        parser.add_argument(
            "version", nargs="?", default="",
            help="version constraint (default: the recipe's default pin, else newest)"
        )
        parser.add_argument(
            "--repos", action="append", default=[], metavar="DIR_OR_URL",
            help="recipe repository, repeatable and searched in order (required)",
        )
        parser.add_argument(
            "-p", "--profile", type=Path,
            help="profile whose target picks a library package's platform "
            "(default: this host)",
        )
        add_download_args(parser)

    def run(self, args: argparse.Namespace) -> None:
        if not args.repos:
            raise GnbError("no recipe repositories given; pass --repos DIR_OR_URL")
        cache, settings = self.cache(args), read_download_settings(args)
        target = tomlparse.load_profile(args.profile).target
        version, path = recipes.fetch_package(
            args.pkgname, args.version, args.repos, Path(args.projectdir), cache, settings,
            target,
        )
        log.result(f"{args.pkgname} {version} -> {path}")


class _PackageDelete(_PackageAction):
    """Deletes cached versions of one package: name one version, or pass --all."""

    what = ""  # past tense, for the summary line

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        super().add_args(parser)
        parser.add_argument(
            "version", nargs="?", help="exact version to delete, as shown by `package list`"
        )
        parser.add_argument("--all", action="store_true", help="delete every version")

    def root(self, cache: Cache, name: str) -> Path:
        raise NotImplementedError

    def run(self, args: argparse.Namespace) -> None:
        root = self.root(self.cache(args, fallback=False), args.pkgname)
        targets = Cache.delete_versions(root, args.pkgname, args.version, args.all, self.name)
        if args.verbose:
            for directory in targets:
                log.result(f"removed {directory}")
        log.result(f"{self.what} {args.pkgname}: {len(targets)} version(s) from {root}")


class PackageCleanCommand(_PackageDelete):
    name = "clean"
    help = "delete extracted package sources (keeps downloads)"
    what = "cleaned"

    def root(self, cache: Cache, name: str) -> Path:
        return cache.package_root(name)


class PackageRemoveCommand(_PackageDelete):
    name = "remove"
    help = "delete downloaded archives (keeps extracted sources)"
    what = "removed"

    def root(self, cache: Cache, name: str) -> Path:
        return cache.download_root(name)


class PackageCommand(Command):
    name = "package"
    alias = "p"
    help = "manage the package cache"
    subcommands = (
        PackageListCommand(), PackageFetchCommand(), PackageCleanCommand(),
        PackageRemoveCommand(),
    )
