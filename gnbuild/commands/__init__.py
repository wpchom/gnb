"""CLI subcommand base class; instances are injected into the gnb entry point."""

import argparse
import os

from .. import GnbError
from ..package.download import DEFAULT_JOBS, DownloadSettings


class Command:
    """One CLI command: declares its arguments and runs them.

    Commands with `subcommands` become a group. Every command not overriding
    `run` is reserved and fails with a user-visible error.
    """

    name: str
    alias: str | None = None
    help: str = ""
    subcommands: tuple["Command", ...] = ()

    def add_args(self, parser: argparse.ArgumentParser) -> None:
        """Declare this command's arguments."""

    def run(self, args: argparse.Namespace) -> None:
        raise GnbError(f"{self.path} is reserved: not implemented")

    def register(self, parent, path: str = "") -> None:
        self.path = f"{path} {self.name}".strip()
        parser = parent.add_parser(
            self.name, aliases=[self.alias] if self.alias else [], help=self.help
        )
        parser.set_defaults(run=self.run)
        # every command declares it, a group and its children alike: SUPPRESS keeps the
        # value given before the subcommand from being overwritten by the child's default
        parser.add_argument(
            "-v", "--verbose", action="store_true", default=argparse.SUPPRESS,
            help="show details",
        )
        self.add_args(parser)
        if self.subcommands:
            children = parser.add_subparsers(dest=f"{self.name}_command", required=True)
            for child in self.subcommands:
                child.register(children, self.path)


def add_download_args(parser: argparse.ArgumentParser) -> None:
    """The download arguments shared by commands that fetch package sources."""
    parser.add_argument(
        "-x", "--proxy", default=os.environ.get("GNB_URL_PROXY"),
        help="download proxy URL (default: $GNB_URL_PROXY)",
    )
    parser.add_argument(
        "-j", "--jobs", type=int, default=DEFAULT_JOBS, metavar="N",
        help=f"parallel connections per download, for aria2c and axel (default: {DEFAULT_JOBS})",
    )


def read_download_settings(args: argparse.Namespace) -> DownloadSettings:
    return DownloadSettings(args.proxy, args.jobs)
