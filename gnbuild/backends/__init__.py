"""Build backends: how each kind of package gets built and exposed to the GN project build.

The project itself is always built by GN. A package is built by the backend named by its
entry file (`BUILD.gn`: gn, `CMakeLists.txt`: cmake, `meson.build`: meson); a prebuilt
`kind = "library"` package names no entry and is rendered from its recipe. Every backend
answers the same questions, whatever it builds with:

    introspect     what a consumer needs to know about the package (its interface)
    registration   the `BUILD.gn` that makes the package a dependency of GN targets
    refresh        bring that registration up to date after the package's inputs changed
    build          build the package ahead of the project's own ninja
    clean          remove what building the package produced

Backends are created per plan by `OutputDir` (see `project.py`), never directly.
"""

from abc import ABC, abstractmethod
from pathlib import Path

from .. import GnbError, utils
from ..plan import Plan
from ..plan.nodes import PackageNode
from . import interface


def require_tool(name: str) -> str:
    """The path of the executable `name`, or a GnbError telling the user to install it."""
    found = utils.find_tool(name)
    if not found:
        raise GnbError(f"{name} not found on PATH; install it to build this project")
    return found


def run_ninja(command: list[str], where: str) -> None:
    """Run a ninja build. Without `-v` its output is captured, so a failure is reported from
    the first `FAILED:` line on instead of with every progress line before it."""
    try:
        utils.run_command(command, where)
    except GnbError as error:
        text = str(error)
        start = text.find("FAILED:")
        if start < 0:
            raise
        raise GnbError(f"{where}: ninja failed:\n{text[start:]}") from error


class BuildBackend(ABC):
    name = ""

    def __init__(self, plan: Plan):
        self.plan = plan
        self.outdir = Path(plan.project.builddir)

    def package_dir(self, name: str) -> Path:
        """`<out>/packages/<name>`: where the package is registered with the GN build."""
        return self.outdir / "packages" / name

    @property
    def launcher(self) -> str:
        """The compiler launcher (ccache and the like) as an executable path, or ""."""
        command = self.plan.profile.launcher
        return (utils.find_tool(command) or command) if command else ""

    @abstractmethod
    def configure(self, name: str, node: PackageNode) -> None:
        raise NotImplementedError

    @abstractmethod
    def render_registration(self, name: str, node: PackageNode) -> str:
        raise NotImplementedError

    def render_interface_registration(self, name: str, node: PackageNode) -> str:
        """The interface-only registration a package's own `gn gen` imports (no actions)."""
        return self.render_registration(name, node)

    @abstractmethod
    def introspect(self, name: str, node: PackageNode) -> interface.Interface:
        """What a consumer needs to know about the package (asked of its build system,
        cached by the backends that build it)."""
        raise NotImplementedError

    def refresh(self, name: str, node: PackageNode) -> None:
        """Regenerate whatever `render_registration` reads; the default has nothing to
        regenerate."""

    def build(self, name: str, node: PackageNode, jobs: list[str]) -> None:
        """Build the package ahead of the GN build, with its output shown live.

        `jobs` are the ninja arguments limiting parallelism. The default has nothing to
        build ahead: GN packages are part of the GN build itself."""

    def clean(self, name: str, node: PackageNode) -> None:
        """Remove build products; the default has none of its own."""
