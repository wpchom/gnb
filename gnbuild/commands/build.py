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
        parser.add_argument("out", type=Path, help="configured output directory")
        parser.add_argument(
            "-j", "--jobs", type=int, default=None, metavar="N",
            help="parallel jobs (default: ninja's own)",
        )
        parser.add_argument(
            "-c", "--clean", action="store_true",
            help="clean, plan again from the arguments `gnb config` recorded, and reconfigure",
        )
        parser.add_argument("-v", "--verbose", action="store_true", help="show commands")

    def run(self, args: argparse.Namespace) -> None:
        plan = Plan.load(args.out)
        if not args.clean:
            plan.check_inputs()
            OutputDir(plan).build(args.jobs)
            return
        old = OutputDir(plan)
        old.check_configured()
        plan = plan.replan()  # before the clean: an invalid input must not cost a build
        old.clean()
        plan.write()
        plan.fetch_sources()
        output = OutputDir(plan)
        output.configure()
        output.build(args.jobs)
