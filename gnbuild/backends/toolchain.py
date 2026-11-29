"""What the profile's toolchain and target ask of the machine, checked before building.

The toolchain is gnb's own definition (`plan/toolchain.py`): a builtin one
(`gnbuild/toolchains/*.toml`), a toml of the profile's, or the `toolchain.toml` of a package.
The plan holds it resolved (`profile.toolchain`) and each build system translates it: CMake and
meson from the `Toolchain`, GN's from the dotfile's `gnb_cc_toolchain` argument.
Only GN needs a *style*: a builtin name (`gn/templates/styles/<style>.gni`) or a path to the
toolchain's own .gni — it knows the compiler's command lines and file names.

A toolchain says which tools to run, never what they build for: that is the profile's
target (`plan/target.py`), and `check_target` makes sure the two agree.
"""

import subprocess
from pathlib import Path

from .. import GnbError
from ..plan import target
from ..plan.nodes import ProfileNode
from ..plan.toolchain import Toolchain

TEMPLATE_DIR = Path(__file__).resolve().parent / "gn" / "templates"
STYLES_DIR = TEMPLATE_DIR / "styles"


def compiler_sysroot(cc: str) -> str:
    """The sysroot the compiler itself builds against (`-print-sysroot`: GCC cross compilers
    answer it, e.g. Arm's `<install>/arm-none-eabi`), or "" when it has none, is not GCC-like
    or the directory does not exist."""
    if not cc:
        return ""
    try:
        result = subprocess.run([cc, "-print-sysroot"], capture_output=True, text=True)
    except OSError:
        return ""
    answer = result.stdout.strip() if result.returncode == 0 else ""
    return str(Path(answer).resolve()) if answer and Path(answer).is_dir() else ""


def style_file(toolchain: Toolchain) -> Path:
    """The .gni the style names: a builtin by its name, else the path it already is."""
    return STYLES_DIR / f"{toolchain.style}.gni" if toolchain.builtin_style \
        else Path(toolchain.style)


def check_target(profile: ProfileNode, out: Path) -> None:
    """Refuse a toolchain that cannot build what the profile targets.

    Its style must be a GN file we have and its sysroot (a package's only exists once fetched)
    a directory. The compiler is asked for its machine (`-dumpmachine`, with `--target=<triple>`
    when the profile has a triple) and that is compared with [platform] os/cpu, or with this
    host when the profile builds natively. Parts the machine string does not reveal are not
    checked. A toolchain with a sysroot builds for the target, so the profile must name one."""
    toolchain, profile_target = profile.toolchain, profile.target
    if not style_file(toolchain).is_file():
        if toolchain.builtin_style:
            builtin = ", ".join(sorted(p.stem for p in STYLES_DIR.glob("*.gni")))
            raise GnbError(
                f"toolchain {toolchain.name}: unknown style {toolchain.style!r} ({builtin})"
            )
        raise GnbError(f"toolchain {toolchain.name}: style file not found: {toolchain.style}")
    if toolchain.sysroot:
        sysroot = Path(toolchain.sysroot).resolve()
        if sysroot == out.resolve() or out.resolve() in sysroot.parents:
            raise GnbError(
                f"toolchain {toolchain.name}: its sysroot {toolchain.sysroot} is in the "
                f"project's output directory {out}, where gnb builds; point it at "
                "the target's own files outside the output directory"
            )
    if toolchain.sysroot and not Path(toolchain.sysroot).is_dir():
        raise GnbError(f"toolchain {toolchain.name}: sysroot not found: {toolchain.sysroot}")
    if toolchain.sysroot and not profile_target.cross:
        raise GnbError(
            f"toolchain {toolchain.name}: it sets a sysroot, but the "
            "profile has no [platform], so it builds for this host; set the profile's "
            "[platform] os/cpu or use another toolchain"
        )
    cc = toolchain.executable("cc")
    flags = [f"--target={profile_target.triple}"] if profile_target.triple else []
    command = [cc, *flags, "-dumpmachine"]
    try:
        result = subprocess.run(command, capture_output=True, text=True)
    except OSError as error:
        raise GnbError(f"toolchain {toolchain.name}: cannot run {cc}: {error}") from error
    if result.returncode:
        hint = "; a triple is only for clang-style compilers" if flags else ""
        raise GnbError(
            f"toolchain {toolchain.name}: `{' '.join(command)}` failed: "
            f"{result.stderr.strip() or 'exit status ' + str(result.returncode)}{hint}"
        )
    machine = result.stdout.strip()
    if profile_target.cross:
        wanted = (profile_target.cpu, profile_target.os)
        subject = "the profile targets"
    else:
        wanted, subject = target.host(), "the profile has no [platform], so it builds for"
    for what, want, got in zip(("cpu", "os"), wanted, target.classify(machine)):
        if want and got and want != got:
            raise GnbError(
                f"toolchain {toolchain.name}: {Path(cc).name} builds "
                f"for {machine} ({what} {got}), but {subject} {what} {want}; set the profile's "
                "[platform] os/cpu to match or use another toolchain"
            )
