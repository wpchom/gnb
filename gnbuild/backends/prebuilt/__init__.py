"""Prebuilt libraries: a package that ships headers and library files, built by no one here.

A vendor SDK or a binary release has nothing to configure or build, so nothing runs: the
package's recipe directory holds a `BUILD.gn` that says what the files are and what using them
needs, and `gnb config` translates its variables and writes it to
`<out>/packages/<name>/BUILD.gn`.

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
and names no `exports`: the file is the description.

Two things a `BUILD.gn` must keep in mind: a `libs` list is assigned (`libs = []`) before it is
extended inside an `if` (GN does not report an unset variable, it just links nothing), and a
`${...}` other than the four above is refused at `gnb config` rather than left to GN.
"""

from pathlib import Path

from ... import GnbError, utils
from ...plan.nodes import PackageNode
from .. import BuildBackend

BUILD_FILE = "BUILD.gn"
# what a package's BUILD.gn may name of the plan
VARIABLES = ("srcdir", "pkgdir", "version", "project_dir")


class PrebuiltBackend(BuildBackend):
    name = "prebuilt"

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
            "srcdir": node.root,
            "pkgdir": str(template.parent),
            "version": node.version,
            "project_dir": self.plan.project.root,
        })
        if "${" in text:
            left = text[text.index("${"):].split("}")[0] + "}"
            raise GnbError(
                f"package {name!r}: {template} uses {left}, which is not one of "
                f"{', '.join('${' + key + '}' for key in VARIABLES)}"
            )
        return text

    def configure(self, name: str, node: PackageNode) -> None:
        self._text(name, node)  # fail at config, not inside the project's `gn gen`

    def registration(self, name: str, node: PackageNode) -> str:
        return self._text(name, node)

    def interface_of(self, name: str, node: PackageNode):
        """None: this package has no `Interface` to read back — its `BUILD.gn` is the answer,
        so nothing is rendered from a target list."""
        raise GnbError(
            f"package {name!r}: a prebuilt package is described by its {BUILD_FILE}, "
            "not by an interface gnb reads back"
        )

    def targets(self, name: str, node: PackageNode) -> list[dict]:
        """Empty: what `gnb_packages_info.packages[*].targets` holds for it (the templates that
        use it name the package's `BUILD.gn` targets directly)."""
        return []
