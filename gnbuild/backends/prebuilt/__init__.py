"""Prebuilt libraries: a package that ships headers and library files, built by no one here.

A vendor SDK or a binary release has nothing to configure or build. The recipe says what it
contains, in `exports` (its `platform` table carries the files for each target):

    [version.default.exports]
    include_dirs = ["include"]                # relative to the source directory
    defines = ["VENDOR_STATIC"]
    cflags = ["-pthread"]
    ldflags = ["-Wl,--gc-sections"]
    system_libs = ["m"]

    [version."1.0.0".platform."linux-x64"]
    url = "https://example.org/sdk-linux-x64.tar.xz"
    hash = "..."
    [version."1.0.0".platform."linux-x64".exports]
    libs = ["lib/libvendor.a", "lib/libhelper.a"]   # files, in link order

`libs` are files relative to the source directory (or absolute). Each becomes a target named
like the file without its `lib` prefix and extension (`vendor`, `helper`), and every target
has the shared `include_dirs`, `defines`, `cflags`, `ldflags` and `system_libs`. A consumer of
any of them links all of the package's libraries: they come from one SDK and need each other
(GN's configs cannot form a cycle, so each target carries every file), and GN links static
libraries inside a group, so their order does not matter.
"""

import os
from pathlib import Path

from ... import GnbError, utils
from ...plan.nodes import PackageNode
from .. import BuildBackend, interface

LIBRARY_SUFFIXES = (".a", ".lib", ".so", ".dylib", ".dll", ".o")


def target_name(file: str) -> str:
    """`lib/libvendor.a` -> `vendor`: the GN target a library file is exposed as."""
    stem = Path(file).name
    for suffix in LIBRARY_SUFFIXES:
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    return stem[3:] if stem.startswith("lib") and len(stem) > 3 else stem


class PrebuiltBackend(BuildBackend):
    name = "prebuilt"

    def interface_of(self, name: str, node: PackageNode) -> interface.Interface:
        exports = node.exports if isinstance(node.exports, dict) else {}
        root = Path(node.root).resolve()
        values = {"srcdir": str(root)}

        def expanded(key: str) -> list[str]:
            return [utils.expand_variables(item, values) for item in exports.get(key, [])]

        files = []
        for item in expanded("libs"):
            file = Path(item) if os.path.isabs(item) else root / item
            if not file.is_file():
                raise GnbError(f"package {name!r}: library {item!r} is not a file in {root}")
            files.append(file)
        if not files and not exports.get("include_dirs"):
            raise GnbError(
                f"package {name!r}: a library package must declare exports libs (files) "
                "or include_dirs (headers only)"
            )
        include_dirs = []
        for item in expanded("include_dirs"):
            directory = Path(item) if os.path.isabs(item) else root / item
            if not directory.is_dir():
                raise GnbError(f"package {name!r}: include_dir {item!r} is not a directory")
            include_dirs.append(str(directory))
        shared = dict(
            include_dirs=include_dirs, defines=expanded("defines"), cflags=expanded("cflags"),
            ldflags=expanded("ldflags"), system_libs=expanded("system_libs"),
        )
        targets: dict[str, interface.TargetInterface] = {}
        for file in files:
            lib = target_name(str(file))
            if lib in targets:
                raise GnbError(
                    f"package {name!r}: two libraries are named {lib!r} ({file.name})"
                )
            targets[lib] = interface.TargetInterface(name=lib, artifact=str(file), **shared)
        if not files:  # headers only: one target named like the package
            targets[name] = interface.TargetInterface(name=name, **shared)
        names = list(targets)
        for lib in names:  # one SDK: whoever links one library links the others it ships with
            targets[lib].extra_artifacts = [
                targets[other].artifact for other in names if other != lib
            ]
        return interface.Interface(targets, names)

    def configure(self, name: str, node: PackageNode) -> None:
        self.interface_of(name, node)  # fail at config, not in GN

    def registration(self, name: str, node: PackageNode) -> str:
        return interface.render_prebuilt(
            name, self.interface_of(name, node), self.out_dir, f"package {name!r}"
        )
