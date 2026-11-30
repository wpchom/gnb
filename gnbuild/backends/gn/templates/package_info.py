"""Tell GN what the plan says about packages, as JSON.

    package_info.py <out>/build.json <package>   srcdir, pkgdir, version and gen_dir of one
    package_info.py <out>/build.json --scripts   the scripts the packages ship, dependencies first
    package_info.py <out>/build.json --toolchain the profile's toolchain, resolved

GN runs this through `exec_script` (see package.gni and the packages' own templates): it
cannot read build.json itself, whose keys (`arm-none-eabi-gcc`) are not GN identifiers.
"""

import json
import os
import sys

sys.dont_write_bytecode = True


def main() -> int:
    plan_file, what = sys.argv[1:3]
    with open(plan_file, encoding="utf-8") as stream:
        plan = json.load(stream)
    packages = plan["packages"]
    if what == "--toolchain":
        info = plan["profile"]["toolchain"]
        json.dump({key: value for key, value in info.items() if key != "name"}, sys.stdout)
        return 0
    if what == "--scripts":  # package names never start with "-"
        scripts = [item for name in plan["order"] for item in packages[name]["scripts"]]
        json.dump(scripts, sys.stdout)
        return 0
    if what not in packages:
        sys.stderr.write(f"gnb: package {what!r} is not in {plan_file}\n")
        return 1
    node = packages[what]
    info = {
        "srcdir": node["root"],
        "pkgdir": os.path.dirname(node["recipe"]),
        "version": node["version"],
        "gen_dir": os.path.join(os.path.dirname(node["out"]), "gen"),  # beside the build dir
    }
    json.dump(info, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
