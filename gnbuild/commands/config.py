"""Configuration command: parse inputs and publish the build plan."""

import argparse
import tomllib
from pathlib import Path

from .. import GnbError, log
from ..backends.project import OutputDir
from ..package.cache import Cache
from ..plan import Plan
from . import Command, add_download_args, read_download_settings


def _setting(text: str) -> tuple[str, object]:
    key, separator, value = text.partition("=")
    if not separator or not key:
        raise argparse.ArgumentTypeError("expected KEY=TOML_VALUE")
    try:
        return key, tomllib.loads(f"value = {value}")["value"]
    except (tomllib.TOMLDecodeError, KeyError) as error:
        raise argparse.ArgumentTypeError(f"invalid TOML value in {text!r}: {error}") from error


def _describe(plan: Plan) -> None:
    profile, project = plan.profile, plan.project
    log.debug(f"profile  {profile.name} ({profile.path}) toolchain={profile.toolchain.name}")
    log.debug(f"project  {project.name or '(unnamed)'} {project.version} root={project.root}")
    for name in plan.order:  # the project itself is the last: its configs/options show here too
        package = plan.packages[name]
        # a plan report, not a result: stdout carries what a script captures, and -v
        # must not change that
        log.debug(
            f"package  {name}@{package.version} kind={package.kind} "
            f"backend={package.backend()} deps={package.deps}"
        )
        if package.license:
            log.debug(f"  license: {package.license}")
        log.debug(f"  source: {package.root}")
        log.debug(f"  configs: {package.configs}")
        log.debug(f"  options: {package.options}")


class ConfigCommand(Command):
    name = "config"
    alias = "f"
    help = "plan the build, fetch package sources and configure the output directory"

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("outdir", type=Path, help="output directory for build.json")
        parser.add_argument(
            "-b", "--projectdir", type=Path, default=Path.cwd(), help="project directory"
        )
        parser.add_argument(
            "-p", "--profile", type=Path,
            help="profile TOML file (default: bundled none.toml)",
        )
        parser.add_argument(
            "--configs", type=_setting, action="append", default=[], metavar="KEY=TOML",
            help="project-only compile config override",
        )
        parser.add_argument(
            "--options", type=_setting, action="append", default=[], metavar="KEY=TOML",
            help="project-only option override",
        )
        parser.add_argument(
            "-g", "--global", dest="global_cache", action="store_true",
            help="use the global package cache ~/.gnb instead of ./.gnb",
        )
        parser.add_argument(
            "--skip", action="store_true",
            help="only make the plan: skip fetching package sources and configuring the build",
        )
        add_download_args(parser)

    def run(self, args: argparse.Namespace) -> None:
        settings, cache = read_download_settings(args), Cache.default_root(args.global_cache)
        plan = Plan.create(
            args.projectdir, args.outdir, args.profile,
            configs=dict(args.configs), options=dict(args.options), cache=cache,
            directories=Plan.fetch_repos(args.projectdir, cache, settings), settings=settings,
        )
        # read before the write below replaces it: what the plan this one replaces
        # configured each package with
        output = OutputDir(plan, _previous_options(args.outdir))
        path = plan.write()
        # the files GN reads follow from the plan alone, so they are written here,
        # before the sources are fetched — `--skip` and a failed configure both leave
        # GN a complete picture of the plan
        output.write_package_info()
        log.result(f"[plan] {path} profile={plan.profile.name} packages={len(plan.packages)}")
        if not args.skip:
            plan.fetch_sources()
            output.configure()
        if args.verbose:
            _describe(plan)


def _previous_options(outdir: str) -> dict[str, dict] | None:
    """The per-package options of the plan already in `outdir`, if one is there."""
    try:
        plan = Plan.load(outdir)
    except GnbError:
        return None
    return {name: node.options for name, node in plan.packages.items() if not node.is_project}
