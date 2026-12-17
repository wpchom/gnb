"""Small helpers shared across subpackages: files, hashing, URLs, tools, processes, templates."""

import hashlib
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

from . import GnbError, log

# package/project names and launcher commands: lowercase, digits, _ . -; start alphanumeric
PACKAGE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")


def remove_tree(path: Path) -> None:
    """Remove a directory tree; on Windows clear read-only files first (git objects and
    archive members can carry the attribute, and `shutil.rmtree` cannot delete them)."""
    if os.name != "nt":
        shutil.rmtree(path)
        return

    def clear(function, name, _):
        os.chmod(name, stat.S_IWRITE)
        function(name)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=clear)
    else:
        shutil.rmtree(path, onerror=clear)


def posix(path: object) -> str:
    """A path as text with `/` separators: what GN requires, and every tool accepts."""
    text = str(path)
    return Path(text).as_posix() if text else ""


def ensure_ignored_dir(directory: Path) -> None:
    """Create the directory with a `*` .gitignore unless one already exists."""
    directory.mkdir(parents=True, exist_ok=True)
    ignore = directory / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n")


def atomic_write(path: Path, text: str) -> None:
    """Replace `path` with `text` through a synced 0600 temporary file in its directory."""
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def sha256_of_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_tool(name: str) -> str | None:
    """The path of executable `name` on PATH, or None; the caller decides if it is required."""
    return shutil.which(name)


def parse_url(value: str, where: str) -> urllib.parse.SplitResult:
    """urlsplit that also rejects malformed hosts and ports."""
    try:
        parsed = urllib.parse.urlsplit(value)
        parsed.hostname
        parsed.port
        return parsed
    except ValueError as error:
        raise GnbError(f"{where}: invalid URL {value!r}: {error}") from error


def _stop_child(process: subprocess.Popen) -> None:
    """After Ctrl+C let the child shut down itself, so that it can stop its own children.

    A terminal's SIGINT reaches it as well and it exits within the grace period; a SIGINT
    sent to gnb alone is passed on. A child that ignores it is killed."""
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        # Windows cannot deliver SIGINT to another process; terminate it.
        if os.name == "nt":
            process.kill()
            return
        process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()


def run_command(
    command: list[str], where: str, *, env: dict | None = None, stream: bool | None = None
) -> str:
    """Run a command and return stripped stdout; failures become GnbError.

    With `stream` the command's output is shown live on our stderr (stdout stays ours:
    it carries results) instead of being captured, and "" is returned. The default follows
    `-v`; pass False to always capture, for a command whose output is the result.
    """
    log.debug("$ " + shlex.join(command))
    if stream is None:
        stream = log.is_verbose()
    options = {"env": env, "text": True, "encoding": "utf-8", "errors": "replace"}
    if stream:
        try:
            options["stdout"] = sys.stderr.fileno()
        except (AttributeError, OSError, ValueError):
            pass  # stderr is not a real file (e.g. captured by a test): inherit stdout
    else:
        options["stdout"] = options["stderr"] = subprocess.PIPE
    try:
        with subprocess.Popen(command, **options) as process:
            try:
                stdout, stderr = process.communicate()
            except KeyboardInterrupt:
                _stop_child(process)
                raise
    except OSError as error:
        raise GnbError(f"{where}: cannot run {command[0]}: {error}") from error
    if process.returncode:
        detail = (
            "" if stream else (stderr or "").strip() or (stdout or "").strip()
        ) or f"exit status {process.returncode}"
        raise GnbError(f"{where}: {Path(command[0]).name} failed: {detail}")
    return "" if stream else stdout.strip()


def map_strings(value, change):
    """Copy a JSON value, replacing every string in it with `change(string)`."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [map_strings(item, change) for item in value]
    if isinstance(value, dict):
        return {key: map_strings(item, change) for key, item in value.items()}
    return value


def expand_variables(value, values: dict[str, str]):
    """:func:`map_strings` that substitutes only known ${key} variables."""
    return map_strings(
        value, lambda text: re.sub(r"\$\{([^{}]+)\}", lambda m: values.get(m[1], m[0]), text)
    )
