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
        parser.add_argument("outdir", type=Path, help="configured output directory")

    def run(self, args: argparse.Namespace) -> None:
        OutputDir(Plan.load(args.outdir)).clean()
        log.info(f"{log.tag('clean')} {args.outdir.resolve()}")
