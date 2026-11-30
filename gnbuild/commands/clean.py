"""Clean a configured output directory."""

import argparse
from pathlib import Path

from .. import log
from ..backends.project import OutputDir
from ..plan import Plan
from . import Command


class CleanCommand(Command):
    name = "clean"
    alias = "c"
    help = "remove build products of a configured output directory"

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("out", type=Path, help="configured output directory")
        parser.add_argument("-v", "--verbose", action="store_true", help="show commands")

    def run(self, args: argparse.Namespace) -> None:
        OutputDir(Plan.load(args.out)).clean()
        log.info(f"{log.tag('clean')} {args.out.resolve()}")
