"""Package cache commands: list, fetch, clean and remove."""

import argparse
from pathlib import Path

from .. import GnbError, log
from ..package import sources
from ..package.cache import Cache
from ..plan import recipes, tomlparse
from . import Command, add_download_args, read_download_settings


class _PackageAction(Command):
    """A cache action on the cache the `gnb.toml` in the current directory names (`cache`,
    a path relative to it; `~/.gnb` when it says nothing); pkgname names the package.

    An action reads and writes the one cache it selects: `list`, `clean` and `remove`
    show or delete what is there, never what the fallback holds."""

    pkgname_nargs: str | None = None

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("pkgname", nargs=self.pkgname_nargs, help="package name")

    @staticmethod
    def cache(args: argparse.Namespace, *, fallback: bool = True) -> Cache:
        """The cache an action works on, as the gnb.toml in the current directory names it.
        `fetch` reads `~/.gnb` as its fallback, as a build does; `list`, `clean` and
        `remove` never look at it."""
        root = tomlparse.load_project(Path.cwd()).cache_root()
        return Cache.with_fallback(root) if fallback else Cache(root)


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
            "version", nargs="?", default="", help="version constraint (default: newest)"
        )
        parser.add_argument(
            "--repos", action="append", default=[], metavar="DIR_OR_URL",
            help="recipe repository, repeatable and searched in order (required)",
        )
        add_download_args(parser)

    def run(self, args: argparse.Namespace) -> None:
        if not args.repos:
            raise GnbError("no recipe repositories given; pass --repos DIR_OR_URL")
        cache, settings = self.cache(args), read_download_settings(args)
        version, path = recipes.fetch_package(
            args.pkgname, args.version, args.repos, Path.cwd(), cache, settings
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
