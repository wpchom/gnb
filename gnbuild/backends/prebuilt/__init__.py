"""Prebuilt libraries: a package that ships headers and library files, built by no one here.

A vendor SDK or a binary release has nothing to build, but a consumer still needs its
interface: `gnb config` roots a `gn gen` at the package's registration directory — where it
has written the recipe's `BUILD.gn` with its variables replaced — and reads back what `gn
desc` says using the libraries takes, the same way the gn backend reads a package with a
`BUILD.gn` entry. The answers become the package's `.cps`, so a package that depends on this
one consumes it like any other.

    # <recipe dir>/BUILD.gn
    config("vendor_public") {
      include_dirs = [ "${srcdir}/include" ]
      defines = [ "VENDOR_STATIC" ]
      libs = [ "${srcdir}/lib/libvendor.a" ]
    }

    group("vendor") {
      public_configs = [ ":vendor_public" ]
    }

    group("default") {
      public_deps = [ ":vendor" ]
    }

`${srcdir}`, `${pkgdir}`, `${version}` and `${project_dir}` are replaced when the file is
written; everything else is GN's own, so a package of several libraries, of a library and the
ones it needs, or of per-platform files says so in the shape it wants (`target_os` and
`target_cpu` are the build's, not the host's). The recipe keeps `url`, `hash` and `platform`
and names no `exports`: the `default` group's `public_deps` say what the package exports.

Two things a `BUILD.gn` must keep in mind: a `libs` list is assigned (`libs = []`) before it is
extended inside an `if` (GN does not report an unset variable, it just links nothing), and a
`${...}` other than the four above is refused at `gnb config` rather than left to GN.
"""

import json
from pathlib import Path

from ... import GnbError, utils
from ...plan.nodes import PackageNode
from ..external import ExternalBackend
from ..gn import GN_IDE_JSON, GNBackend, PACKAGE_DOTFILE
from ..interface import DEFAULT_TARGET, Interface, safe_name

BUILD_FILE = "BUILD.gn"
# what a package's BUILD.gn may name of the plan
VARIABLES = ("srcdir", "pkgdir", "version", "project_dir")


class PrebuiltBackend(ExternalBackend):
    name = "prebuilt"

    def __init__(self, plan) -> None:
        super().__init__(plan)
        # the gn machinery this backend borrows: `gen`/`desc` of a rooted BUILD.gn
        self._gn_backend = GNBackend(plan)
        # the packages whose `gn gen` ran this process (an old build dir would answer stale)
        self._generated: set[str] = set()

    @staticmethod
    def template_of(node: PackageNode) -> Path:
        """The `BUILD.gn` the package ships, beside its recipe."""
        return Path(node.recipe).parent / BUILD_FILE

    def _text(self, name: str, node: PackageNode) -> str:
        template = self.template_of(node)
        try:
            text = template.read_text(encoding="utf-8")
        except OSError as error:
            raise GnbError(
                f"package {name!r}: cannot read {template}: {error}; a library package is "
                f"described by a {BUILD_FILE} beside its recipe"
            ) from error
        text = utils.expand_variables(text, {
            "srcdir": utils.posix(node.root),
            "pkgdir": utils.posix(template.parent),
            "version": node.version,
            "project_dir": utils.posix(self.plan.project.root),
        })
        if "${" in text:
            left = text[text.index("${"):].split("}")[0] + "}"
            raise GnbError(
                f"package {name!r}: {template} uses {left}, which is not one of "
                f"{', '.join('${' + key + '}' for key in VARIABLES)}"
            )
        return text

    def configure(self, name: str, node: PackageNode, *, dropped: list[str] = ()) -> None:
        """Prepare the build directory and generate; `ExternalBackend.configure` needs an
        `entry` a prebuilt package does not have, so the `gn gen` above is all there is.
        `dropped` is ignored: nothing here takes options."""
        self._interfaces.pop(name, None)
        self._cps.pop(name, None)
        Path(node.builddir).mkdir(parents=True, exist_ok=True)
        self._run_configure(name, node)

    def _run_configure(self, name: str, node: PackageNode) -> None:
        """Root a `gn gen` at the package's registration directory, where the recipe's
        `BUILD.gn` lands with its variables replaced."""
        text = self._text(name, node)
        root = self.package_dir(name)
        root.mkdir(parents=True, exist_ok=True)
        registered = root / BUILD_FILE  # `gn gen` reads it; `_register` writes the same text
        if not registered.is_file() or registered.read_text(encoding="utf-8") != text:
            utils.atomic_write(registered, text)
        dotfile = Path(node.builddir) / PACKAGE_DOTFILE
        output = utils.posix(utils.gn_label_path(self.outdir))
        directory = f"{output}/packages" if node.is_project else f"{output}/interfaces"
        utils.atomic_write(dotfile, self._gn_backend.dotfile_text(
            name, node.version, str(root), node.configs, node.options,
            package_dir=directory,
        ))
        self._gn_backend._gn(
            ["gen", str(node.builddir), "--ide=json"], root, dotfile, f"package {name!r}: gn gen",
        )
        self._generated.add(name)

    def render_registration(self, name: str, node: PackageNode) -> str:
        return self._text(name, node)

    def render_interface_registration(self, name: str, node: PackageNode) -> str:
        return self._text(name, node)

    def _introspect_targets(self, name: str, node: PackageNode) -> Interface:
        if name not in self._generated:
            raise GnbError(f"package {name!r}: not generated; run `gnb config` again")
        listing = Path(node.builddir) / GN_IDE_JSON
        if not listing.is_file():
            raise GnbError(
                f"package {name!r}: gn wrote no {GN_IDE_JSON} in {node.builddir}; "
                "run `gnb config` again"
            )
        try:
            described = json.loads(listing.read_text(encoding="utf-8"))["targets"]
        except (ValueError, KeyError) as error:
            raise GnbError(f"package {name!r}: unreadable {listing}: {error}") from error
        root = self.package_dir(name)
        targets = {
            safe_name(label.rsplit(":", 1)[-1]): self._gn_backend._target_of(
                node, root, label, found, described
            )
            for label, found in sorted(described.items())
        }
        exports = self._default_members(described, name)
        missing = [target for target in exports if target not in targets]
        if missing:
            raise GnbError(
                f"package {name!r}: `{DEFAULT_TARGET}` names {', '.join(missing)}, which are "
                f"not GN targets of {root} (it has {', '.join(sorted(targets)) or 'none'})"
            )
        return Interface(targets, exports)

    @staticmethod
    def _default_members(described: dict, name: str) -> list[str]:
        """The `default` group's `public_deps`, as the package's export list."""
        found = described.get(f"//:{DEFAULT_TARGET}") or described.get(DEFAULT_TARGET)
        if not found:
            raise GnbError(
                f"package {name!r}: its {BUILD_FILE} names no `{DEFAULT_TARGET}` group; "
                "one names what the package exports"
            )
        return [safe_name(dep.rsplit(":", 1)[-1]) for dep in found.get("deps") or []]

    def refresh(self, name: str, node: PackageNode) -> None:
        """Forget what `gn gen`/`gn desc` answered; the next `gnb config` asks again."""
        self._interfaces.pop(name, None)
        self._cps.pop(name, None)
        self._generated.discard(name)
        self._gn_backend._configs = {
            key: value for key, value in self._gn_backend._configs.items() if key[0] != node.builddir
        }

    def build(self, name: str, node: PackageNode, jobs: list[str]) -> None:
        """Nothing to build: the files the `BUILD.gn` names are already there."""
