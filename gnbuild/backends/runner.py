"""Run a package's own ninja build for a GN action and report what it read.

GN executes this file as a standalone script (it imports nothing from gnbuild):

    runner.py --depfile F --output O --dir D [--targets T...] [--link SRC DST]... -- COMMAND...

COMMAND is the package's build command (normally `ninja -C D T...`). Its output is shown only
when it fails: `gnb build` has already built the package with output shown live, so on
success there is nothing to say. Then a depfile `O: <inputs>` is written for the outer ninja.
It lists every source and header the nested build read, plus its own manifest, so the outer
build reruns this action exactly when the nested build would have something to do. A
dependency on a nested build that is declared by hand would go stale silently; this one
cannot.
"""

import argparse
import contextlib
import os
import shutil
import subprocess
import sys
import time

sys.dont_write_bytecode = True


def read_inputs(ninja: str, build_dir: str, targets: list[str]) -> set[str]:
    """Absolute paths of the files outside `build_dir` that `targets` were built from."""
    found: set[str] = set()
    listings = [
        [ninja, "-C", build_dir, "-t", "inputs", "-0", "-E", *targets],
        [ninja, "-C", build_dir, "-t", "deps"],
    ]
    for command in listings:
        result = subprocess.run(command, capture_output=True, text=True, errors="replace")
        if result.returncode:
            continue
        if "inputs" in command:
            found.update(result.stdout.split("\0"))
        else:  # `-t deps` prints "target: #deps N ..." then four-space indented paths
            found.update(
                line[4:] for line in result.stdout.splitlines() if line.startswith("    ")
            )
    root = os.path.abspath(build_dir)
    paths = set()
    for item in found:
        if not item:
            continue
        path = os.path.normpath(os.path.join(root, item))
        inside = path == root or path.startswith(root + os.sep)
        if not inside and os.path.exists(path):
            paths.add(path)
    manifest = os.path.join(root, "build.ninja")
    if os.path.exists(manifest):
        paths.add(manifest)
    return paths


def escape(path: str) -> str:
    """A path as one depfile token (Makefile syntax: backslash-escaped spaces)."""
    return path.replace("\\", "\\\\").replace(" ", "\\ ").replace("#", "\\#").replace("$", "$$")


@contextlib.contextmanager
def build_lock(directory: str):
    """Serialize nested ninja runs for one package build directory."""
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, ".gnb.lock")
    with open(path, "a+b") as handle:
        if os.name == "nt":
            import msvcrt

            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--depfile", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--dir", required=True)
    parser.add_argument("--targets", nargs="*", default=[])
    parser.add_argument("--link", nargs=2, action="append", default=[],
                        metavar=("SOURCE", "DESTINATION"))
    parser.add_argument("--ninja", default="ninja")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no build command given")
    with build_lock(args.dir):
        build = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
        )
        if build.returncode:
            sys.stderr.write(build.stdout)
            return 1
        for source, destination in args.link:
            # The registration of a package is imported into every dependent package's build
            # graph, where the outputs sit under that package's build directory; the files are
            # built once, and reach the importing graph here.
            destination = os.path.abspath(destination)
            if os.path.abspath(source) == destination:
                continue
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            if os.path.exists(destination):
                os.unlink(destination)
            try:
                os.link(source, destination)
            except OSError:  # another filesystem: a copy
                shutil.copyfile(source, destination)
        paths = sorted(read_inputs(args.ninja, args.dir, args.targets))
        os.makedirs(os.path.dirname(os.path.abspath(args.depfile)), exist_ok=True)
        with open(args.depfile, "w", encoding="utf-8") as stream:
            stream.write(f"{escape(args.output)}: {' '.join(escape(path) for path in paths)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
