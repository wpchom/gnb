"""Standalone build tool: CLI entry, version and the shared error type."""

import argparse
import sys
from collections.abc import Sequence

# Never leave __pycache__ directories behind (the ./gnb.py launcher also sets this before
# importing this package, whose own bytecode would otherwise be written first).
sys.dont_write_bytecode = True

from . import log  # noqa: E402

__version__ = "0.1.10"


class GnbError(Exception):
    """A user-visible failure in the standalone build tool."""


def builtin_commands() -> tuple:
    """The built-in commands; imported lazily because they import GnbError from here."""
    from .commands.build import BuildCommand
    from .commands.clean import CleanCommand
    from .commands.config import ConfigCommand
    from .commands.package import PackageCommand

    return ConfigCommand(), BuildCommand(), CleanCommand(), PackageCommand()


def main(argv: list[str] | None = None, commands: Sequence | None = None) -> int:
    """Register the injected commands (default: builtin_commands()) and run one."""
    if commands is None:
        commands = builtin_commands()
    parser = argparse.ArgumentParser(
        prog="gnb", description="Package build tool based on GN and Ninja",
        epilog="Results go to stdout, progress and errors to stderr: "
               "`gnb build out > log 2>&1` keeps both in one file.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in commands:
        command.register(subparsers)
    args = parser.parse_args(argv)
    # `-v` is declared with SUPPRESS so that a value given before a subcommand survives it;
    # a command line without one has no attribute at all
    if not hasattr(args, "verbose"):
        args.verbose = False
    log.configure(args.verbose)
    try:
        args.run(args)
    except GnbError as error:
        log.error(error)
        return 2
    except KeyboardInterrupt:
        log.error("interrupted")
        return 130  # the shell's status for SIGINT
    except BrokenPipeError:
        # a reader (`head`, `grep -q`) closed the pipe: stop quietly with a failure status
        return 2
    return 0
