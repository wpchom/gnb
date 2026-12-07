"""Build a configured output directory."""

import argparse
from pathlib import Path

from ..backends.project import OutputDir
from ..plan import Plan
from . import Command


class BuildCommand(Command):
    name = "build"
    alias = "b"
    help = "build a configured output directory"

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("outdir", type=Path, help="configured output directory")
        parser.add_argument(
            "-j", "--jobs", type=int, default=None, metavar="N",
            help="parallel jobs (default: ninja's own)",
        )
        parser.add_argument(
            "-c", "--clean", action="store_true",
            help="clean, plan again from the arguments `gnb config` recorded, and reconfigure",
        )

    def run(self, args: argparse.Namespace) -> None:
        plan = Plan.load(args.outdir)
        if not args.clean:
            plan.check_inputs()
            OutputDir(plan).build(args.jobs)
            return
        old = OutputDir(plan)
        old.check_configured()
        # what the replaced plan configured each package with, to unset what it dropped
        previous = {
            name: node.options for name, node in plan.packages.items() if not node.is_project
        }
        plan = plan.replan()  # before the clean: an invalid input must not cost a build
        old.clean()
        plan.write()
        OutputDir(plan).write_package_info()  # what GN asks about the packages, now
        if plan.fetch_sources():  # a source was found in the other cache: the plan and
            plan.write()  # what GN reads record where
            OutputDir(plan).write_package_info()
        output = OutputDir(plan, previous)
        output.configure()
        output.build(args.jobs)
