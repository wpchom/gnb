"""Locate the files gnb ships: GN templates, `runner.py`, the CMake module, profiles and
toolchains.

In a source or pip install they live beside the package. In a frozen single-file binary
(PyInstaller) they sit in a per-run temporary directory, but their paths are written into
`.gn`, generated `BUILD.gn`, `CMakeCache.txt` and `build.json` (whose inputs are
fingerprinted) and must stay valid across runs: they are copied once into a content-addressed
directory under `$XDG_CACHE_HOME/gnb/resources` (default `~/.cache/gnb/resources`; on Windows
`%LOCALAPPDATA%/gnb/cache/resources`).
"""

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import GnbError, utils

# package-relative paths of the files external tools read or execute
RESOURCES = (
    "backends/cmake/gnb_cps.cmake",
    "backends/gn/templates",
    "backends/runner.py",
    "backends/filelock.py",
    "profiles/none.toml",
    "toolchains",
)
MIN_PYTHON = (3, 11)


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def root() -> Path:
    """The directory holding the bundled resources, laid out like the `gnbuild` package."""
    if not frozen():
        return Path(__file__).resolve().parent
    return _extracted()


def templates() -> Path:
    return root() / "backends" / "gn" / "templates"


def styles() -> Path:
    return templates() / "styles"


def runner() -> Path:
    return root() / "backends" / "runner.py"


def cmake_module() -> Path:
    return root() / "backends" / "cmake" / "gnb_cps.cmake"


def bundled_profile() -> Path:
    return root() / "profiles" / "none.toml"


def builtin_toolchains() -> Path:
    return root() / "toolchains"


def script_executable() -> str:
    """The Python GN runs scripts with: this interpreter, or `python3` when frozen."""
    if not frozen():
        return sys.executable
    return _find_python()


def _find_python() -> str:
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found and _is_supported(found):
            return found
    raise GnbError(
        f"a frozen gnb runs GN scripts with python3 >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]} "
        "from PATH; install it or use an install of gnb with Python"
    )


def _is_supported(python: str) -> bool:
    try:
        result = subprocess.run(
            [python, "-c", f"import sys; raise SystemExit(sys.version_info < {MIN_PYTHON!r})"],
            capture_output=True,
        )
    except OSError:
        return False
    return result.returncode == 0


def _remove(path: Path) -> None:
    try:
        utils.remove_tree(path) if path.exists() else None
    except OSError:
        pass


def _source() -> Path:
    """Where the frozen binary unpacked the bundled files."""
    base = getattr(sys, "_MEIPASS", None)
    if base is None:
        return Path(__file__).resolve().parent
    return Path(base) / "gnbuild"


def _extracted() -> Path:
    source = _source()
    fingerprint = _fingerprint(source)
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        cache = base / "gnb" / "cache"
    else:
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "gnb"
    target = cache / "resources" / fingerprint
    if (target / ".complete").is_file():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{fingerprint}-", dir=target.parent))
    try:
        try:
            for relative in RESOURCES:
                source_item = source / relative
                destination = temporary / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                if source_item.is_dir():
                    shutil.copytree(source_item, destination)
                else:
                    shutil.copy2(source_item, destination)
        except OSError as error:
            raise GnbError(
                f"bundled resource {relative} is missing or unreadable: {error}"
            ) from error
        os.chmod(temporary, 0o755)
        (temporary / ".complete").write_text(fingerprint + "\n", encoding="utf-8")
        os.chmod(temporary / ".complete", 0o644)
        # Windows renames a directory over another directory only when the target is gone
        # or empty; the rename below still replaces a missing target atomically.
        for _ in range(2):
            try:
                os.rename(temporary, target)
                temporary = None
                break
            except OSError as error:
                if (target / ".complete").is_file():
                    break  # another process published the same resources
                if target.exists() and not target.is_dir():
                    raise GnbError(
                        f"cannot publish bundled resources to {target}: {error}"
                    ) from error
                if target.exists():
                    # a partial directory left by an interrupted run (or Windows, which
                    # cannot rename over a directory): drop it and retry once
                    _remove(target)
                    continue
                raise GnbError(
                    f"cannot publish bundled resources to {target}: {error}"
                ) from error
        else:
            raise GnbError(f"cannot publish bundled resources to {target}")
    finally:
        if temporary is not None and temporary.exists():
            _remove(temporary)
    return target


def _fingerprint(source: Path) -> str:
    """A short hash over the bundled resource paths and contents."""
    digest = hashlib.sha256()
    relative = ""
    try:
        for relative in RESOURCES:
            item = source / relative
            paths = sorted(item.rglob("*")) if item.is_dir() else [item]
            for path in paths:
                if not path.is_file():
                    continue
                digest.update(path.relative_to(source).as_posix().encode("utf-8"))
                digest.update(b"\0")
                digest.update(path.read_bytes())
                digest.update(b"\0")
    except OSError as error:
        raise GnbError(
            f"bundled resource {relative} is missing or unreadable: {error}"
        ) from error
    return digest.hexdigest()[:16]
