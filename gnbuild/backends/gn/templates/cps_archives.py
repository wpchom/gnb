"""The packages' static libraries, as lines for `gnb_whole_config`.

GN runs this once per `gn gen` (it is called at the top of package.gni, which
BUILDCONFIG.gn imports once): it walks the registrations' `.cps` files and
prints one line per static library, "<package>:<target>=<file>". The project's
own `gn gen` is the only one that links packages, so a package's own build gets
an empty table.

What may be linked in full is a file, which is a different question from what
the package exports, so every static library is listed: the `location` of an
archive component, and an archive a prebuilt's `BUILD.gn` names in
`link_libraries` (its component has no `location` of its own). A `.cps` that
has not been written yet (`gnb config --skip`, a package that failed to
configure) contributes nothing: the table describes what exists, and a consumer
naming a missing library gets the template's own assert.
"""

import json
import sys
from pathlib import Path

STATIC_SUFFIXES = (".a", ".lib")


def lines(output_dir: Path) -> list[str]:
    found: list[str] = []
    packages = output_dir / "packages"
    if not packages.is_dir():
        return found
    for path in sorted(packages.glob("*/cps/*.cps")):
        name = path.parent.parent.name
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            components = document["components"]
        except (OSError, ValueError, KeyError, TypeError):
            print(f"gnb: warning: cannot read {path}", file=sys.stderr)
            continue
        for target, component in sorted(components.items()):
            if not isinstance(component, dict):
                continue
            location = component.get("location") or ""
            libraries = component.get("link_libraries") or []
            for archive in [location, *libraries]:
                if archive.endswith(STATIC_SUFFIXES):
                    found.append(f"{name}:{target}={archive.replace(chr(92), '/')}")
    return found


if __name__ == "__main__":
    for line in lines(Path(sys.argv[1])):
        print(line)
