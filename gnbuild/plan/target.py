"""The platform a profile builds for, in GN's vocabulary, and how each backend spells it.

A profile's [platform] names its target with GN's `target_os` and `target_cpu` values (as
`os` and `cpu`); gnb translates them into what GN, CMake and meson want. Only the values
below are supported. `machine` strings are the compilers' own (`gcc -dumpmachine`, a
clang triple); they are classified back into GN's vocabulary to catch a toolchain that
does not build for the profile's target.
"""

import platform
import re
import sys
from dataclasses import dataclass

from .. import GnbError

TRIPLE_RE = re.compile(r"[A-Za-z0-9_.]+(-[A-Za-z0-9_.]+)+")

# first component of a machine string; matched in order, so longer names come first
_CPU_NAMES = (
    (r"x86_64|amd64", "x64"), (r"i[3-6]86|x86", "x86"), (r"aarch64|arm64", "arm64"),
    (r"arm|thumb", "arm"), (r"riscv32", "riscv32"), (r"riscv64", "riscv64"),
    (r"mips64el", "mips64el"), (r"mipsel", "mipsel"), (r"s390x", "s390x"),
    (r"loongarch64", "loong64"), (r"wasm32", "wasm32"),
)
# the rest of a machine string; the first hit wins ("arm-none-linux-gnueabihf" is linux)
_OS_NAMES = (
    (r"android", "android"), (r"linux", "linux"), (r"mingw|windows|w64|win32|msvc", "win"),
    (r"darwin|macos", "mac"), (r"emscripten", "wasm"),
    (r"(^|-)none(-|$)|(^|-)elf$|eabi", "none"),
)
_HOST_OSES = {"linux": "linux", "win32": "win", "darwin": "mac", "android": "android"}


@dataclass(frozen=True)
class Cpu:
    cmake: str  # CMAKE_SYSTEM_PROCESSOR
    meson: str  # cpu_family
    endian: str


@dataclass(frozen=True)
class Os:
    cmake: str  # CMAKE_SYSTEM_NAME
    meson: str  # system


CPUS = {
    "x86": Cpu("i686", "x86", "little"),
    "x64": Cpu("x86_64", "x86_64", "little"),
    "arm": Cpu("arm", "arm", "little"),
    "arm64": Cpu("aarch64", "aarch64", "little"),
    "mipsel": Cpu("mipsel", "mips", "little"),
    "mips64el": Cpu("mips64el", "mips64", "little"),
    "s390x": Cpu("s390x", "s390x", "big"),
    "riscv32": Cpu("riscv32", "riscv32", "little"),
    "riscv64": Cpu("riscv64", "riscv64", "little"),
    "loong64": Cpu("loongarch64", "loongarch64", "little"),
    "wasm32": Cpu("x86", "wasm32", "little"),  # x86 is what Emscripten's own CMake support says
}
# "none" is bare metal and "wasm" is Emscripten: GN has no values for them
OSES = {
    "linux": Os("Linux", "linux"),
    "win": Os("Windows", "windows"),
    "mac": Os("Darwin", "darwin"),
    "android": Os("Android", "android"),
    "none": Os("Generic", "none"),
    "wasm": Os("Emscripten", "emscripten"),
}


@dataclass(frozen=True)
class Target:
    """What a profile builds for, in GN's `target_os`/`target_cpu` values; all "" for this host.

    A cross build names both `os` and `cpu`; `triple` is for clang-style compilers (`--target=`)."""

    os: str = ""
    cpu: str = ""
    triple: str = ""

    @property
    def cross(self) -> bool:
        return bool(self.os)

    def key(self) -> str | None:
        """`<os>-<cpu>` of what is built for (this host when it is not a cross build): the key
        of a library's `platform` table; None if the host is not recognised."""
        return f"{self.os}-{self.cpu}" if self.cross else host_key()

    @property
    def os_info(self) -> Os:
        return OSES[self.os]

    @property
    def cpu_info(self) -> Cpu:
        return CPUS[self.cpu]

    @classmethod
    def from_json(cls, data: object, where: str) -> "Target":
        """The target as build.json holds it: three strings, os and cpu ones gnb supports."""
        names = {"os": OSES, "cpu": CPUS}
        if not isinstance(data, dict) or set(data) != {"os", "cpu", "triple"}:
            raise GnbError(f"invalid generated {where}")
        for key, value in data.items():
            if not isinstance(value, str) or (value and key in names and value not in names[key]):
                raise GnbError(f"invalid generated {where}: bad {key!r}")
        return cls(**data)


def classify(machine: str) -> tuple[str | None, str | None]:
    """GN `(target_cpu, target_os)` of a machine string; None for what is not recognised."""
    first, _, rest = machine.strip().lower().partition("-")
    cpu = next((gn for pattern, gn in _CPU_NAMES if re.match(pattern, first)), None)
    os_name = next((gn for pattern, gn in _OS_NAMES if re.search(pattern, rest)), None)
    return cpu, os_name


def host() -> tuple[str | None, str | None]:
    """GN `(host_cpu, host_os)` of the machine gnb runs on."""
    return classify(platform.machine() + "-")[0], _HOST_OSES.get(sys.platform)


def host_key() -> str | None:
    """`<os>-<cpu>` of this host, the key of a recipe's `platform` table; None if unknown."""
    cpu, os_name = host()
    return f"{os_name}-{cpu}" if cpu and os_name else None
