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


# GN labels become ninja rule names unchanged: whitespace or punctuation in an absolute
# label path would make the generated ninja file unparseable.
_LABEL_UNSAFE = set('#$%&;()[]{}!@,`\'<>|^:')


def _label_safe(path: Path) -> bool:
    text = path.as_posix()
    if os.name == "nt" and len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        text = text[2:]  # the drive colon is part of GN's absolute-label syntax
    return not any(char.isspace() or char in _LABEL_UNSAFE for char in text)


def _short_path(path: Path) -> Path:
    """Windows' 8.3 path when available: the account and temp directories often hold spaces."""
    if os.name != "nt":
        return path
    try:
        import ctypes

        buffer = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    except (AttributeError, OSError):
        return path
    return Path(buffer.value) if length and length < len(buffer) else path


def _alias_base() -> Path:
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        home = Path(local) if local else Path.home() / "AppData" / "Local"
        roots = [
            (home, "gnb/cache/links"),
            (Path(tempfile.gettempdir()), "gnb/links"),
        ]
    else:
        cache = os.environ.get("XDG_CACHE_HOME")
        home = Path(cache) if cache else Path.home() / ".cache"
        uid = os.getuid() if hasattr(os, "getuid") else "user"
        roots = [
            (home, "gnb/links"),
            (Path(tempfile.gettempdir()) / f"gnb-links-{uid}", "links"),
        ]
    for root, suffix in roots:
        candidate = _short_path(root) / suffix
        if not candidate.is_absolute():
            candidate = Path(os.path.abspath(candidate))
        if not _label_safe(candidate):
            continue
        try:
            candidate.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        return candidate
    raise GnbError("no directory without GN-unsafe characters for a label alias; set XDG_CACHE_HOME")


def gn_label_path(path: Path) -> Path:
    """A directory path safe to use in a GN label: `path` itself when safe, else a stable
    symlink (junction on Windows) under a cache directory whose path is safe.

    GN turns an absolute label path into a ninja rule name without escaping it; a space or
    GN punctuation in the output directory or bundled resources path would otherwise break
    the generated ninja file."""
    target = Path(path).resolve()
    if _label_safe(target):
        return target
    Path(target).mkdir(parents=True, exist_ok=True)
    base = _alias_base()
    digest = hashlib.sha256(target.as_posix().encode("utf-8")).hexdigest()[:16]
    link = base / digest
    try:
        if os.path.samefile(link, target):
            return link
    except OSError:
        pass
    if link.is_symlink() or link.is_file():
        try:
            link.unlink()
        except OSError as error:
            raise GnbError(f"cannot replace GN label alias {link}: {error}") from error
    elif link.exists():
        try:
            link.rmdir()
        except OSError as error:
            raise GnbError(f"cannot replace GN label alias {link}: {error}") from error
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError as error:
        if os.name != "nt":
            try:
                if os.path.samefile(link, target):
                    return link
            except OSError:
                pass
            raise GnbError(f"cannot create GN label alias {link} -> {target}: {error}") from error
        try:
            made = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True, text=True,
            )
        except OSError as failure:
            raise GnbError(f"cannot create GN label alias {link} -> {target}: {failure}") from failure
        if made.returncode:
            detail = made.stderr.strip() or made.stdout.strip()
            raise GnbError(f"cannot create GN label alias {link} -> {target}: {detail}")
    try:
        if not os.path.samefile(link, target):
            raise GnbError(f"GN label alias {link} does not point to {target}")
    except OSError as error:
        raise GnbError(f"cannot verify GN label alias {link} -> {target}: {error}") from error
    return link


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


def file_lock(path: Path):
    """Exclusive lock on `path`; see `backends.filelock.file_lock` (imported here lazily so
    the module can also be used by the standalone runner without the `gnbuild` package)."""
    from .backends.filelock import file_lock as lock

    return lock(path)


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
            # stderr is not a real file (e.g. captured by a test): capture the child's
            # output and forward it to our stderr, so stdout stays ours
            options["stdout"] = options["stderr"] = subprocess.PIPE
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
    if stream and stdout is not None:
        for text in (stdout, stderr):
            if text:
                log.stream().write(text)
    if process.returncode:
        detail = (
            "" if stream else (stderr or "").strip() or (stdout or "").strip()
        ) or f"exit status {process.returncode}"
        raise GnbError(f"{where}: {Path(command[0]).name} failed: {detail}")
    return "" if stream else stdout.strip()


def dependency_order(names, edges) -> list:
    """`names` in dependency-first order, following `edges(name)`; an explicit stack, so a
    deep chain does not hit the interpreter's recursion limit. Raises ValueError with the
    cycle chain when a cycle exists."""
    order, complete = [], set()
    for start in names:
        if start in complete:
            continue
        active, stack = [start], [(start, iter(edges(start)))]
        while stack:
            name, children = stack[-1]
            for child in children:
                if child in active:
                    chain = " -> ".join([*active[active.index(child):], child])
                    raise ValueError(chain)
                if child in complete:
                    continue
                active.append(child)
                stack.append((child, iter(edges(child))))
                break
            else:
                stack.pop()
                active.pop()
                complete.add(name)
                order.append(name)
    return order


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
