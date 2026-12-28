import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import gnbuild
from gnbuild import GnbError, resources as gnb_resources, utils
from gnbuild.backends import cps
from gnbuild.backends.meson import meson_list, meson_string
from gnbuild.backends.project import OutputDir
from gnbuild.plan import Plan

from .conftest import (
    CALC_MAIN, CMAKE_CALC, GN_STAR, MESH_MAIN, MESON_MESH, STAR_MAIN, needs_arm_gcc, needs_cc,
    needs_clang, needs_cmake, needs_emcc, needs_gn, needs_meson, needs_ninja, write_files,
    write_native_project, write_project, write_recipe,
)

pytestmark = [needs_gn, needs_ninja, needs_cc]

MESH_EXPORTS = 'libs = ["mesh"]\ninclude_dirs = ["include"]\ndefines = ["MESH_PUB=1"]'


def gnb(capsys, *argv):
    code = gnbuild.main([str(a) for a in argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def program(out: Path) -> str:
    result = subprocess.run([out / "app.elf"], capture_output=True, text=True, check=True)
    return result.stdout.strip()


def cmake_project(work, deps="", main=CALC_MAIN, exports='libs = ["calc"]'):
    return write_native_project(
        work / "app",
        {"calc": {"files": CMAKE_CALC, "entry": "CMakeLists.txt", "exports": exports}},
        main, deps,
    )


def build(capsys, out):
    code, _, err = gnb(capsys, "build", out)
    assert code == 0, err
    return err


def link_of(work):
    """The link line gnb generated for `app` in `work/out`."""
    return (work / "out" / "obj" / "app.ninja").read_text()


def test_a_meson_build_directory_matches_only_the_same_host_machine():
    from types import SimpleNamespace

    from gnbuild.backends.meson import MesonBackend

    backend = SimpleNamespace(
        configure_environment=lambda: ({"c": ("cc",)}, "linux", "x86_64")
    )
    matches = MesonBackend.environment_matches
    assert matches(backend, ({"c": ("cc",)}, "linux", "x86_64"))
    assert not matches(backend, ({"c": ("cc",)}, "linux", "aarch64"))
    assert not matches(backend, ({"c": ("cc",)}, "none", "x86_64"))
    assert not matches(backend, ({"c": ("other",)}, "linux", "x86_64"))


def test_pkg_config_escapes_paths_with_spaces_and_punctuation(tmp_path):
    """pkg-config splits on whitespace before backslash unescaping; a path with a space or
    a flag with a quote must stay one token."""
    pc = cps.write_pkg_config(
        cps.Interface(
            {"a": cps.TargetInterface(
                "a", artifact=str(tmp_path / "lib dir" / "liba.a"),
                include_dirs=[str(tmp_path / "inc #dir")],
                defines=['Q="x y"'], cflags=["-DZ=$v"],
                lib_dirs=[str(tmp_path / "lib dir")],
                ldflags=["-Wl,-rpath,/a b"],
            )},
            ["a"],
        ),
        tmp_path, "pkg", "1.0", [],
    )
    env = {**os.environ, "PKG_CONFIG_PATH": str(pc.parent)}
    result = subprocess.run(
        ["pkg-config", "--cflags", "--libs", "pkg"],
        env=env, capture_output=True, text=True,
    )
    if result.returncode:
        pytest.skip("pkg-config not installed")
    import shlex
    tokens = shlex.split(result.stdout)
    assert "-I" + str(tmp_path / "inc #dir") in tokens
    assert "-DQ=\"x y\"" in tokens
    assert str(tmp_path / "lib dir" / "liba.a") in tokens


@needs_cmake
class TestCMake:
    def test_the_package_is_built_and_only_public_requirements_reach_the_consumer(
        self, capsys, work
    ):
        project = cmake_project(work)
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "25"  # base_value() 2 * 10 + 3 + 2

    def test_gnb_package_configs_become_public_configs(self, capsys, work):
        # deps = [ "base" ] alone reaches neither CALC_PUB nor libcalc.a: calc_public brings both
        project = cmake_project(work)
        build_gn = project / "BUILD.gn"
        text = build_gn.read_text()
        assert text.startswith('gnb_package("calc") {}\n')
        build_gn.write_text(
            text.replace('gnb_package("calc") {}\n', 'gnb_package("calc") {\n  deps = [ "base" ]\n'
                         '  configs = [ "calc_public" ]\n}\n')
        )
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "25"

    def test_a_config_the_package_lacks_is_a_gn_error(self, capsys, work):
        project = cmake_project(work)
        build_gn = project / "BUILD.gn"
        build_gn.write_text(
            build_gn.read_text().replace(
                'gnb_package("calc") {}\n', 'gnb_package("calc") {\n  configs = [ "nope" ]\n}\n'
            )
        )
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "nope" in err

    def test_a_build_directory_of_another_environment_is_emptied(self, capsys, work):
        # the evidence is the CMake cache itself, not a record of ours: a cache pinned
        # to another compiler must not survive into the new configure
        project = cmake_project(work)
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        cache = work / "out" / "packages" / "calc" / "build" / "CMakeCache.txt"
        cache.write_text(cache.read_text().replace("/usr/bin/cc", "/another/tool/cc"))
        marker = work / "out" / "packages" / "calc" / "build" / "leftover.txt"
        marker.write_text("from an earlier configure\n")
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        assert not marker.exists()
        assert "/usr/bin/cc" in cache.read_text()

    def test_an_unreadable_cache_is_kept_and_reconfigured(self, capsys, work):
        # no evidence is not evidence of a change: an unreadable cache stays, cmake
        # itself refuses to change a compiler within it
        project = cmake_project(work)
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        build = work / "out" / "packages" / "calc" / "build"
        (build / "CMakeCache.txt").unlink()
        marker = build / "leftover.txt"
        marker.write_text("from an earlier configure\n")
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        assert marker.exists()

    def test_without_libs_every_library_built_by_default_is_exported(self, capsys, work):
        files = {
            **CMAKE_CALC,
            "CMakeLists.txt": CMAKE_CALC["CMakeLists.txt"] + (
                "add_library(extra STATIC extra.c)\n"
                "set_target_properties(extra PROPERTIES EXCLUDE_FROM_ALL ON)\n"
                "add_subdirectory(more EXCLUDE_FROM_ALL)\n"
            ),
            "extra.c": "int extra(void) { return 0; }\n",
            "more/CMakeLists.txt": "add_library(inmore STATIC ../extra.c)\n",
        }
        project = write_native_project(
            work / "app", {"calc": {"files": files, "entry": "CMakeLists.txt", "exports": ""}},
            CALC_MAIN,
        )
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        build(capsys, work / "out")
        registered = (work / "out" / "packages" / "calc" / "BUILD.gn").read_text()
        assert 'group("default") {\n  public_deps = [ ":base", ":calc" ]' in registered
        assert "extra" not in registered and "inmore" not in registered
        assert program(work / "out") == "25"

    def test_a_header_only_package_needs_no_libs(self, capsys, work):
        files = {
            "CMakeLists.txt": (
                "cmake_minimum_required(VERSION 3.19)\nproject(h C)\nadd_library(h INTERFACE)\n"
                "target_include_directories(h INTERFACE ${CMAKE_CURRENT_SOURCE_DIR}/include)\n"
                "target_compile_definitions(h INTERFACE H_PUB=7)\n"
            ),
            "include/h.h": "static inline int h_value(void) { return H_PUB; }\n",
        }
        main = (
            '#include <stdio.h>\n#include "h.h"\n'
            'int main(void) { printf("%d\\n", h_value()); return 0; }\n'
        )
        project = write_native_project(
            work / "app", {"h": {"files": files, "entry": "CMakeLists.txt", "exports": ""}}, main,
        )
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "7"

    def test_a_consumer_can_link_a_cmake_library_in_full(self, capsys, work):
        """`gnb_whole_config` links a named library in full: its constructor runs even
        though nothing refers to it."""
        project = cmake_project(work)  # builds libcalc.a and libbase.a
        write_files(project, {
            "BUILD.gn": (
                'gnb_package("calc") {}\n\n'
                'gnb_whole_config("whole_base") { libs = [ "calc:base" ] }\n\n'
                'executable("app") {\n  sources = [ "main.c" ]\n'
                '  deps = [ ":calc" ]\n  configs += [ ":whole_base" ]\n}\n'
            ),
        })
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        build(capsys, work / "out")
        link = (work / "out" / "obj" / "app.ninja").read_text()
        assert "--whole-archive" in link and "libbase.a" in link
        assert "libcalc.a" in link  # the package's own library is linked as always

    def test_public_link_options_and_directories_reach_the_consumer(self, capsys, work):
        files = {
            **CMAKE_CALC,
            "CMakeLists.txt": CMAKE_CALC["CMakeLists.txt"] + (
                "target_link_options(calc PUBLIC -Wl,--gc-sections)\n"
                "target_link_directories(calc PUBLIC /opt/x/lib)\n"
            ),
        }
        project = write_native_project(
            work / "app", {"calc": {"files": files, "entry": "CMakeLists.txt"}}, CALC_MAIN,
        )
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        registered = (work / "out" / "packages" / "calc" / "BUILD.gn").read_text()
        assert 'ldflags = ["-Wl,--gc-sections"]' in registered
        assert 'lib_dirs = ["/opt/x/lib"]' in registered
        build(capsys, work / "out")
        assert program(work / "out") == "25"

    def test_a_second_build_has_nothing_to_do(self, capsys, work):
        gnb(capsys, "config", "out", "-b", cmake_project(work))
        build(capsys, work / "out")
        binary = work / "out" / "app.elf"
        before = binary.stat().st_mtime_ns
        build(capsys, work / "out")
        assert binary.stat().st_mtime_ns == before

    def test_editing_a_source_rebuilds_through_the_nested_build(self, capsys, work):
        gnb(capsys, "config", "out", "-b", cmake_project(work))
        build(capsys, work / "out")
        source = work / "app" / "third_party" / "calc" / "calc.c"
        source.write_text(
            source.read_text().replace("CALC_PRIV + CALC_PUB", "CALC_PRIV + CALC_PUB + 100")
        )
        build(capsys, work / "out")
        assert program(work / "out") == "125"

    def test_editing_a_header_included_by_the_package_rebuilds_it(self, capsys, work):
        gnb(capsys, "config", "out", "-b", cmake_project(work))
        build(capsys, work / "out")
        header = work / "app" / "third_party" / "calc" / "include" / "base.h"
        header.write_text("#define OFFSET 0\n" + header.read_text())
        base = work / "app" / "third_party" / "calc" / "base.c"
        base.write_text(base.read_text().replace("BASE_PRIV + 1", "BASE_PRIV + 1 + OFFSET + 5"))
        build(capsys, work / "out")
        assert program(work / "out") == "75"  # base_value() is 7 now: 7 * 10 + 3 + 2

    def test_a_package_option_changes_the_build_after_config_again(self, capsys, work):
        project = cmake_project(work, "[versions.default.deps.calc]\noptions = { CALC_BONUS = false }\n")
        gnb(capsys, "config", "out", "-b", project)
        build(capsys, work / "out")
        assert program(work / "out") == "25"
        (project / "gnb.toml").write_text(
            (project / "gnb.toml").read_text().replace("false", "true")
        )
        gnb(capsys, "config", "out", "-b", project)
        build(capsys, work / "out")
        assert program(work / "out") == "125"  # BONUS=100 is a public define now

    def test_an_option_removed_from_the_plan_is_unset_in_the_cmake_cache(self, capsys, work):
        project = cmake_project(
            work, "[versions.default.deps.calc]\noptions = { CALC_BONUS = true, EXTRA_OPT = 1 }\n"
        )
        gnb(capsys, "config", "out", "-b", project)
        cache = work / "out" / "packages" / "calc" / "build" / "CMakeCache.txt"
        assert "EXTRA_OPT:UNINITIALIZED=1" in cache.read_text()
        (project / "gnb.toml").write_text(
            (project / "gnb.toml").read_text().replace(", EXTRA_OPT = 1", "")
        )
        gnb(capsys, "config", "out", "-b", project)
        assert "EXTRA_OPT" not in cache.read_text()

    def test_a_public_define_added_to_cmakelists_reaches_the_consumer_on_the_next_build(
        self, capsys, work
    ):
        gnb(capsys, "config", "out", "-b", cmake_project(work))
        build(capsys, work / "out")
        lists = work / "app" / "third_party" / "calc" / "CMakeLists.txt"
        lists.write_text(lists.read_text() + "target_compile_definitions(calc PUBLIC BONUS=7)\n")
        build(capsys, work / "out")  # `build` refreshes the registration first
        assert program(work / "out") == "32"  # 25 plus the new public BONUS=7

    def test_clean_removes_products_and_the_next_build_recreates_them(self, capsys, work):
        gnb(capsys, "config", "out", "-b", cmake_project(work))
        build(capsys, work / "out")
        code, _, err = gnb(capsys, "clean", work / "out")
        assert code == 0 and "[clean]" in err
        assert not (work / "out" / "app.elf").exists()
        assert not list((work / "out" / "packages" / "calc" / "build").glob("*.a"))
        build(capsys, work / "out")
        assert program(work / "out") == "25"

    def test_build_with_clean_flag_reconfigures_and_rebuilds(self, capsys, work):
        gnb(capsys, "config", "out", "-b", cmake_project(work))
        build(capsys, work / "out")
        code, _, err = gnb(capsys, "build", work / "out", "-c")
        assert code == 0 and "configuring calc (cmake)" in err
        assert program(work / "out") == "25"

    def test_build_with_clean_flag_rewrites_what_the_plan_says(self, capsys, work):
        # `-c` replans: a package the new plan adds gets its info.gni like `config` writes it
        project = write_native_project(
            work / "app",
            {"calc": {"files": CMAKE_CALC, "entry": "CMakeLists.txt"}}, CALC_MAIN,
        )
        gnb(capsys, "config", "out", "-b", project)  # configure: `-c` checks it is configured
        # a second `calc` recipe the plan will move to, with an option the first lacks
        write_recipe(project / "extra", "calc", {"1.0.0": ""}, url="src", entry="CMakeLists.txt")
        (project / "extra" / "c" / "calc" / "src").mkdir()
        (project / "extra" / "c" / "calc" / "src" / "CMakeLists.txt").write_text("")
        file = project / "gnb.toml"
        file.write_text(
            file.read_text().replace('repos = ["packages"]', 'repos = ["packages", "extra"]')
            + "options = { OPT = 1 }\n"
        )
        assert gnb(capsys, "build", work / "out", "-c")[0] == 0
        info = (work / "out" / "packages" / "calc" / "info.gni").read_text()
        assert 'name = "calc"' in info and '["OPT", 1]' in info

    def test_changing_the_toolchain_starts_from_a_clean_build_directory(self, capsys, work):
        project = cmake_project(work)
        gnb(capsys, "config", "out", "-b", project)
        marker = work / "out" / "packages" / "calc" / "build" / "marker"
        marker.write_text("x")
        profile = work / "gcc.toml"
        profile.write_text('[profile]\nname = "g"\ntoolchain = "gcc"\n')
        if not utils.find_tool("gcc"):
            pytest.skip("no gcc")
        assert gnb(capsys, "config", "out", "-b", project, "-p", profile)[0] == 0
        assert not marker.exists()
        build(capsys, work / "out")
        assert program(work / "out") == "25"

    def test_profile_flags_reach_the_package_compiler(self, capsys, work):
        project = cmake_project(work)
        profile = work / "p.toml"
        profile.write_text(
            '[profile]\nname = "p"\ntoolchain = "host"\n[configs]\ndefines = ["BONUS=1000"]\n'
        )
        gnb(capsys, "config", "out", "-b", project, "-p", profile)
        build(capsys, work / "out")
        # the consumer is compiled with the profile flags too
        assert program(work / "out") == "1025"

    def test_exports_that_are_not_cmake_libraries_are_reported(self, capsys, work):
        project = cmake_project(work, exports='libs = ["nope"]')
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "'nope', which is not a library target" in err

    def test_cmake_must_be_installed(self, capsys, work, monkeypatch):
        project = cmake_project(work)
        real = utils.find_tool
        monkeypatch.setattr(
            utils, "find_tool", lambda name: None if name == "cmake" else real(name)
        )
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "cmake not found on PATH" in err

    def test_an_old_cmake_is_refused(self, capsys, work, monkeypatch):
        project = cmake_project(work)
        fake = work / "bin"
        write_files(fake, {"cmake": '#!/bin/sh\necho "cmake version 3.19.2"\n'})
        (fake / "cmake").chmod(0o755)
        real = utils.find_tool
        monkeypatch.setattr(
            utils, "find_tool",
            lambda name: str(fake / "cmake") if name == "cmake" else real(name),
        )
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "cmake 3.19 is too old" in err and "4.3 or newer" in err

    def test_a_header_only_package_needs_no_build(self, capsys, work):
        files = {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.19)\nproject(h C)\n"
            "add_library(hdr INTERFACE)\n"
            "target_include_directories(hdr INTERFACE ${CMAKE_CURRENT_SOURCE_DIR}/include)\n"
            "target_compile_definitions(hdr INTERFACE HDR_VALUE=42)\n",
            "include/hdr.h": "#define HDR_DOUBLE (HDR_VALUE * 2)\n",
        }
        main = (
            '#include <stdio.h>\n#include "hdr.h"\n'
            'int main(void){printf("%d\\n", HDR_DOUBLE);return 0;}\n'
        )
        project = write_native_project(
            work / "app", {"hdr": {"files": files, "entry": "CMakeLists.txt"}}, main
        )
        gnb(capsys, "config", "out", "-b", project)
        assert "action(" not in (work / "out" / "packages" / "hdr" / "BUILD.gn").read_text()
        build(capsys, work / "out")
        assert program(work / "out") == "84"

    def test_a_cmake_package_finds_its_gnb_dependency_through_find_package(
        self, capsys, work
    ):
        """CMake's own `find_package` reads the dependency's `.cps` (CMake 4.3+): the
        imported target carries the dependency's public requirements, and nothing of it
        is on the package's configure command line."""
        files = {
            "CMakeLists.txt": (
                "cmake_minimum_required(VERSION 3.19)\nproject(calc C)\n"
                "find_package(star REQUIRED)\n"
                "add_library(calc STATIC calc.c)\n"
                "target_link_libraries(calc PUBLIC star::star)\n"
            ),
            "calc.c": '#include "star.h"\nint calc(void) { return star_level() + 1; }\n',
        }
        main = (
            "#include <stdio.h>\nint calc(void);\n"
            'int main(void) { printf("%d\\n", calc()); return 0; }\n'
        )
        project = write_native_project(
            work / "app",
            {"star": {"files": GN_STAR, "exports": 'libs = ["star"]'},
             "calc": {"files": files, "entry": "CMakeLists.txt"}},
            main, "[versions.default.deps.calc]\n",
        )
        recipe = project / "packages" / "c" / "calc" / "gnb.toml"
        recipe.write_text(recipe.read_text() + '[versions."1.0.0".deps.star]\n')
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "2"  # star_level() is 1


@needs_meson
class TestMeson:
    def meson_project(self, work, deps="[versions.default.deps.mesh]\noptions = { greeting = \"hello\" }\n"):
        return write_native_project(
            work / "app",
            {"mesh": {"files": MESON_MESH, "entry": "meson.build", "exports": MESH_EXPORTS}},
            MESH_MAIN, deps,
        )

    def test_built_with_options_and_the_recipes_public_requirements(self, capsys, work):
        gnb(capsys, "config", "out", "-b", self.meson_project(work))
        build(capsys, work / "out")
        assert program(work / "out") == "hello"

    def test_changing_an_option_and_configuring_again_rebuilds(self, capsys, work):
        project = self.meson_project(work)
        gnb(capsys, "config", "out", "-b", project)
        build(capsys, work / "out")
        (project / "gnb.toml").write_text(
            (project / "gnb.toml").read_text().replace("hello", "bonjour")
        )
        gnb(capsys, "config", "out", "-b", project)
        build(capsys, work / "out")
        assert program(work / "out") == "bonjour"

    def test_editing_a_source_rebuilds(self, capsys, work):
        gnb(capsys, "config", "out", "-b", self.meson_project(work))
        build(capsys, work / "out")
        source = work / "app" / "third_party" / "mesh" / "mesh.c"
        source.write_text(source.read_text().replace("return GREETING;", 'return "changed";'))
        build(capsys, work / "out")
        assert program(work / "out") == "changed"

    def test_editing_the_build_file_refreshes_the_interface_on_build(self, capsys, work):
        files = {
            "meson.build": """project('mesh', 'c')
pub = declare_dependency(include_directories: include_directories('include'),
  compile_args: ['-DMESH_PUB=1', '-DEXTRA=1'])
mesh = static_library('mesh', 'mesh.c', dependencies: [pub])
""",
            "include/mesh.h": "const char *mesh_greeting(void);\n",
            "mesh.c": '#include "mesh.h"\nconst char *mesh_greeting(void) { return "hi"; }\n',
        }
        main = (
            '#include <stdio.h>\n#include "mesh.h"\n'
            'int main(void) { printf("%s %d\\n", mesh_greeting(), EXTRA); return 0; }\n'
        )
        project = write_native_project(
            work / "app",
            {"mesh": {"files": files, "entry": "meson.build",
                      "exports": 'libs = ["mesh"]'}},
            main,
        )
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "hi 1"
        build_file = work / "app" / "third_party" / "mesh" / "meson.build"
        build_file.write_text(build_file.read_text().replace("'-DEXTRA=1'", "'-DEXTRA=9'"))
        build(capsys, work / "out")
        assert program(work / "out") == "hi 9"
        assert '"EXTRA"' in (work / "out" / "packages" / "mesh" / "cps" / "mesh.cps").read_text()

    def test_clean_and_rebuild(self, capsys, work):
        gnb(capsys, "config", "out", "-b", self.meson_project(work))
        build(capsys, work / "out")
        assert gnb(capsys, "clean", work / "out")[0] == 0
        assert not (work / "out" / "app.elf").exists()
        build(capsys, work / "out")
        assert program(work / "out") == "hello"

    def test_a_build_directory_of_another_environment_is_emptied(self, capsys, work):
        project = self.meson_project(work)
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        builddir = work / "out" / "packages" / "mesh" / "build"
        recorded = builddir / "meson-info" / "intro-compilers.json"
        introspection = json.loads(recorded.read_text())
        for machine in introspection.values():  # a compiler another plan configured with
            for entry in machine.values():
                entry["exelist"] = ["/another/tool/cc"]
        recorded.write_text(json.dumps(introspection))
        marker = builddir / "leftover.txt"
        marker.write_text("from an earlier configure\n")
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        assert not marker.exists()
        build(capsys, work / "out")
        assert program(work / "out") == "hello"

    def test_a_cpp_only_package_keeps_its_build_directory(self, capsys, work):
        # cpp-only once wiped the directory on every configure: the record's single
        # list (cpp) never matched the c-only prediction
        files = {
            "meson.build": """project('mesh', 'cpp')
greeting = get_option('greeting')
mesh = static_library('mesh', 'mesh.cpp', include_directories: include_directories('include'),
  cpp_args: ['-DGREETING="' + greeting + '"', '-DMESH_PRIV=1'])
""",
            "meson_options.txt": "option('greeting', type: 'string', value: 'hi')\n",
            "include/mesh.h": "const char *mesh_greeting(void);\n",
            "mesh.cpp": "#include \"mesh.h\"\nconst char *mesh_greeting(void) { return GREETING; }\n",
        }
        project = write_native_project(
            work / "app",
            {"mesh": {"files": files, "entry": "meson.build", "exports": MESH_EXPORTS}},
            MESH_MAIN,
        )
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        builddir = work / "out" / "packages" / "mesh" / "build"
        marker = builddir / "leftover.txt"
        marker.write_text("from an earlier configure\n")
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        assert marker.exists()
        recorded = builddir / "meson-info" / "intro-compilers.json"
        introspection = json.loads(recorded.read_text())
        for entry in introspection["host"].values():
            entry["exelist"] = ["/another/tool/c++"]
        recorded.write_text(json.dumps(introspection))
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        assert not marker.exists()

    def test_exports_that_are_not_meson_libraries_are_reported(self, capsys, work):
        project = write_native_project(
            work / "app",
            {"mesh": {"files": MESON_MESH, "entry": "meson.build", "exports": 'libs = ["nope"]'}},
            MESH_MAIN,
        )
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "nope" in err and "mesh" in err

    def test_the_recipes_link_options_reach_the_consumer(self, capsys, work):
        exports = MESH_EXPORTS + '\nldflags = ["-Wl,-z,defs"]'
        project = write_native_project(
            work / "app",
            {"mesh": {"files": MESON_MESH, "entry": "meson.build", "exports": exports}},
            MESH_MAIN,
        )
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        registered = (work / "out" / "packages" / "mesh" / "BUILD.gn").read_text()
        assert "-Wl,-z,defs" in registered
    def test_a_meson_package_depends_on_a_gn_package_through_pkg_config(self, capsys, work):
        """A dependency's requirements reach a meson package only through `dependency()`
        (the `.pc` of every package, a GN one too), never its command line: without the
        `dependency()` call the package does not compile."""
        mesh = MESON_MESH["meson.build"].replace(
            "mesh = static_library(", "star_dep = dependency('star')\nmesh = static_library("
        ).replace("c_args: [", "dependencies: [star_dep], c_args: [")
        files = {
            **MESON_MESH, "meson.build": mesh,
            "include/star.h": "int star_level(void);\n",
            "mesh.c": '#include "mesh.h"\n#include "star.h"\n'
                      "const char *mesh_greeting(void) { return GREETING + star_level() - 1; }\n",
        }
        project = write_native_project(
            work / "app",
            {"star": {"files": GN_STAR, "exports": 'libs = ["star"]'},
             "mesh": {"files": files, "entry": "meson.build", "exports": MESH_EXPORTS}},
            MESH_MAIN, '[versions.default.deps.mesh]\noptions = { greeting = "hello" }\n',
        )
        recipe = work / "app" / "packages" / "m" / "mesh" / "gnb.toml"
        recipe.write_text(recipe.read_text() + '[versions."1.0.0".deps.star]\n')
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        assert (work / "out" / "packages" / "star" / "pkgconfig" / "star.pc").is_file()
        build(capsys, work / "out")
        assert program(work / "out") == "hello"  # star_level() is 1, so the offset is 0
    def test_a_meson_command_line_carries_nothing_of_the_packages_dependencies(
        self, capsys, work
    ):
        """What a dependency asks of its consumers reaches a package through its build
        system (`dependency()`), so the configure command line carries the package's own
        flags alone: a dependency's would otherwise arrive twice."""
        project = write_native_project(
            work / "app",
            {"star": {"files": GN_STAR, "exports": 'libs = ["star"]'},
             "mesh": {"files": MESON_MESH, "entry": "meson.build", "exports": MESH_EXPORTS}},
            MESH_MAIN, "[versions.default.deps.mesh]\n",
        )
        recipe = work / "app" / "packages" / "m" / "mesh" / "gnb.toml"
        recipe.write_text(recipe.read_text() + '[versions."1.0.0".deps.star]\n')
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        options = json.loads((work / "out" / "packages" / "mesh" / "build" / "meson-info"
                              / "intro-buildoptions.json").read_text())
        assert not [o for o in options if "STAR_LEVEL" in str(o["value"])]
    @needs_cmake
    def test_a_meson_package_finds_its_gnb_dependency_through_pkg_config(self, capsys, work):
        """Meson finds a dependency through the `.pc` gnb writes for every package: the
        dependency's own requirements reach the configure, and the interface the library
        declares is collected even beside a dependency object gnb does not read."""
        files = {
            "meson.build": """project('mesh', 'c')
zcalc = dependency('calc')
mesh_pub = declare_dependency(include_directories: include_directories('include'))
mesh = static_library('mesh', 'mesh.c', dependencies: [zcalc, mesh_pub])
""",
            "include/mesh.h": "int mesh_value(void);\n",
            "mesh.c": '#include "mesh.h"\n#include "base.h"\nint mesh_value(void) { return base_value(); }\n',
        }
        main = '#include <stdio.h>\n#include "mesh.h"\nint main(void) { printf("%d\\n", mesh_value()); return 0; }\n'
        project = write_native_project(
            work / "app",
            {"calc": {"files": CMAKE_CALC, "entry": "CMakeLists.txt"},
             "mesh": {"files": files, "entry": "meson.build", "exports": 'libs = ["mesh"]'}},
            main, "[versions.default.deps.mesh]\n",
        )
        recipe = work / "app" / "packages" / "m" / "mesh" / "gnb.toml"
        recipe.write_text(recipe.read_text() + '[versions."1.0.0".deps.calc]\n')
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        assert (work / "out" / "packages" / "calc" / "pkgconfig" / "calc.pc").is_file()
        build(capsys, work / "out")
        assert program(work / "out") == "2"  # base_value: BASE_PRIV + 1

    def test_the_packages_and_their_targets_are_written_with_the_output_info(self, capsys, work):
        project = self.meson_project(work)
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        cps = json.loads(
            (work / "out" / "packages" / "mesh" / "cps" / "mesh.cps").read_text()
        )
        mesh = cps["components"]["mesh"]
        assert mesh["definitions"] == {"*": {"MESH_PUB": "1"}}
        assert mesh["includes"] and "link_libraries" not in mesh
        assert mesh["type"] == "archive" and cps["default_components"] == ["mesh"]

    def test_a_large_integer_is_written_as_a_gn_literal(self, capsys, work):
        project = self.meson_project(
            work, "[versions.default.deps.mesh]\noptions = { greeting = 3000000000 }\n"
        )
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        info = (work / "out" / "packages" / "mesh" / "info.gni").read_text()
        assert '["greeting", 3000000000]' in info

    def test_a_float_option_is_refused_at_plan_time(self, capsys, work):
        project = self.meson_project(
            work, "[versions.default.deps.mesh]\noptions = { greeting = 0.5 }\n"
        )
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "float options are not supported" in err

    def test_meson_must_be_installed(self, capsys, work, monkeypatch):
        project = self.meson_project(work)
        real = utils.find_tool
        monkeypatch.setattr(
            utils, "find_tool", lambda name: None if name == "meson" else real(name)
        )
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "meson not found on PATH" in err


ELF_MACHINE_ARM = 40


def elf_machine(path: Path) -> int:
    return int.from_bytes(path.read_bytes()[18:20], "little")


@needs_arm_gcc
class TestCrossCompile:
    """A profile targeting bare-metal ARM: every kind of package is built for it."""

    @pytest.fixture
    def arm(self, work):
        toolchain = work / "arm-tools.toml"
        toolchain.write_text('prefix = "arm-none-eabi-"\ncc = "gcc"\ncxx = "g++"\nar = "ar"\n')
        profile = work / "arm.toml"
        profile.write_text(
            f'[profile]\nname = "arm"\ntoolchain = "{toolchain}"\nlauncher = ""\n'
            '[platform]\nos = "none"\ncpu = "arm"\n'
            '[configs]\ncflags = ["-mcpu=cortex-m4", "-mthumb"]\n'
            'ldflags = ["--specs=nosys.specs", "-mcpu=cortex-m4", "-mthumb"]\n'
        )
        return profile

    def test_cmake_and_gn_targets_are_built_for_the_target(self, capsys, work, arm):
        gnb(capsys, "config", "out", "-b", cmake_project(work), "-p", arm)
        build(capsys, work / "out")
        assert elf_machine(work / "out" / "app.elf") == ELF_MACHINE_ARM
        cache = (work / "out" / "packages" / "calc" / "build" / "CMakeCache.txt").read_text()
        assert "CMAKE_SYSTEM_NAME:UNINITIALIZED=Generic" in cache
        assert "CMAKE_SYSTEM_PROCESSOR:UNINITIALIZED=arm" in cache

    @needs_meson
    def test_meson_packages_get_a_cross_file_from_the_profile(self, capsys, work, arm):
        project = write_native_project(
            work / "app",
            {"mesh": {"files": MESON_MESH, "entry": "meson.build", "exports": MESH_EXPORTS}},
            MESH_MAIN, "[versions.default.deps.mesh]\noptions = { greeting = \"hello\" }\n",
        )
        gnb(capsys, "config", "out", "-b", project, "-p", arm)
        build(capsys, work / "out")
        assert elf_machine(work / "out" / "app.elf") == ELF_MACHINE_ARM
        cross = (work / "out" / "packages" / "mesh" / "build" / "gnb-cross.ini").read_text()
        assert "cpu_family = 'arm'" in cross and "system = 'none'" in cross
        root = subprocess.run(
            ["arm-none-eabi-gcc", "-print-sysroot"], capture_output=True, text=True
        ).stdout.strip()
        # only the pkg-config directories that exist under the compiler's own sysroot,
        # never the host's (a bare-metal sysroot has none: [] is the normal case)
        listed = [
            relative for relative in ("usr/lib/pkgconfig", "usr/share/pkgconfig")
            if (Path(root) / relative).is_dir()
        ]
        assert f"pkg_config_libdir = {meson_list([f'{root}/{r}' for r in listed])}" in cross
        assert f"sys_root = {meson_string(root)}" in cross

    @needs_meson
    def test_a_meson_packages_dependency_is_found_in_a_cross_build_too(self, capsys, work, arm):
        """The dependency's `.pc` directory travels in the cross file (`pkg_config_libdir`),
        since the environment of a cross configure is the build machine's."""
        mesh = MESON_MESH["meson.build"].replace(
            "mesh = static_library(", "star_dep = dependency('star')\nmesh = static_library("
        ).replace("c_args: [", "dependencies: [star_dep], c_args: [")
        files = {
            **MESON_MESH, "meson.build": mesh,
            "include/star.h": "int star_level(void);\n",
            "mesh.c": '#include "mesh.h"\n#include "star.h"\n'
                      "const char *mesh_greeting(void) { return GREETING + star_level() - 1; }\n",
        }
        project = write_native_project(
            work / "app",
            {"star": {"files": GN_STAR, "exports": 'libs = ["star"]'},
             "mesh": {"files": files, "entry": "meson.build", "exports": MESH_EXPORTS}},
            MESH_MAIN, '[versions.default.deps.mesh]\noptions = { greeting = "hello" }\n',
        )
        recipe = work / "app" / "packages" / "m" / "mesh" / "gnb.toml"
        recipe.write_text(recipe.read_text() + '[versions."1.0.0".deps.star]\n')
        assert gnb(capsys, "config", "out", "-b", project, "-p", arm)[0] == 0
        cross = (work / "out" / "packages" / "mesh" / "build" / "gnb-cross.ini").read_text()
        star_pc = work / "out" / "packages" / "star" / "pkgconfig"
        assert f"pkg_config_libdir = {meson_list([str(star_pc)])}" in cross
        build(capsys, work / "out")  # the ARM binary is built, not run
        assert elf_machine(work / "out" / "app.elf") == ELF_MACHINE_ARM

    def test_a_profile_for_another_cpu_than_its_compiler_is_refused_before_building(
        self, capsys, work, arm
    ):
        arm.write_text(arm.read_text().replace('cpu = "arm"', 'cpu = "arm64"'))
        code, _, err = gnb(capsys, "config", "out", "-b", cmake_project(work), "-p", arm)
        assert code == 2 and "arm-none-eabi-gcc builds for arm-none-eabi (cpu arm)" in err
        assert not list((work / "out" / "packages").glob("*/BUILD.gn"))  # nothing registered

    def test_changing_the_target_reconfigures_a_package_from_scratch(self, capsys, work, arm):
        project = cmake_project(work)
        gnb(capsys, "config", "out", "-b", project, "-p", arm)
        marker = work / "out" / "packages" / "calc" / "build" / "marker"
        marker.write_text("x")
        (work / "sysroot").mkdir()
        toolchain = work / "arm-tools.toml"
        toolchain.write_text(toolchain.read_text() + f'sysroot = "{work / "sysroot"}"\n')
        assert gnb(capsys, "config", "out", "-b", project, "-p", arm)[0] == 0
        assert not marker.exists()

    @needs_meson
    def test_changing_the_cross_toolchain_reconfigures_a_meson_package_from_scratch(
        self, capsys, work, arm
    ):
        # the record is the *host* machine's compiler (the target's, in meson's words):
        # a cross build's build machine never counts, so it changes with the toolchain
        project = write_native_project(
            work / "app",
            {"mesh": {"files": MESON_MESH, "entry": "meson.build", "exports": MESH_EXPORTS}},
            MESH_MAIN, "[versions.default.deps.mesh]\noptions = { greeting = \"hello\" }\n",
        )
        gnb(capsys, "config", "out", "-b", project, "-p", arm)
        marker = work / "out" / "packages" / "mesh" / "build" / "marker"
        marker.write_text("x")
        toolchain = work / "arm-tools.toml"
        wrapdir = work / "wrap-bin"
        wrapdir.mkdir()
        wrapper = wrapdir / "gcc"  # named for the compiler it is: meson detects by name
        wrapper.write_text('#!/bin/sh\nexec arm-none-eabi-gcc "$@"\n')
        wrapper.chmod(0o755)
        toolchain.write_text(
            f'cc = "{wrapper}"\ncxx = "arm-none-eabi-g++"\nar = "arm-none-eabi-ar"\n'
        )
        assert gnb(capsys, "config", "out", "-b", project, "-p", arm)[0] == 0
        assert not marker.exists()


def probe_project(work, monkeypatch):
    """A CMake package that looks for a library and a pkg-config module, both of which exist
    only on the host: the library in `work/hostlib`, the module via PKG_CONFIG_PATH."""
    host, pc = work / "hostlib", work / "pc"
    host.mkdir()
    pc.mkdir()
    (host / "libfakehost.a").write_bytes(b"!<arch>\n")
    (pc / "fakepc.pc").write_text("Name: fakepc\nDescription: x\nVersion: 1\nLibs: -lfakepc\n")
    monkeypatch.setenv("PKG_CONFIG_PATH", str(pc))
    files = {
        "CMakeLists.txt": "cmake_minimum_required(VERSION 3.19)\nproject(probe C)\n"
        f'find_library(FAKEHOST fakehost PATHS "{host}" NO_DEFAULT_PATH)\n'
        "find_package(PkgConfig QUIET)\npkg_check_modules(FAKEPC QUIET fakepc)\n"
        "add_library(probe STATIC probe.c)\n",
        "probe.c": "int probe(void) { return 1; }\n",
    }
    return write_native_project(
        work / "app", {"probe": {"files": files, "entry": "CMakeLists.txt"}},
        "int main(void) { return 0; }\n",
    )


def probe_results(work) -> tuple[str, str]:
    """What the probe package found: (the library, the pkg-config module)."""
    cache = (work / "out" / "packages" / "probe" / "build" / "CMakeCache.txt").read_text()
    entries = dict(line.split("=", 1) for line in cache.splitlines() if "=" in line)
    found = {key.split(":")[0]: value for key, value in entries.items()}
    return found["FAKEHOST"], found.get("FAKEPC_FOUND", "")


@needs_cmake
@pytest.mark.skipif(shutil.which("pkg-config") is None, reason="pkg-config not installed")
class TestCMakeFindsNothingOnTheHostWhenCrossBuilding:
    def test_a_native_build_finds_host_libraries_and_pkg_config_modules(
        self, capsys, work, monkeypatch
    ):
        gnb(capsys, "config", "out", "-b", probe_project(work, monkeypatch))
        library, module = probe_results(work)
        assert library.endswith("libfakehost.a") and module == "1"

    @needs_arm_gcc
    def test_a_cross_build_finds_neither(self, capsys, work, monkeypatch):
        toolchain = work / "arm-tools.toml"
        toolchain.write_text('prefix = "arm-none-eabi-"\ncc = "gcc"\ncxx = "g++"\nar = "ar"\n')
        profile = work / "arm.toml"
        profile.write_text(
            f'[profile]\nname = "arm"\ntoolchain = "{toolchain}"\nlauncher = ""\n'
            '[platform]\nos = "none"\ncpu = "arm"\n'
        )
        project = probe_project(work, monkeypatch)
        code, _, err = gnb(capsys, "config", "out", "-b", project, "-p", profile)
        assert code == 0, err
        library, module = probe_results(work)
        assert library == "FAKEHOST-NOTFOUND" and module in ("", "0")


    @needs_arm_gcc
    def test_the_cross_toolchains_own_sysroot_is_where_libraries_are_found(
        self, capsys, work, monkeypatch
    ):
        sysroot = work / "tcroot"
        (sysroot / "lib").mkdir(parents=True)
        (sysroot / "lib" / "libontarget.a").write_bytes(b"!<arch>\n")
        (sysroot / "usr" / "lib" / "pkgconfig").mkdir(parents=True)
        (sysroot / "usr" / "lib" / "pkgconfig" / "ontargetpc.pc").write_text(
            "Name: ontargetpc\nDescription: x\nVersion: 1\nLibs: -lontarget\n"
        )
        compiler = work / "armcc"
        compiler.write_text(
            f'#!/bin/sh\n[ "$1" = -print-sysroot ] && {{ echo "{sysroot}"; exit 0; }}\n'
            'exec arm-none-eabi-gcc "$@"\n'
        )
        compiler.chmod(0o755)
        toolchain = work / "arm-tools.toml"
        toolchain.write_text(
            f'cc = "{compiler}"\ncxx = "arm-none-eabi-g++"\nar = "arm-none-eabi-ar"\n'
        )
        profile = work / "arm.toml"
        profile.write_text(
            f'[profile]\nname = "arm"\ntoolchain = "{toolchain}"\nlauncher = ""\n'
            '[platform]\nos = "none"\ncpu = "arm"\n'
        )
        project = probe_project(work, monkeypatch)
        recipe = project / "third_party" / "probe" / "CMakeLists.txt"
        recipe.write_text(
            recipe.read_text()
            + "find_library(ONTARGET ontarget)\npkg_check_modules(ONTARGETPC QUIET ontargetpc)\n"
        )
        code, _, err = gnb(capsys, "config", "out", "-b", project, "-p", profile)
        assert code == 0, err
        cache = (work / "out" / "packages" / "probe" / "build" / "CMakeCache.txt").read_text()
        assert f"ONTARGET:FILEPATH={sysroot}/lib/libontarget.a" in cache
        assert "ONTARGETPC_FOUND:INTERNAL=1" in cache  # and so are its pkg-config files
        assert probe_results(work)[0] == "FAKEHOST-NOTFOUND"  # the host's path is still hidden


    @needs_arm_gcc
    def test_a_sysroot_the_toolchain_declares_reaches_the_compiler_and_the_searches(
        self, capsys, work, monkeypatch
    ):
        compiler_root = subprocess.run(
            ["arm-none-eabi-gcc", "-print-sysroot"], capture_output=True, text=True
        ).stdout.strip()
        sysroot = work / "tcroot"
        (sysroot / "lib").mkdir(parents=True)
        (sysroot / "lib" / "libontarget.a").write_bytes(b"!<arch>\n")
        (sysroot / "include").symlink_to(Path(compiler_root) / "include")
        toolchain = work / "arm-tools.toml"
        toolchain.write_text(
            'prefix = "arm-none-eabi-"\ncc = "gcc"\ncxx = "g++"\nar = "ar"\n'
            f'sysroot = "{sysroot}"\n'
        )
        profile = work / "arm.toml"
        profile.write_text(
            f'[profile]\nname = "arm"\ntoolchain = "{toolchain}"\nlauncher = ""\n'
            '[platform]\nos = "none"\ncpu = "arm"\n'
        )
        project = probe_project(work, monkeypatch)
        recipe = project / "third_party" / "probe" / "CMakeLists.txt"
        recipe.write_text(recipe.read_text() + "find_library(ONTARGET ontarget)\n")
        code, _, err = gnb(capsys, "config", "out", "-b", project, "-p", profile)
        assert code == 0, err
        cache = (work / "out" / "packages" / "probe" / "build" / "CMakeCache.txt").read_text()
        assert f"CMAKE_SYSROOT:UNINITIALIZED={sysroot}" in cache
        assert f"ONTARGET:FILEPATH={sysroot}/lib/libontarget.a" in cache
        assert f'"--sysroot={sysroot}"' in (work / "out" / "toolchain.ninja").read_text()
        assert probe_results(work)[0] == "FAKEHOST-NOTFOUND"


    @needs_arm_gcc
    def test_a_package_toolchain_file_gives_the_compiler_and_the_searches_its_sysroot(
        self, capsys, work
    ):
        compiler_root = subprocess.run(
            ["arm-none-eabi-gcc", "-print-sysroot"], capture_output=True, text=True
        ).stdout.strip()
        sdk = work / "sdk"  # what the package unpacks to
        (sdk / "tcroot" / "lib").mkdir(parents=True)
        (sdk / "tcroot" / "include").symlink_to(Path(compiler_root) / "include")
        project = cmake_project(work)
        recipe = project / "packages" / "s" / "sdk"
        recipe.mkdir(parents=True)
        (recipe / "gnb.toml").write_text(
            'name = "sdk"\nkind = "binary"\n[versions.default]\n'
            f'url = "{sdk}"\n[versions."1.0.0"]\n'
        )
        (recipe / "toolchain.toml").write_text(
            'prefix = "arm-none-eabi-"\ncc = "gcc"\ncxx = "g++"\nar = "ar"\nsysroot = "tcroot"\n'
        )
        profile = work / "arm.toml"
        profile.write_text(
            '[profile]\nname = "arm"\ntoolchain = "@sdk"\nlauncher = ""\n'
            '[platform]\nos = "none"\ncpu = "arm"\n'
        )
        assert gnb(capsys, "config", "out", "-b", project, "-p", profile)[0] == 0
        assert f'"--sysroot={sdk / "tcroot"}"' in (work / "out" / "toolchain.ninja").read_text()
        cache = (work / "out" / "packages" / "calc" / "build" / "CMakeCache.txt").read_text()
        assert f"CMAKE_SYSROOT:UNINITIALIZED={sdk / 'tcroot'}" in cache
        assert f'sysroot = "{sdk / "tcroot"}"' in (work / "out" / ".gn").read_text()


@needs_emcc
class TestEmscripten:
    def test_a_wasm_profile_configures_cmake_packages_for_emscripten(self, capsys, work):
        profile = work / "html.toml"
        profile.write_text(
            '[profile]\nname = "html"\ntoolchain = "emscripten"\nlauncher = ""\n'
            '[platform]\nos = "wasm"\ncpu = "wasm32"\n'
        )
        code, _, err = gnb(capsys, "config", "out", "-b", cmake_project(work), "-p", profile)
        assert code == 0, err
        cache = (work / "out" / "packages" / "calc" / "build" / "CMakeCache.txt").read_text()
        assert "CMAKE_SYSTEM_NAME:UNINITIALIZED=Emscripten" in cache
        assert "CMAKE_C_COMPILER:" in cache and "emcc" in cache

    def test_a_native_cpu_for_the_emscripten_compiler_is_refused(self, capsys, work):
        profile = work / "bad.toml"
        profile.write_text(
            '[profile]\nname = "bad"\ntoolchain = "emscripten"\n'
            '[platform]\nos = "linux"\ncpu = "x64"\n'
        )
        code, _, err = gnb(capsys, "config", "out", "-b", cmake_project(work), "-p", profile)
        assert code == 2 and "wasm32-unknown-emscripten" in err and "targets cpu x64" in err


class TestGNPackage:
    def star_project(self, work, deps="[versions.default.deps.star]\n"):
        return write_native_project(
            work / "app", {"star": {"files": GN_STAR, "exports": 'libs = ["star"]'}},
            STAR_MAIN, deps,
        )

    def test_a_private_config_does_not_reach_the_consumer(self, capsys, work):
        """Only `public_configs` of a GN target are a consumer's: what the package compiles
        itself with (`configs`) stays inside it."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_private") { defines = [ "STAR_PRIVATE=1" ] }\n'
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'static_library("star") {\n  sources = [ "star.c" ]\n'
                '  configs += [ ":star_private" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int star_level(void);\n",
            "star.c": (
                "int star_level(void) {\n"
                "#ifdef STAR_PRIVATE\n  return 7;\n#else\n  return 1;\n#endif\n}\n"
            ),
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": STAR_MAIN,
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        assert "STAR_PRIVATE" not in registered  # the consumer never sees it
        build(capsys, work / "out")
        assert program(work / "out") == "7"  # but the package itself was built with it

    def test_it_is_configured_and_built_on_its_own(self, capsys, work):
        """A GN package has its own build directory now, like a CMake or meson one: its
        `BUILD.gn` is not part of the project's graph, and `gn desc` reports what it needs."""
        root = self.star_project(work)
        gnb(capsys, "config", "out", "-b", root)
        build(capsys, work / "out")
        assert program(work / "out") == "1"
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        assert 'action("star_build")' in registered  # one action runs the package's ninja
        assert (work / "out" / "packages" / "star" / "build" / ".gn").is_file()
        assert (work / "out" / "packages" / "star" / "build" / "build.ninja").is_file()

    def test_a_complete_archive_is_linked_alone(self, capsys, work):
        """A `complete_static_lib` carries its own `source_set` dependencies, so GN links the
        archive by itself. Its registration must not also hand a consumer those objects: the
        archive and an object that is already inside it are one definition, seen twice."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'static_library("star") {\n  complete_static_lib = true\n'
                '  deps = [ ":base" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int star_level(void);\n",
            "base.c": "int star_level(void) { return 3; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": STAR_MAIN,
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        group = registered[registered.index('group("star") {'):]
        assert '":base"' not in group.split("\n}")[0]  # the archive links alone
        assert "base.o" not in group.split("\n}")[0]
        build(capsys, work / "out")  # would be "multiple definition" otherwise
        assert program(work / "out") == "3"

    def test_a_complete_archive_does_not_link_a_group_it_took(self, capsys, work):
        """An aggregating `group` has no objects of its own: all of its dependencies' objects
        are inside the complete archive, so the group must not reach the consumer's link line
        either."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'group("settings") { deps = [ ":base" ] }\n'
                'static_library("star") {\n  complete_static_lib = true\n'
                '  deps = [ ":settings" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int star_level(void);\n",
            "base.c": "int star_level(void) { return 3; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": STAR_MAIN,
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        group = registered[registered.index('group("star") {'):]
        assert '":settings"' not in group.split("\n}")[0]  # the archive links alone
        assert "base.o" not in group.split("\n}")[0]
        build(capsys, work / "out")  # would be "multiple definition" otherwise
        assert program(work / "out") == "3"

    def test_a_complete_archive_keeps_the_requirements_of_what_it_took(
        self, capsys, work
    ):
        """An absorbed source_set's public configs added a define and a link flag to the
        archive; removing the dependency edge keeps them on the archive's consumers."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'config("base_public") { defines = [ "BASE_ONLY=1" ] libs = [ "m" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":base_public" ]\n}\n'
                'static_library("star") {\n  complete_static_lib = true\n'
                '  deps = [ ":base" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int star_level(void);\n",
            "base.c": "int star_level(void) { return 3; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": (
                '#include <stdio.h>\n#include "star.h"\n#ifndef BASE_ONLY\n'
                '#error "a define the absorbed source_set asked for is gone"\n#endif\n'
                'int main(void) { printf("%d\\n", star_level()); return 0; }\n'
            ),
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "3"

    def test_a_group_with_a_dep_outside_the_archive_keeps_only_that_dep(
        self, capsys, work
    ):
        """A `group` aggregates a source_set (inside the archive) and a shared library (not
        inside it): the source_set must leave the group's link deps, while the shared
        library stays a direct dependency."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'config("base_public") { defines = [ "BASE_ONLY=1" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":base_public" ]\n}\n'
                'shared_library("dyn") { sources = [ "dyn.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'group("settings") { deps = [ ":base", ":dyn" ] }\n'
                'static_library("star") {\n  complete_static_lib = true\n'
                '  deps = [ ":settings" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int base_v(void); int dyn_v(void);\n",
            "base.c": "int base_v(void) { return 1; }\n",
            "dyn.c": "int dyn_v(void) { return 2; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": (
                '#include <stdio.h>\n#include "star.h"\n#ifndef BASE_ONLY\n'
                '#error "a define the absorbed source_set asked for is gone"\n#endif\n'
                'int main(void) { printf("%d\\n", base_v() + dyn_v()); return 0; }\n'
            ),
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        group = registered[registered.index('group("star") {'):]
        assert '":dyn"' in group.split("\n}")[0]  # outside the archive: still linked
        assert '":settings"' not in group.split("\n}")[0]
        assert '":base"' not in registered
        build(capsys, work / "out")  # would be "multiple definition of base_v" otherwise
        link = link_of(work)
        assert "libdyn.so" in link and "base.o" not in link

    def test_a_wrapper_archive_with_no_sources_is_absorbed_too(self, capsys, work):
        """A `static_library` with only `deps` builds an empty archive; the complete archive
        beside it already carries every object inside it, so the wrapper must not stay on
        the consumer's link line and drag its source_set back in."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'static_library("wrapper") { deps = [ ":base" ] }\n'
                'static_library("star") {\n  complete_static_lib = true\n'
                '  deps = [ ":wrapper" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int star_level(void);\n",
            "base.c": "int star_level(void) { return 3; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": STAR_MAIN,
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        group = registered[registered.index('group("star") {'):]
        assert '":wrapper"' not in group.split("\n}")[0]
        assert '":base"' not in group.split("\n}")[0]
        build(capsys, work / "out")  # would be "multiple definition of star_level"
        assert program(work / "out") == "3"

    def test_a_complete_archive_keeps_a_dep_that_produces_no_objects(
        self, capsys, work
    ):
        """A dependency that produces a file without compiling objects (here an empty
        `static_library` and a `copy`) is not part of the archive: it stays a direct
        dependency instead of being silently dropped."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'static_library("empty") {}\n'
                'copy("cp") { sources = [ "base.c" ] outputs = [ "$root_out_dir/cp.c" ] }\n'
                'group("settings") { deps = [ ":base", ":empty", ":cp" ] }\n'
                'static_library("star") {\n  complete_static_lib = true\n'
                '  deps = [ ":settings" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int star_level(void);\n",
            "base.c": "int star_level(void) { return 3; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": STAR_MAIN,
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        group = registered[registered.index('group("star") {'):]
        assert '":empty"' in group.split("\n}")[0]
        assert '":cp"' in group.split("\n}")[0]
        assert '":base"' not in group.split("\n}")[0]
        build(capsys, work / "out")
        assert program(work / "out") == "3"

    def test_a_complete_archive_whose_group_keeps_a_shared_library_does_not_repeat_its_objects(
        self, capsys, work
    ):
        """A `group` holds a source_set (inside the archive) and a shared library that links
        that source_set: the shared library stays a direct dependency, but its link deps
        must drop the absorbed source_set, or the consumer gets its object twice."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'shared_library("dyn") { sources = [ "dyn.c" ]\n'
                '  deps = [ ":base" ]\n  public_configs = [ ":star_public" ]\n}\n'
                'group("settings") { deps = [ ":base", ":dyn" ] }\n'
                'static_library("star") {\n  complete_static_lib = true\n'
                '  deps = [ ":settings" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int base_v(void); int dyn_v(void);\n",
            "base.c": "int base_v(void) { return 1; }\n",
            "dyn.c": "extern int base_v(void); int dyn_v(void) { return base_v() + 2; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": (
                '#include <stdio.h>\n#include "star.h"\n'
                'int main(void) { printf("%d\\n", base_v() + dyn_v()); return 0; }\n'
            ),
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 0, err
        link = link_of(work)
        assert "libdyn.so" in link and "base.o" not in link
        build(capsys, work / "out")  # would be "multiple definition of base_v"

    def test_two_complete_archives_sharing_a_source_set_stay_allowed(
        self, capsys, work
    ):
        """Two complete archives both carry the same source_set's object; only one linker
        member is ever taken, so exporting both must not be refused."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'static_library("f1") {\n  complete_static_lib = true\n'
                '  sources = [ "a.c" ]\n  deps = [ ":base" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'static_library("f2") {\n  complete_static_lib = true\n'
                '  sources = [ "b.c" ]\n  deps = [ ":base" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int a_v(void); int b_v(void); int base_v(void);\n",
            "base.c": "int base_v(void) { return 3; }\n",
            "a.c": "extern int base_v(void); int a_v(void) { return base_v() + 1; }\n",
            "b.c": "extern int base_v(void); int b_v(void) { return base_v() + 2; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["f1", "f2"]\n')
        write_files(root, {
            "main.c": (
                '#include <stdio.h>\n#include "star.h"\n'
                'int main(void) { printf("%d\\n", a_v() + b_v()); return 0; }\n'
            ),
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 0, err
        build(capsys, work / "out")
        assert program(work / "out") == "9"

    def test_exporting_an_archive_and_an_object_it_carries_is_refused(
        self, capsys, work
    ):
        """A complete archive already carries its source_set's object; exporting both
        would hand a consumer two definitions of every symbol."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'static_library("star") {\n  complete_static_lib = true\n'
                '  deps = [ ":base" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int base_v(void);\n",
            "base.c": "int base_v(void) { return 1; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star", "base"]\n')
        write_files(root, {
            "main.c": '#include <stdio.h>\n#include "star.h"\n'
                      'int main(void) { printf("%d\\n", base_v()); return 0; }\n',
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 2
        assert "'star'" in err and "'base'" in err and "base.o" in err

    def test_one_export_linking_an_object_twice_is_refused(self, capsys, work):
        """A shared library kept beside the archive, whose own public config names an
        object the archive carries: one export, one definition, twice on the link line."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'config("dyn_public") { libs = [ "${root_out_dir}/obj/base.o" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'shared_library("dyn") { sources = [ "dyn.c" ]\n'
                '  deps = [ ":base" ]\n  public_configs = [ ":dyn_public" ]\n}\n'
                'group("settings") { deps = [ ":base", ":dyn" ] }\n'
                'static_library("star") {\n  complete_static_lib = true\n'
                '  deps = [ ":settings" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int base_v(void); int dyn_v(void);\n",
            "base.c": "int base_v(void) { return 1; }\n",
            "dyn.c": "int dyn_v(void) { return 2; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": '#include "star.h"\nint main(void) { return base_v() + dyn_v(); }\n',
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 2
        assert "export 'star' links obj/base.o twice" in err

    def test_two_exports_sharing_one_source_set_stay_allowed(self, capsys, work):
        """Two archives that both link the same source_set get that object once on a
        consumer's link line (GN dedups the group), so exporting both is fine."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'source_set("core") { sources = [ "core.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'static_library("a") { sources = [ "a.c" ] deps = [ ":core" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'static_library("b") { sources = [ "b.c" ] deps = [ ":core" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int a_v(void); int b_v(void);\n",
            "core.c": "int core_v(void) { return 1; }\n",
            "a.c": "extern int core_v(void); int a_v(void) { return core_v() + 1; }\n",
            "b.c": "extern int core_v(void); int b_v(void) { return core_v() + 2; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["a", "b"]\n')
        write_files(root, {
            "main.c": '#include <stdio.h>\n#include "star.h"\n'
                      'int main(void) { printf("%d\\n", a_v() + b_v()); return 0; }\n',
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 0, err
        build(capsys, work / "out")
        assert program(work / "out") == "5"

    def test_two_labels_mapping_to_one_target_name_are_refused(
        self, capsys, work
    ):
        """`//a:base` and `//:a_base` sanitize to the same GN target name; one would
        silently overwrite the other."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'group("a_base") { public_deps = [ "//a:base" ] }\n'
                'group("star") { public_deps = [ "//:a_base" ] }\n'
            ),
            "include/star.h": "int a_v(void);\n",
            "a/BUILD.gn": (
                'source_set("base") { sources = [ "a.c" ]\n'
                '  public_configs = [ "//:star_public" ]\n}\n'
            ),
            "a/a.c": "int a_v(void) { return 1; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": '#include "star.h"\nint main(void) { return a_v(); }\n',
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 2
        assert "//:a_base" in err and "//a:base" in err and "a_base" in err

    def test_same_named_targets_in_two_subdirectories_stay_two(
        self, capsys, work
    ):
        """A package's targets live in subdirectories (`//a:base`, `//b:base`): both are
        exported and linked, not collapsed into one."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'group("star") { public_deps = [ "//a:base", "//b:base" ] }\n'
            ),
            "include/star.h": "int a_v(void); int b_v(void);\n",
            "a/BUILD.gn": (
                'source_set("base") { sources = [ "a.c" ]\n'
                '  public_configs = [ "//:star_public" ]\n}\n'
            ),
            "a/a.c": "int a_v(void) { return 1; }\n",
            "b/BUILD.gn": (
                'source_set("base") { sources = [ "b.c" ]\n'
                '  public_configs = [ "//:star_public" ]\n}\n'
            ),
            "b/b.c": "int b_v(void) { return 2; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": (
                '#include <stdio.h>\n#include "star.h"\n'
                'int main(void) { printf("%d\\n", a_v() + b_v()); return 0; }\n'
            ),
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        assert 'group("a_base")' in registered and 'group("b_base")' in registered
        build(capsys, work / "out")
        assert program(work / "out") == "3"

    def test_a_source_set_reached_through_two_groups_is_added_once(
        self, capsys, work
    ):
        """Two groups under a complete archive both link one source_set: it is absorbed
        once and its public config is merged once, however many paths reach it."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'config("base_public") { defines = [ "BASE_ONLY=1" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":base_public" ]\n}\n'
                'group("g1") { deps = [ ":base" ] }\n'
                'group("g2") { deps = [ ":base" ] }\n'
                'group("settings") { deps = [ ":g1", ":g2" ] }\n'
                'static_library("star") {\n  complete_static_lib = true\n'
                '  deps = [ ":settings" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int star_level(void);\n",
            "base.c": "int star_level(void) { return 3; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": STAR_MAIN,
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        group = registered[registered.index('group("star") {'):]
        for dep in ('":g1"', '":g2"', '":base"'):
            assert dep not in group.split("\n}")[0]
        assert registered.count("BASE_ONLY") == 1
        build(capsys, work / "out")
        assert program(work / "out") == "3"

    def test_a_very_deep_chain_of_groups_is_absorbed_without_recursion(
        self, capsys, work
    ):
        """`_drop_absorbed` walks the dependency graph on an explicit stack: a thousand
        chained groups under a complete archive configure and build."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        chain = "".join(
            f'group("g{i}") {{ deps = [ ":{"g" + str(i - 1) if i else "base"}" ] }}\n'
            for i in range(1000)
        )
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'source_set("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                + chain +
                'static_library("star") {\n  complete_static_lib = true\n'
                '  deps = [ ":g999" ]\n  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int star_level(void);\n",
            "base.c": "int star_level(void) { return 3; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": STAR_MAIN,
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        group = registered[registered.index('group("star") {'):]
        assert '":g999"' not in group.split("\n}")[0]
        build(capsys, work / "out")
        assert program(work / "out") == "3"

    def test_a_target_does_not_publish_what_a_package_dependency_published(
        self, capsys, work
    ):
        """`public_deps = [ ":star" ]` on a target merges the dependency's public configs
        into it, and the dependency here is another package's registration. Those are the
        registration's requirements, not this package's: declared as this package's
        outputs they were hardlinked into its build directory and linked beside the real
        archives — the same objects twice, from two paths."""
        root = write_project(work / "app", "[versions.default.deps.mesh]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'static_library("star") { sources = [ "star.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int star_level(void);\n",
            "star.c": "int star_level(void) { return 1; }\n",
        })
        write_files(root / "third_party" / "mesh", {
            "BUILD.gn": (
                'gnb_package("star") {}\n'
                'config("mesh_public") { include_dirs = [ "." ] }\n'
                'source_set("mesh") { sources = [ "mesh.c" ]\n'
                '  public_deps = [ ":star" ]\n  public_configs = [ ":mesh_public" ]\n}\n'
                'static_library("libmesh") { deps = [ ":mesh" ]\n'
                '  public_configs = [ ":mesh_public" ]\n}\n'
            ),
            "mesh.h": "int mesh_value(void);\n",
            "mesh.c": (
                '#include "star.h"\nint mesh_value(void) { return star_level() + 1; }\n'
            ),
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        recipe = write_recipe(root / "packages", "mesh", {"1.0.0": ""},
                              url=str(root / "third_party" / "mesh"),
                              extra='[versions.default.exports]\nlibs = ["libmesh"]\n')
        recipe = recipe / "gnb.toml"
        recipe.write_text(
            recipe.read_text() + '[versions."1.0.0".deps.star]\nversion = "1.0.0"\n'
        )
        write_files(root, {
            "main.c": (
                '#include <stdio.h>\n#include "mesh.h"\n'
                'int main(void) { printf("%d\\n", mesh_value()); return 0; }\n'
            ),
            "BUILD.gn": 'gnb_package("mesh") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":mesh" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        registered = (work / "out" / "packages" / "mesh" / "BUILD.gn").read_text()
        # the dependency's files are not this package's outputs, and its requirements
        # are not this package's configs
        assert "packages/mesh/build/packages/" not in registered
        assert str(root / "third_party" / "star" / "include") not in registered
        link = link_of(work)
        libs = next(
            line for line in link.splitlines() if line.startswith("  libs = ")
        )
        assert libs.count("libstar.a") == 1 and libs.count("libmesh.a") == 1
        assert "build/packages/" not in link  # no other package's nested copies
        build(capsys, work / "out")
        assert program(work / "out") == "2"
        assert not (work / "out" / "packages" / "mesh" / "build" / "packages").exists()

    def test_an_archive_absorbs_only_what_it_carries_itself(self, capsys, work):
        """A `complete_static_lib` merges its dependencies' objects; a plain archive does not.
        A package may build both, and the plain one must keep its own link deps even when the
        complete one happens to carry the same objects."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'source_set("core") { sources = [ "core.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
                'static_library("side") { sources = [ "side.c" ]\n'
                '  deps = [ ":core" ]\n  public_configs = [ ":star_public" ]\n}\n'
                'static_library("full") {\n  complete_static_lib = true\n'
                '  deps = [ ":core" ]\n}\n'
            ),
            "include/star.h": "int side_value(void);\n",
            "core.c": "int core_value(void) { return 4; }\n",
            "side.c": (
                "int core_value(void);\nint side_value(void) { return core_value() + 1; }\n"
            ),
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["side"]\n')
        write_files(root, {
            "main.c": (
                '#include <stdio.h>\n#include "star.h"\n'
                'int main(void) { printf("%d\\n", side_value()); return 0; }\n'
            ),
            "BUILD.gn": 'gnb_package("star") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":star" ]\n}\n',
        })
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 0, err
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        group = registered[registered.index('group("side") {'):]
        assert '":core"' in group.split("\n}")[0]  # a plain archive carries no objects
        build(capsys, work / "out")  # "undefined reference to core_value" otherwise
        assert program(work / "out") == "5"

    def test_a_package_dropped_from_the_plan_is_unregistered(self, capsys, work):
        """Its `BUILD.gn` and `.cps` would otherwise keep answering `gnb_package` and
        `gnb_whole_config`, and the project would keep linking a library it no longer has."""
        root = self.star_project(work)
        gnb(capsys, "config", "out", "-b", root)
        build(capsys, work / "out")
        assert program(work / "out") == "1"
        (root / "gnb.toml").write_text('name = "app"\nrepos = ["packages"]\n[versions.default]\n')
        write_files(root, {
            "BUILD.gn": 'executable("app") {\n  sources = [ "main.c" ]\n}\n',
            "main.c": "int main(void) { return 0; }\n",
        })
        code, _, err = gnb(capsys, "build", "out", "-c")
        assert code == 0, err
        assert not (work / "out" / "packages" / "star").exists()
        assert not (work / "out" / "interfaces" / "star").exists()
        build(capsys, work / "out")
        assert program(work / "out") == ""

    def test_a_directory_in_the_output_that_gnb_did_not_register_is_kept(
        self, capsys, work
    ):
        """An output directory may hold files gnb did not write: only what gnb wrote a
        registration into (marked by its `info.gni`) is removed."""
        root = self.star_project(work)
        gnb(capsys, "config", "out", "-b", root)
        recipes = work / "out" / "packages" / "recipes"
        write_files(recipes, {"l/lib/gnb.toml": ""})
        (work / "out" / "packages" / "star" / "info.gni").write_text("")
        (root / "gnb.toml").write_text('name = "app"\nrepos = ["packages"]\n[versions.default]\n')
        write_files(root, {
            "BUILD.gn": 'executable("app") {\n  sources = [ "main.c" ]\n}\n',
            "main.c": "int main(void) { return 0; }\n",
        })
        code, _, err = gnb(capsys, "build", "out", "-c")
        assert code == 0, err
        assert not (work / "out" / "packages" / "star").exists()
        assert not (work / "out" / "interfaces" / "star").exists()
        assert (recipes / "l" / "lib" / "gnb.toml").is_file()

    def test_a_package_whose_source_is_gone_is_named(self, capsys, work):
        root = self.star_project(work)
        gnb(capsys, "config", "out", "-b", root)
        shutil.rmtree(root / "third_party" / "star")
        code, _, err = gnb(capsys, "build", "out")
        assert code == 2 and "star: its source is missing from" in err and "gnb config" in err

    def test_a_consumer_can_link_a_package_library_in_full(self, capsys, work):
        """A GN package's archive is as linkable in full as a CMake one's: the table
        names every static library, exported or not."""
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("star_public") { include_dirs = [ "include" ] }\n'
                'static_library("star") {\n  sources = [ "star.c" ]\n'
                '  public_configs = [ ":star_public" ]\n}\n'
            ),
            "include/star.h": "int star_level(void);\n",
            "star.c": (
                "#include <stdio.h>\n"
                "__attribute__((constructor)) static void reg(void) { puts(\"registered\"); }\n"
                "int star_level(void) { return 1; }\n"
            ),
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": (
                '#include <stdio.h>\n#include "star.h"\n'
                'int main(void) { printf("%d\\n", star_level()); return 0; }\n'
            ),
            "BUILD.gn": (
                'gnb_package("star") {}\n\n'
                'gnb_whole_config("whole") { libs = [ "star:star" ] }\n\n'
                'executable("app") {\n  sources = [ "main.c" ]\n'
                '  deps = [ ":star" ]\n  configs += [ ":whole" ]\n}\n'
            ),
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "registered\n1"
        link = (work / "out" / "obj" / "app.ninja").read_text()
        assert "--whole-archive" in link and "libstar.a" in link

    def test_naming_a_library_no_config_wrote_is_an_error(self, capsys, work):
        root = self.star_project(work)
        build_gn = root / "BUILD.gn"
        build_gn.write_text(
            build_gn.read_text().replace(
                'deps = [ ":star" ]',
                'deps = [ ":star" ]\n  configs += [ ":whole" ]',
            )
            + '\ngnb_whole_config("whole") { libs = [ "star:nope" ] }\n'
        )
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 2 and "no static library 'star:nope'" in err

    def test_package_options_become_gn_arguments_of_its_own_gen(self, capsys, work):
        project = self.star_project(work, "[versions.default.deps.star]\noptions = { star_level = 5 }\n")
        gnb(capsys, "config", "out", "-b", project)
        dotfile = (work / "out" / "packages" / "star" / "build" / ".gn").read_text()
        assert "star_level = 5" in dotfile
        build(capsys, work / "out")
        assert program(work / "out") == "5"

    def test_a_gn_package_on_another_registers_only_its_own_targets(self, capsys, work):
        """A GN package that uses another one has that registration in its own `gn gen`
        (`gnb_package`), and the generated names there (`base_build`, `base_public`) are
        gnb's, not this package's interface: reading them back would both clash with the
        names gnb generates and link the dependency's files a second time."""
        root = write_project(work / "app", "[versions.default.deps.mid]\n")
        source = root / "third_party"
        write_files(source / "base", {
            "BUILD.gn": (
                'config("base_public") { include_dirs = [ "include" ] }\n'
                'static_library("base") {\n  sources = [ "base.c" ]\n'
                '  public_configs = [ ":base_public" ]\n}\n'
            ),
            "include/base.h": "int base_value(void);\n",
            "base.c": "int base_value(void) { return 4; }\n",
        })
        write_files(source / "mid", {
            "BUILD.gn": (
                'gnb_package("base") {}\n'
                'config("mid_public") { include_dirs = [ "include" ] }\n'
                'static_library("mid") {\n  sources = [ "mid.c" ]\n'
                '  public_deps = [ ":base" ]\n  public_configs = [ ":mid_public" ]\n}\n'
            ),
            "include/mid.h": "int mid_value(void);\n",
            "mid.c": '#include <base.h>\nint mid_value(void) { return base_value() + 1; }\n',
        })
        write_recipe(root / "packages", "base", {"1.0.0": ""}, url=str(source / "base"),
                     extra='[versions.default.exports]\nlibs = ["base"]\n')
        write_recipe(root / "packages", "mid", {"1.0.0": ""}, url=str(source / "mid"),
                     extra='[versions.default.exports]\nlibs = ["mid"]\n'
                           '[versions.default.deps.base]\n')
        write_files(root, {
            "main.c": (
                '#include <stdio.h>\n#include "mid.h"\n'
                'int main(void) { printf("%d\\n", mid_value()); return 0; }\n'
            ),
            "BUILD.gn": (
                'gnb_package("base") {}\n\n'
                'gnb_package("mid") {}\n\n'
                'executable("app") {\n  sources = [ "main.c" ]\n'
                '  deps = [\n    ":base",\n    ":mid",\n  ]\n}\n'
            ),
        })
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 0, err
        registered = (work / "out" / "packages" / "mid" / "BUILD.gn").read_text()
        assert 'config("base_public")' not in registered  # the dependency's, not mid's
        interface = (work / "out" / "interfaces" / "mid" / "BUILD.gn").read_text()
        assert "action(" not in interface and "outputs =" not in interface
        assert 'config("base_public")' not in interface  # the dependency's, not mid's
        build(capsys, work / "out")
        assert program(work / "out") == "5"
        assert not (work / "out" / "packages" / "mid" / "build" / "packages").exists()

    def test_editing_its_build_file_regenerates_the_graph_in_one_build(self, capsys, work):
        gnb(capsys, "config", "out", "-b", self.star_project(work))
        build(capsys, work / "out")
        gn = work / "app" / "third_party" / "star" / "BUILD.gn"
        gn.write_text(
            gn.read_text().replace(
                "declare_args() { star_level = 1 }", "declare_args() { star_level = 9 }"
            )
        )
        build(capsys, work / "out")
        assert program(work / "out") == "9"

    def test_editing_its_public_config_refreshes_its_cps_on_build(self, capsys, work):
        root = self.star_project(work)
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        build(capsys, work / "out")
        build_file = root / "third_party" / "star" / "BUILD.gn"
        build_file.write_text(
            build_file.read_text().replace(
                'defines = [ "STAR_LEVEL=$star_level" ]',
                'defines = [ "STAR_LEVEL=$star_level", "EXTRA=7" ]',
            )
        )
        build(capsys, work / "out")
        cps_text = (work / "out" / "packages" / "star" / "cps" / "star.cps").read_text()
        registered = (work / "out" / "packages" / "star" / "BUILD.gn").read_text()
        assert '"EXTRA"' in cps_text and "EXTRA=7" in registered

    def test_the_package_dotfile_names_the_package_not_its_source_directory(
        self, capsys, work
    ):
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        source = work / "source"
        write_files(source, GN_STAR)
        write_recipe(root / "packages", "star", {"1.0.0": ""}, url=str(source),
                     extra='[versions.default.exports]\nlibs = ["star"]\n')
        write_files(root, {
            "main.c": STAR_MAIN,
            "BUILD.gn": 'gnb_package("star") {}\nexecutable("app") { sources = [ "main.c" ] '
                        'deps = [ ":star" ] }\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        dotfile = (work / "out" / "packages" / "star" / "build" / ".gn").read_text()
        assert 'gnb_project_name = "star"' in dotfile
        assert 'gnb_project_name = "source"' not in dotfile
        build(capsys, work / "out")
        assert program(work / "out") == "1"

    def test_a_package_turned_binary_drops_its_stale_registration(self, capsys, work):
        root = self.star_project(work)
        (root / "BUILD.gn").write_text(
            'executable("app") { sources = [ "main.c" ] }\n'
        )
        write_files(root, {"main.c": "int main(void) { return 0; }\n"})
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        recipe = root / "packages" / "s" / "star" / "gnb.toml"
        recipe.write_text(recipe.read_text().replace('kind = "source"', 'kind = "binary"'))
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 0, err
        directory = work / "out" / "packages" / "star"
        assert (directory / "info.gni").is_file()
        assert not (directory / "BUILD.gn").exists()
        assert not (directory / "cps").exists()
        assert not (directory / "pkgconfig").exists()
        assert not (directory / "build").exists()
        assert not (work / "out" / "interfaces" / "star").exists()

    def test_whole_config_names_differ_for_lib_names_that_used_to_collide(
        self, capsys, work
    ):
        root = write_project(work / "app", "[versions.default.deps.star]\n")
        write_files(root / "third_party" / "star", {
            "BUILD.gn": (
                'config("pub") { include_dirs = [ "include" ] }\n'
                'static_library("a-b") { sources = [ "a-b.c" ] public_configs = [ ":pub" ] }\n'
                'static_library("a_b") { sources = [ "a_b.c" ] public_configs = [ ":pub" ] }\n'
                'static_library("c.d") { sources = [ "c.d.c" ] public_configs = [ ":pub" ] }\n'
                'static_library("c+d") { sources = [ "c+d.c" ] public_configs = [ ":pub" ] }\n'
            ),
            "include/star.h": "int f1(void); int f2(void); int f3(void); int f4(void);\n",
            "a-b.c": '#include <stdio.h>\n'
                     '__attribute__((constructor)) static void r1(void) { puts("r1"); }\n'
                     "int f1(void) { return 1; }\n",
            "a_b.c": '#include <stdio.h>\n'
                     '__attribute__((constructor)) static void r2(void) { puts("r2"); }\n'
                     "int f2(void) { return 2; }\n",
            "c.d.c": '#include <stdio.h>\n'
                     '__attribute__((constructor)) static void r3(void) { puts("r3"); }\n'
                     "int f3(void) { return 3; }\n",
            "c+d.c": '#include <stdio.h>\n'
                     '__attribute__((constructor)) static void r4(void) { puts("r4"); }\n'
                     "int f4(void) { return 4; }\n",
        })
        write_recipe(root / "packages", "star", {"1.0.0": ""},
                     url=str(root / "third_party" / "star"),
                     extra='[versions.default.exports]\nlibs = ["a-b", "a_b", "c.d", "c+d"]\n')
        write_files(root, {
            "main.c": '#include <stdio.h>\n#include "star.h"\n'
                      'int main(void) { printf("%d\\n", f1() + f2() + f3() + f4()); return 0; }\n',
            "BUILD.gn": (
                'gnb_package("star") {}\n'
                'gnb_whole_config("whole") { libs = [ "star:a-b", "star:a_b", "star:c.d", '
                '"star:c+d" ] }\n'
                'executable("app") { sources = [ "main.c" ] deps = [ ":star" ] '
                'configs += [ ":whole" ] }\n'
            ),
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "r1\nr2\nr3\nr4\n10"

    def test_gnb_keeps_an_absolute_script_path(self, capsys, work):
        project = TestPackageGni().project(work)
        gni = project / "packages" / "k" / "kit" / "conv.gni"
        absolute = str(work / "kit" / "scripts" / "conv.py")
        gni.write_text(gni.read_text().replace('script = "scripts/conv.py"',
                                               f'script = "{absolute}"'))
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "hello"

    def test_a_project_in_a_directory_with_spaces_builds_and_regenerates(self, capsys, work):
        root = work / "app dir"
        out = work / "out dir"
        write_native_project(
            root, {"star": {"files": GN_STAR, "exports": 'libs = ["star"]'}}, STAR_MAIN
        )
        assert gnb(capsys, "config", out, "-b", root)[0] == 0
        build(capsys, out)
        assert program(out) == "1"
        gn = root / "third_party" / "star" / "BUILD.gn"
        gn.write_text(gn.read_text().replace("star_level = 1", "star_level = 9"))
        build(capsys, out)
        assert program(out) == "9"
    def test_a_dependency_reaches_only_the_targets_that_use_it(self, capsys, work):
        """A package's public flags come through GN (`gnb_package`), target by target: a
        target that does not depend on the package compiles without them. Merging them into
        the project's own config would give them to every target."""
        root = self.star_project(work)
        write_files(root, {
            "main.c": (
                '#include <stdio.h>\n#include "star.h"\n#ifndef STAR_LEVEL\n'
                '#error "a target that uses star must see its defines"\n#endif\n'
                'int main(void) { printf("%d\\n", star_level()); return 0; }\n'
            ),
            "BUILD.gn": (
                'gnb_package("star") {}\n\n'
                'executable("app") { sources = [ "main.c" ] deps = [ ":star" ] }\n'
                'executable("bystander") { sources = [ "bystander.c" ] }\n'
            ),
            "bystander.c": (
                '#ifdef STAR_LEVEL\n#error "a target that does not use star must not see '
                'its defines"\n#endif\nint main(void) { return 0; }\n'
            ),
        })
        write_files(root / "third_party" / "star", {
            "star.c": (
                '#include "star.h"\nint star_level(void) {\n'
                '#ifdef STAR_LEVEL\n  return STAR_LEVEL;\n#else\n  return 0;\n#endif\n}\n'
            )
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        dotfile = (work / "out" / ".gn").read_text()
        assert "STAR_LEVEL" not in dotfile  # the project's config is the profile's alone
        build(capsys, work / "out")
        assert program(work / "out") == "1"  # app: star's defines reached it through GN
        result = subprocess.run([work / "out" / "bystander.elf"], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr  # built, so it compiled without them


class TestProject:
    def test_build_and_clean_need_a_plan_and_a_configured_directory(self, capsys, work):
        assert "run `gnb config` first" in gnb(capsys, "build", "nowhere")[2]
        project = write_native_project(work / "app", {}, "int main(void){return 0;}\n")
        gnb(capsys, "config", "out", "-b", project, "--skip")
        code, _, err = gnb(capsys, "build", "out")
        assert code == 2 and "not configured; run `gnb config` first" in err

    def test_the_project_must_have_a_build_gn(self, capsys, work):
        project = write_native_project(work / "app", {}, "int main(void){return 0;}\n")
        (project / "BUILD.gn").unlink()
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "BUILD.gn not found" in err

    def test_a_package_no_backend_builds_is_named_in_the_error(self, capsys, work):
        project = write_native_project(
            work / "app", {"odd": {"files": {"Makefile": "all:\n"}, "entry": "Makefile"}},
            "int main(void){return 0;}\n",
        )
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "package 'odd': no backend builds it" in err and "Makefile" in err

    def test_config_with_skip_never_runs_a_build_system(self, capsys, work):
        project = write_native_project(
            work / "app", {"calc": {"files": CMAKE_CALC, "entry": "CMakeLists.txt"}}, CALC_MAIN
        )
        gnb(capsys, "config", "out", "-b", project, "--skip")
        # nothing is registered or generated, but the plan's packages each got an info.gni
        assert not list((work / "out" / "packages").glob("*/BUILD.gn"))
        assert not (work / "out" / ".gn").exists()

    def test_config_with_skip_still_writes_what_the_plan_says(self, capsys, work):
        # nothing is configured, so the packages have no targets yet, but the plan is complete
        project = write_native_project(
            work / "app", {"calc": {"files": CMAKE_CALC, "entry": "CMakeLists.txt"}}, CALC_MAIN
        )
        assert gnb(capsys, "config", "out", "-b", project, "--skip")[0] == 0
        info = (work / "out" / "packages" / "calc" / "info.gni").read_text()
        assert 'name = "calc"' in info
        assert not (work / "out" / "packages" / "app" / "info.gni").exists()  # the project: none
        assert not (work / "out" / ".gn").exists()  # the dotfile is configure's own

    def test_the_dotfile_carries_the_profile_and_project_arguments(self, capsys, work):
        project = write_native_project(work / "app", {}, "int main(void){return 0;}\n")
        profile = work / "p.toml"
        profile.write_text(
            '[profile]\nname = "p"\ntoolchain = "host"\nlauncher = ""\n'
            '[configs]\ncflags = ["-Os", "-DQ=\\"x\\""]\n[options]\nPROJ = true\n'
        )
        gnb(capsys, "config", "out", "-b", project, "-p", profile)
        dotfile = (work / "out" / ".gn").read_text()
        assert 'gnb_project_profile = "p"' in dotfile and 'gnb_cc_launcher = ""' in dotfile
        assert 'style_file = ' in dotfile and "styles/gcc.gni" in dotfile
        assert 'cflags = ["-Os", "-DQ=\\"x\\""]' in dotfile and "PROJ = true" in dotfile
        assert gnb(capsys, "build", work / "out")[0] == 0

    def test_project_options_do_not_reach_a_package(self, capsys, work):
        """The project's options (`[versions.default.options]`) are its own (`out/.gn`); a package
        sees only what it is given
        in `[versions.default.deps.<name>.options]`, like a CMake or meson package."""
        project = write_native_project(
            work / "app", {"star": {"files": GN_STAR, "exports": 'libs = ["star"]'}}, STAR_MAIN,
            '[versions.default.deps.star]\noptions = { star_level = 5 }\n[versions.default.options]\nstar_level = 8\n',
        )
        gnb(capsys, "config", "out", "-b", project)
        dotfile = (work / "out" / "packages" / "star" / "build" / ".gn").read_text()
        assert "star_level = 5" in dotfile and "star_level = 8" not in dotfile
        assert "star_level = 8" in (work / "out" / ".gn").read_text()
        build(capsys, work / "out")
        assert program(work / "out") == "5"

    def test_build_reports_the_elapsed_time_on_stderr_and_nothing_on_stdout(self, capsys, work):
        project = write_native_project(work / "app", {}, "int main(void){return 0;}\n")
        gnb(capsys, "config", "out", "-b", project)
        code, out, err = gnb(capsys, "build", work / "out")
        assert code == 0 and out == "" and "[build]" in err

    def test_packages_show_one_line_each_and_the_project_shows_ninjas_output(self, capfd, work):
        project = cmake_project(work)
        assert gnbuild.main(["config", "out", "-b", str(project)]) == 0
        capfd.readouterr()
        assert gnbuild.main(["build", "out"]) == 0
        quiet = capfd.readouterr().err
        assert "building calc (cmake) ✓" in quiet  # a package: one line, its ninja output hidden
        assert "Linking" not in quiet and quiet.count("Entering directory") == 0
        assert "building app (gn) \u2713" in quiet  # the project: one line like a package
        assert gnbuild.main(["clean", "out"]) == 0
        assert "cleaning calc (cmake) ✓" in capfd.readouterr().err
        assert gnbuild.main(["build", "out", "-v"]) == 0
        verbose = capfd.readouterr().err
        # with -v the package's stage heading comes first, then its tool's own output
        assert verbose.index("building calc (cmake)\n") < verbose.index("Entering directory")
        assert verbose.count("Entering directory") >= 2  # also the packages', now shown
        assert "[1/" in verbose  # ninja's own progress, passed through live

    def test_a_failing_compile_fails_the_build_with_status_2(self, capsys, work):
        project = write_native_project(work / "app", {}, "int main(void){ syntax error }\n")
        gnb(capsys, "config", "out", "-b", project)
        code, _, err = gnb(capsys, "build", work / "out")
        # ninja showed the rest itself
        assert code == 2 and "gnb: error: app: ninja failed" in err

    @needs_cmake
    def test_a_failing_package_build_reports_from_the_first_failure(self, capsys, work):
        project = cmake_project(work)
        gnb(capsys, "config", "out", "-b", project)
        (work / "app" / "third_party" / "calc" / "calc.c").write_text("int calc(void) { oops }\n")
        code, _, err = gnb(capsys, "build", work / "out")
        assert code == 2 and "gnb: error: calc: ninja failed:\nFAILED:" in err
        assert "[1/" not in err and "calc.c" in err

    def test_build_honours_the_job_limit_for_the_whole_graph(self, capsys, work, monkeypatch):
        """Eight half-second compiles in a nested CMake build take at least two seconds with -j2."""
        n = 8
        files = {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.19)\nproject(w C)\n"
            "add_library(w STATIC " + " ".join(f"w{i}.c" for i in range(n)) + ")\n"
            "target_include_directories(w PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})\n",
            "w.h": "int w0(void);\n",
            **{f"w{i}.c": f"int w{i}(void){{return {i};}}\n" for i in range(n)},
        }
        slow = work / "bin" / "slowcc"  # a compiler launcher that makes every compile take 0.5 s
        slow.parent.mkdir()
        slow.write_text('#!/bin/sh\nsleep 0.5\nexec "$@"\n')
        slow.chmod(0o755)
        monkeypatch.setenv("PATH", f"{slow.parent}{os.pathsep}{os.environ['PATH']}")
        profile = work / "p.toml"
        profile.write_text('[profile]\nname = "p"\ntoolchain = "host"\nlauncher = "slowcc"\n')
        project = write_native_project(
            work / "app", {"w": {"files": files, "entry": "CMakeLists.txt"}},
            '#include "w.h"\nint main(void){return w0();}\n',
        )
        gnb(capsys, "config", "out", "-b", project, "-p", profile)
        started = time.monotonic()
        assert gnb(capsys, "build", work / "out", "-j", "2")[0] == 0
        assert time.monotonic() - started >= n * 0.5 / 2 - 0.2


def test_output_dir_orders_packages_dependencies_first(tmp_path):
    out = tmp_path / "out"
    project = write_native_project(
        tmp_path / "app",
        {"star": {"files": GN_STAR, "exports": 'libs = ["star"]'}}, STAR_MAIN,
    )
    plan = Plan.create(project, out, cache=tmp_path / "c")
    assert [name for name, _, _ in OutputDir(plan).packages()] == ["star", "app"]
    plan.packages["star"].entry = "Makefile"  # nothing builds it: no backend by entry
    with pytest.raises(GnbError, match="no backend builds it"):
        list(OutputDir(plan).packages())


class TestBinaryPackage:
    """A binary package supplies tools: its `bindirs` are on PATH while gnb runs."""

    def project(self, work):
        tools = work / "tools"
        (tools / "bin").mkdir(parents=True)
        compiler = tools / "bin" / "fake-gcc"
        compiler.write_text("#!/bin/sh\necho arm-none-eabi\n")
        compiler.chmod(0o755)
        recipe = work / "app" / "packages" / "f" / "fake-gcc"
        recipe.mkdir(parents=True)
        (recipe / "gnb.toml").write_text(
            'name = "fake-gcc"\nkind = "binary"\n[versions.default]\n'
            f'url = "{tools}"\n[versions.default.exports]\nbindirs = ["bin"]\n[versions."1.0.0"]\n'
        )
        project = write_native_project(work / "app", {}, "int main(void) { return 0; }\n",
                                       deps="[versions.default.deps.fake-gcc]\n")
        profile = work / "arm.toml"
        profile.write_text(
            '[profile]\nname = "arm"\ntoolchain = "arm-tools.toml"\nlauncher = ""\n'
            '[platform]\nos = "none"\ncpu = "arm"\n'
        )
        (work / "arm-tools.toml").write_text(
            'prefix = "fake-"\ncc = "gcc"\ncxx = "g++"\nar = "ar"\n'
        )
        return project, profile

    def test_config_finds_the_compiler_the_package_provides(self, capsys, work):
        project, profile = self.project(work)
        path = os.environ["PATH"]
        code, _, err = gnb(capsys, "config", "out", "-b", project, "-p", profile)
        assert code == 0, err
        assert os.environ["PATH"] == path

    def test_without_the_package_the_compiler_is_missing(self, capsys, work):
        project, profile = self.project(work)
        (project / "gnb.toml").write_text('name = "app"\nrepos = ["packages"]\n[versions.default]\n')
        code, _, err = gnb(capsys, "config", "out", "-b", project, "-p", profile)
        assert code == 2 and "fake-gcc" in err

    def test_a_bindir_outside_the_package_is_refused(self, capsys, work):
        project, profile = self.project(work)
        recipe = project / "packages" / "f" / "fake-gcc" / "gnb.toml"
        recipe.write_text(recipe.read_text().replace('["bin"]', '["../bin"]'))
        code, _, err = gnb(capsys, "config", "out", "-b", project, "-p", profile)
        assert code == 2 and "bindirs" in err


@needs_gn
@needs_clang
class TestDarwinStyle:
    """Another style, to prove a style is enough: Apple ld has no --start-group, shared
    libraries are `.dylib` and executables have no extension. Only `gn gen` runs (no Apple
    linker here), so the ninja files say what a build would do."""

    def project(self, work):
        root = write_project(work / "app", "[versions.default.deps.x]\n")
        sdk = root / "third_party" / "x"
        # only `gn gen` runs here (no Apple linker), so nothing has to compile
        write_files(sdk, {
            "BUILD.gn": 'static_library("x") {\n  sources = [ "x.c" ]\n}\n',
            "x.c": "int x(void) { return 0; }\n",
            "main.c": "int main(void) { return 0; }\n",
        })
        # a GN package whose target has nothing to build: `gn gen` is all that runs
        write_recipe(root / "packages", "x", {"1.0.0": ""}, url=str(sdk), entry="BUILD.gn")
        write_files(root, {
            "BUILD.gn": 'gnb_package("x") {}\n\n'
                        'executable("app") {\n  sources = [ "main.c" ]\n'
                        '  deps = [ ":x" ]\n}\n',
        })
        toolchain = work / "clang-darwin.toml"
        toolchain.write_text('cc = "clang"\ncxx = "clang++"\nar = "ar"\nstyle = "darwin"\n')
        profile = work / "mac.toml"
        profile.write_text(
            '[profile]\nname = "mac"\ntoolchain = "clang-darwin.toml"\nlauncher = ""\n'
            '[platform]\nos = "mac"\ncpu = "x64"\ntriple = "x86_64-apple-darwin"\n'
        )
        return root, profile

    def test_a_shared_library_is_a_dylib_and_an_executable_has_no_extension(
        self, capsys, work
    ):
        root, profile = self.project(work)
        assert gnb(capsys, "config", "out", "-b", root, "-p", profile)[0] == 0
        toolchain = (work / "out" / "toolchain.ninja").read_text()
        assert ".dylib" in toolchain and "-install_name,@rpath/" in toolchain
        assert ".elf" not in toolchain

    def test_the_whole_archive_spelling_of_this_style_is_force_load(self, capsys, work):
        root, profile = self.project(work)
        self.whole(root, profile, capsys, work)
        assert "-Wl,-force_load" in link_of(work) and "--whole-archive" not in link_of(work)

    def test_a_toolchain_overrides_the_styles_whole_archive_spelling(self, capsys, work):
        """One style serves many linkers: the toolchain says how its own linker spells
        whole-archive, and only that archive is wrapped in it."""
        root, profile = self.project(work)
        toolchain = work / "clang-darwin.toml"
        toolchain.write_text(
            'cc = "clang"\ncxx = "clang++"\nar = "ar"\nstyle = "darwin"\n'
            '[whole_archive]\nbegin = ["-Wl,--whole-archive"]\neach = []\n'
            'end = ["-Wl,--no-whole-archive"]\n'
        )
        self.whole(root, profile, capsys, work)
        link = link_of(work)
        assert "-Wl,--whole-archive" in link and "-Wl,--no-whole-archive" in link
        assert "-Wl,-force_load" not in link  # the style's spelling gave way

    @staticmethod
    def whole(root, profile, capsys, work):
        """A project using one GN package, linking it in full."""
        (root / "BUILD.gn").write_text(
            'gnb_package("x") {}\n\n'
            'gnb_whole_config("whole") { libs = [ "x:x" ] }\n\n'
            'executable("app") {\n  sources = [ "main.c" ]\n'
            '  deps = [ ":x" ]\n  configs += [ ":whole" ]\n}\n'
        )
        assert gnb(capsys, "config", "out", "-b", root, "-p", profile)[0] == 0

    def test_a_style_the_toolchain_file_ships_is_used(self, capsys, work):
        # a plain name is a builtin style; a path is the toolchain file's own .gni
        root, profile = self.project(work)
        style = work / "my-style.gni"
        style.write_text((gnb_resources.styles() / "darwin.gni").read_text())
        toolchain = work / "clang-darwin.toml"
        toolchain.write_text(
            f'cc = "clang"\ncxx = "clang++"\nar = "ar"\nstyle = "{style.name}"\n'
        )
        assert gnb(capsys, "config", "out", "-b", root, "-p", profile)[0] == 0
        assert f'style_file = "{style}"' in (work / "out" / ".gn").read_text()
        toolchain_ninja = (work / "out" / "toolchain.ninja").read_text()
        assert ".dylib" in toolchain_ninja  # the shipped file, not a builtin, decided


class TestPackageGni:
    """A package ships GN files; their templates run the package's own scripts."""

    CONV_PY = (
        "import os, sys\n"
        "text = open(sys.argv[1]).read().strip()\n"
        "name = os.path.basename(sys.argv[2])[:-2]\n"
        "open(sys.argv[2], 'w').write("
        "'const char *%s(void) { return \"%s\"; }\\n' % (name, text))\n"
    )
    CONV_GNI = """template("conv") {
  gnb_action("${target_name}_convert") {
    package = "kit"
    script = "scripts/conv.py"
    sources = [ invoker.src ]
    outputs = [ "$target_gen_dir/" + get_path_info(invoker.src, "name") + ".c" ]
    args = [
      rebase_path(invoker.src, root_build_dir),
      rebase_path(outputs[0], root_build_dir),
    ]
  }
  source_set(target_name) {
    sources = get_target_outputs(":${target_name}_convert")
    deps = [ ":${target_name}_convert" ]
  }
}
"""

    def project(self, work):
        kit = work / "kit"
        write_files(kit, {"scripts/conv.py": self.CONV_PY})
        root = write_project(work / "app", "[versions.default.deps.kit]\n")
        write_files(root / "packages" / "k" / "kit", {
            "gnb.toml": (
                'name = "kit"\nkind = "binary"\n[versions.default]\n'
                f'url = "{kit}"\nscripts = ["${{pkgdir}}/conv.gni"]\n[versions."1.0.0"]\n'
            ),
            "conv.gni": self.CONV_GNI,
        })
        write_files(root, {
            "greeting.txt": "hello\n",
            "main.c": '#include <stdio.h>\nconst char *greeting(void);\n'
                      'int main(void) { puts(greeting()); return 0; }\n',
            "BUILD.gn": 'conv("assets") {\n  src = "greeting.txt"\n}\n'
                        'executable("app") {\n  sources = [ "main.c" ]\n'
                        '  deps = [ ":assets" ]\n}\n',
        })
        return root

    def test_a_template_of_the_package_converts_inputs_that_are_then_compiled(self, capsys, work):
        assert gnb(capsys, "config", "out", "-b", self.project(work))[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "hello"
        assert (work / "out" / "gen" / "greeting.c").is_file()

    def test_a_template_can_ask_for_what_the_plan_says_about_a_package(self, capsys, work):
        gnb(capsys, "config", "out", "-b", self.project(work))
        info = (work / "out" / "packages" / "kit" / "info.gni").read_text()
        assert 'name = "kit"' in info
        assert f'srcdir = "{work / "kit"}"' in info
        assert f'pkgdir = "{work / "app" / "packages" / "k" / "kit"}"' in info
        assert "options = []" in info
        assert not (work / "out" / "packages" / "app" / "info.gni").exists()  # the project: none
        # only the scripts' path names the package; nothing else in the dotfile does
        dotfile = (work / "out" / ".gn").read_text()
        kit_scripts = str(work / "app" / "packages" / "k" / "kit" / "conv.gni")
        assert (
            "kit" not in dotfile
            .replace(f'"{work / "kit"}"', "")
            .replace(kit_scripts, "")
        )
        assert f'gnb_pkg_scripts = ["{kit_scripts}"]' in dotfile

    def test_the_build_is_regenerated_when_the_output_info_changes(self, capsys, work):
        gnb(capsys, "config", "out", "-b", self.project(work))
        info = work / "out" / "packages" / "kit" / "info.gni"
        info.write_text(info.read_text().replace("srcdir", "srcdir "))
        stamp = (work / "out" / "build.ninja.stamp").stat().st_mtime
        os.utime(info, (stamp + 2, stamp + 2))  # newer than gn gen's stamp, not in its tick
        result = subprocess.run(["ninja", "-C", work / "out", "-n"], capture_output=True, text=True)
        assert "Regenerating" in result.stdout

    def test_a_missing_script_file_is_reported_at_config(self, capsys, work):
        project = self.project(work)
        (project / "packages" / "k" / "kit" / "conv.gni").unlink()
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "Unable to load" in err and "conv.gni" in err


LVGL_DEMO = Path(__file__).resolve().parents[2] / "packages" / "l" / "lvgl"
LVGL_SCRIPTS = LVGL_DEMO / "scripts"
LVGL_FILES = ("lvgl_image.gni", "lvgl_font.gni")


class TestLvglTemplates:
    """The demo's `lvgl_image` and `lvgl_font`, which every project with an lvgl package can
    use, with stand-ins for LVGLImage.py and npx that write the arguments they got into the C
    file they produce."""

    IMAGE_PY = (
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "def opt(flag, default=''):\n"
        "    return args[args.index(flag) + 1] if flag in args else default\n"
        "out = pathlib.Path(opt('--output'))\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "name = opt('--name')\n"
        "out.write_text('/* %s */\\nconst int %s = 1;\\n' % (' '.join(args), name))\n"
        "plan = json.loads(pathlib.Path(opt('--plan')).read_text())\n"
        "conf = plan['packages'].get('lvgl', {}).get('options', {}).get("
        "'LV_BUILD_CONF_PATH', '')\n"
        "pathlib.Path(opt('--depfile')).write_text("
        "f'{out}: {conf}\\n' if conf else f'{out}:\\n')\n"
    )
    NPX = (
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "out = pathlib.Path(args[args.index('--output') + 1])\n"
        "name = args[args.index('--lv-font-name') + 1]\n"
        "out.write_text('/* %s */\\nconst int %s = 1;\\n' % (' '.join(args), name))\n"
    )
    LV_CONF = "#define LV_DPI_DEF 200\n#define LV_BIN_DECODER_RAM_LOAD 1\n#define LV_USE_LZ4 1\n"
    BUILD_GN = """gnb_package("lvgl") {
  deps = [ "lvgl" ]
}
lvgl_image("img") {
  inputs = [
    {
      src = "a.png"
      name = "a"
    },
    {
      src = "b.png"
      name = "b"
      format = "I8"
      compress = "NONE"
    },
  ]
  args = {
    format = "RGB565"
    premultiply = true
  }
  deps = [ ":lvgl" ]
}
lvgl_font("fnt") {
  inputs = [
    {
      src = "f.ttf"
      name = "f"
      size = 16
    },
    {
      src = "f.ttf"
      name = "f"
      size = 32
      bpp = 2
      dpi = 160
    },
  ]
  args = {
    bpp = 4
    range = "0x20-0x7F"
  }
  deps = [ ":lvgl" ]
}
executable("app") {
  sources = [ "main.c" ]
  deps = [ ":img", ":fnt" ]
}
"""
    MAIN_C = (
        "#include <stdio.h>\nextern const int a, b, f_16, f_32;\n"
        "int main(void) { printf(\"%d\\n\", a + b + f_16 + f_32); return 0; }\n"
    )

    def configure(
        self, capsys, work, monkeypatch, build_gn=BUILD_GN, files=(), conf=LV_CONF,
        real_image=False,
    ):
        """`gnb config` of a project using the templates; `capsys` is None to run silently."""
        fake = work / "bin"
        write_files(fake, {"npx": self.NPX})
        (fake / "npx").chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
        write_files(work / "lvgl", {"include/lv.h": "\n"})
        root = write_project(work / "app", "[versions.default.deps.lvgl]\n")
        if conf is not None:
            (root / "lv_conf.h").write_text(conf)
            root_toml = root / "gnb.toml"
            root_toml.write_text(
                root_toml.read_text() + "[versions.default.deps.lvgl.options]\n"
                'LV_BUILD_CONF_PATH = "${project_dir}/lv_conf.h"\n'
            )
        # a headers-only GN package stands in for LVGL: its BUILD.gn registers `lvgl`
        write_files(work / "lvgl", {
            "BUILD.gn": 'config("lvgl_public") {\n  include_dirs = [ "include" ]\n}\n'
                        'group("lvgl") {\n  public_configs = [ ":lvgl_public" ]\n}\n',
        })
        recipe = write_recipe(
            root / "packages", "lvgl", {"1.0.0": ""}, url=str(work / "lvgl"),
            extra=(
                'scripts = ["${pkgdir}/lvgl_image.gni", "${pkgdir}/lvgl_font.gni"]\n'
            ),
        )
        for name in LVGL_FILES:
            shutil.copy(LVGL_DEMO / name, recipe / name)
        write_files(recipe / "scripts", {
            "lvgl_font.py": (LVGL_SCRIPTS / "lvgl_font.py").read_text(),
            "lvconf.py": (LVGL_SCRIPTS / "lvconf.py").read_text(),
            "lvgl_image.py": (
                (LVGL_SCRIPTS / "lvgl_image.py").read_text() if real_image else self.IMAGE_PY
            ),
        })
        if real_image:
            for name in ("img_codec.py", "img_pixels.py"):
                shutil.copy(LVGL_SCRIPTS / name, recipe / "scripts" / name)
        write_files(root, {
            "BUILD.gn": build_gn, "main.c": self.MAIN_C, "a.png": "", "b.png": "", "f.ttf": "",
            **dict.fromkeys(files, ""),
        })
        if capsys is None:
            return gnbuild.main(["config", "out", "-b", str(root)]), "", ""
        return gnb(capsys, "config", "out", "-b", root)

    @pytest.fixture
    def out(self, capsys, work, monkeypatch):
        assert self.configure(capsys, work, monkeypatch)[0] == 0
        build(capsys, work / "out")
        return work / "out"

    def generated(self, out, *path):
        return (out / "gen" / Path(*path)).read_text()

    def test_an_input_without_a_key_takes_the_default_of_args(self, out):
        text = self.generated(out, "img", "a.c")
        assert "--format RGB565" in text and "--premultiply" in text

    def test_a_key_of_an_input_overrides_the_default_of_args(self, out):
        text = self.generated(out, "img", "b.c")
        assert "--format I8" in text and "RGB565" not in text and "--premultiply" in text

    def test_every_converted_file_is_compiled_into_the_program(self, out):
        assert program(out) == "4"

    def test_a_default_compression_is_left_to_the_converter(self, out):
        # the wrapper decides from lv_conf.h; it is passed only when asked for explicitly
        assert "--compress" not in self.generated(out, "img", "a.c")
        assert "--compress NONE" in self.generated(out, "img", "b.c")  # asked for explicitly

    def test_without_a_decoder_in_lv_conf_an_image_is_not_compressed(
        self, capsys, work, monkeypatch
    ):
        assert self.configure(capsys, work, monkeypatch, conf="#define LV_DPI_DEF 200\n")[0] == 0
        build(capsys, work / "out")
        assert "--compress" not in self.generated(work / "out", "img", "a.c")

    def test_an_explicit_compression_the_decoder_lacks_is_refused(
        self, capfd, work, monkeypatch
    ):
        build_gn = self.BUILD_GN.replace('compress = "NONE"', 'compress = "RLE"')
        assert self.configure(None, work, monkeypatch, build_gn, real_image=True)[0] == 0
        capfd.readouterr()
        assert gnbuild.main(["build", "out"]) == 2
        assert "RLE needs LV_USE_RLE=1" in capfd.readouterr().err

    def test_a_font_gets_the_defaults_and_its_own_bpp_and_the_dpi_of_lv_conf(self, out):
        small = self.generated(out, "fnt", "f_16.c")
        assert "--bpp 4 --range 0x20-0x7F" in small and "--no-compress" in small
        assert "--size 20" in small  # 16 at 160 DPI is 20 px at LV_DPI_DEF 200
        big = self.generated(out, "fnt", "f_32.c")
        assert "--bpp 2" in big and "--size 32" in big  # dpi = 160 keeps the size as given

    def test_changing_lv_conf_converts_again_and_nothing_else_does(
        self, capsys, work, monkeypatch, out
    ):
        ninja = ["ninja", "-C", str(out), "-n"]
        assert "no work to do" in subprocess.run(ninja, capture_output=True, text=True).stdout
        (work / "app" / "lv_conf.h").write_text(self.LV_CONF.replace("200", "260"))
        assert "ACTION" in subprocess.run(ninja, capture_output=True, text=True).stdout
        build(capsys, out)
        assert "--size 26" in self.generated(out, "fnt", "f_16.c")

    def test_the_tool_is_run_through_npx_without_asking(self, out):
        text = self.generated(out, "fnt", "f_16.c")
        assert text.startswith("/* --loglevel=warn --yes lv_font_conv@")

    @pytest.mark.parametrize(
        "template, first, second",
        [
            (
                "lvgl_image", 'src = "x/a.png"\n      name = "a"',
                'src = "y/a.png"\n      name = "a"',
            ),
            ("lvgl_font", 'src = "f.ttf"\n      name = "a"\n      size = 8',
             'src = "f.ttf"\n      name = "a"\n      size = 8'),
        ],
    )
    def test_two_inputs_with_the_same_symbol_are_refused(
        self, capsys, work, monkeypatch, template, first, second
    ):
        build_gn = (
            f'{template}("dup") {{\n  inputs = [\n    {{\n      {first}\n    }},\n'
            f"    {{\n      {second}\n    }},\n  ]\n}}\n"
        )
        code, _, err = self.configure(
            capsys, work, monkeypatch, build_gn, ("x/a.png", "y/a.png")
        )
        assert code == 2 and f'{template}("dup")' in err and "used twice" in err

    def test_an_input_without_a_name_is_refused(self, capsys, work, monkeypatch):
        build_gn = (
            'lvgl_image("bad") {\n  inputs = [\n    {\n      src = "a.png"\n    },\n'
            "  ]\n}\n"
        )
        code, _, err = self.configure(capsys, work, monkeypatch, build_gn)
        assert code == 2 and "every input needs src and name" in err

    def test_a_name_that_is_not_a_c_symbol_is_refused_when_converting(
        self, capfd, work, monkeypatch
    ):
        build_gn = self.BUILD_GN.replace('name = "a"', 'name = "1bad"')
        assert self.configure(None, work, monkeypatch, build_gn, real_image=True)[0] == 0
        capfd.readouterr()
        assert gnbuild.main(["build", "out"]) == 2
        assert "'1bad' is not a valid C symbol" in capfd.readouterr().err

    def test_a_missing_npx_is_named(self, capfd, work, monkeypatch):
        assert self.configure(None, work, monkeypatch)[0] == 0
        tools = work / "tools"  # what a build needs, and no npx
        tools.mkdir()
        for tool in ("ninja", "gn", "cc", "c++", "ar"):
            if shutil.which(tool):
                (tools / tool).symlink_to(shutil.which(tool))
        monkeypatch.setenv("PATH", str(tools))
        capfd.readouterr()
        assert gnbuild.main(["build", "out"]) == 2
        assert "npx not found" in capfd.readouterr().err


class TestPrebuiltLibrary:
    """`kind = "library"`: files that are already built, described by a `BUILD.gn`.

    Nothing runs for it: no entry, no configure, no `gn gen` of its own. The package ships a
    `BUILD.gn` beside its recipe, and `gnb config` translates its variables and writes it to
    `<out>/packages/<name>/BUILD.gn`.
    """

    HEADER = (
        "#ifndef VENDOR_H\n#define VENDOR_H\nint vendor_value(void);\n"
        "#ifndef VENDOR_STATIC\n#error \"a define did not reach the consumer\"\n"
        "#endif\n#endif\n"
    )
    MAIN = (
        '#include <stdio.h>\n#include "vendor.h"\n'
        'int main(void) { printf("%d\\n", vendor_value()); return 0; }\n'
    )
    # one SDK of two libraries that need each other; a consumer of either links both
    BUILD_GN = """config("vendor_public") {
  include_dirs = [ "${srcdir}/include" ]
  defines = [ "VENDOR_STATIC" ]
  libs = [ "${srcdir}/lib/libvendor.a", "${srcdir}/lib/libhelper.a" ]
}

config("helper_public") {
  include_dirs = [ "${srcdir}/include" ]
  defines = [ "VENDOR_STATIC" ]
  libs = [ "${srcdir}/lib/libhelper.a", "${srcdir}/lib/libvendor.a" ]
}

group("vendor") {
  public_configs = [ ":vendor_public" ]
}

group("helper") {
  public_configs = [ ":helper_public" ]
}

group("default") {
  public_deps = [ ":vendor", ":helper" ]
}
"""

    def sdk(self, work):
        """A vendor SDK on disk: libvendor.a needs libhelper.a, so the order matters."""
        sdk = work / "sdk"
        write_files(sdk, {
            "include/vendor.h": self.HEADER,
            "h.c": "int helper_value(void) { return 40; }\n",
            "v.c": (
                "int helper_value(void);\nint vendor_value(void) { return helper_value() + 2; }\n"
            ),
        })
        for source, library in (("h.c", "helper"), ("v.c", "vendor")):
            subprocess.run(["cc", "-c", sdk / source, "-o", sdk / f"{library}.o"], check=True)
            (sdk / "lib").mkdir(exist_ok=True)
            archive = sdk / "lib" / f"lib{library}.a"
            subprocess.run(["ar", "rcs", archive, sdk / f"{library}.o"], check=True)
        return sdk

    def project(self, work, build_gn=None):
        sdk = self.sdk(work)
        root = write_project(work / "app", "[versions.default.deps.vendor]\n")
        write_files(root / "packages" / "v" / "vendor", {
            "gnb.toml": (
                'name = "vendor"\nkind = "library"\n'
                f'[versions.default]\nurl = "{sdk}"\n[versions."1.0.0"]\n'
            ),
            "BUILD.gn": self.BUILD_GN if build_gn is None else build_gn,
        })
        write_files(root, {
            "main.c": self.MAIN,
            "BUILD.gn": 'gnb_package("vendor") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":vendor" ]\n}\n',
        })
        return root

    def test_the_packages_build_gn_is_translated_and_registered(self, capsys, work):
        """No entry, no `gn gen`: the file is copied with its variables replaced."""
        project = self.project(work)
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        registered = (work / "out" / "packages" / "vendor" / "BUILD.gn").read_text()
        assert "${srcdir}" not in registered
        assert f'libs = [ "{work / "sdk" / "lib" / "libvendor.a" }"' in registered
        assert "VENDOR_STATIC" in registered
        assert (work / "out" / "packages" / "vendor" / "build" / ".gn").is_file()
        build(capsys, work / "out")
        assert program(work / "out") == "42"  # vendor_value() needs helper_value()

    def test_naming_one_library_still_links_the_ones_it_needs(self, capsys, work):
        project = self.project(work)
        build_gn = project / "BUILD.gn"
        build_gn.write_text(
            build_gn.read_text().replace(
                'gnb_package("vendor") {}', 'gnb_package("vendor") {\n  deps = [ "vendor" ]\n}'
            )
        )
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "42"  # libvendor.a alone leaves helper_value undefined

    def test_the_order_of_the_libraries_does_not_matter_to_the_link(self, capsys, work):
        # GN links static libraries inside a --start-group, so mutual references resolve
        reversed_libs = self.BUILD_GN.replace(
            'libs = [ "${srcdir}/lib/libvendor.a", "${srcdir}/lib/libhelper.a" ]',
            'libs = [ "${srcdir}/lib/libhelper.a", "${srcdir}/lib/libvendor.a" ]',
        )
        project = self.project(work, build_gn=reversed_libs)
        assert gnb(capsys, "config", "out", "-b", project)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "42"

    def test_an_unknown_variable_is_refused_at_config(self, capsys, work):
        project = self.project(
            work, build_gn='group("default") {\n  libs = [ "${nope}/x.a" ]\n}\n'
        )
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "${nope}" in err and "${srcdir}" in err

    def test_a_library_package_needs_the_build_file(self, capsys, work):
        project = self.project(work)
        (project / "packages" / "v" / "vendor" / "BUILD.gn").unlink()
        code, _, err = gnb(capsys, "config", "out", "-b", project)
        assert code == 2 and "is described by a BUILD.gn beside its recipe" in err

    def test_headers_only_needs_no_libraries(self, capsys, work):
        sdk = self.sdk(work)
        root = write_project(work / "app", "[versions.default.deps.vendor]\n")
        write_files(root / "packages" / "v" / "vendor", {
            "gnb.toml": (
                'name = "vendor"\nkind = "library"\n'
                f'[versions.default]\nurl = "{sdk}"\n[versions."1.0.0"]\n'
            ),
            "BUILD.gn": (
                'config("vendor_public") {\n'
                '  include_dirs = [ "${srcdir}/include" ]\n  defines = [ "VENDOR_STATIC" ]\n}\n'
                'group("vendor") { public_configs = [ ":vendor_public" ] }\n'
                'group("default") { public_deps = [ ":vendor" ] }\n'
            ),
        })
        write_files(root, {
            "main.c": '#include <stdio.h>\n#include "vendor.h"\n'
                      'int main(void) { puts("hdr"); return 0; }\n',
            "BUILD.gn": 'gnb_package("vendor") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":vendor" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "hdr"

    def test_clean_and_build_leave_the_sdk_alone(self, capsys, work):
        project = self.project(work)
        gnb(capsys, "config", "out", "-b", project)
        build(capsys, work / "out")
        assert gnb(capsys, "clean", work / "out")[0] == 0
        assert (work / "sdk" / "lib" / "libvendor.a").is_file()

    def test_a_dependency_packages_targets_are_not_this_packages_components(
        self, capsys, work
    ):
        """`gnb_package("base")` puts `base`'s registration on the graph as forwarding
        groups: those are gnb's, not this package's components in its `.cps`."""
        sdk = self.sdk(work)
        root = write_project(work / "app", "[versions.default.deps.vendor]\n")
        write_files(root / "third_party" / "base", {
            "BUILD.gn": (
                'config("base_public") { include_dirs = [ "include" ] }\n'
                'static_library("base") { sources = [ "base.c" ]\n'
                '  public_configs = [ ":base_public" ]\n}\n'
            ),
            "include/base.h": "int base_v(void);\n",
            "base.c": "int base_v(void) { return 4; }\n",
        })
        write_recipe(root / "packages", "base", {"1.0.0": ""},
                     url=str(root / "third_party" / "base"),
                     extra='[versions.default.exports]\nlibs = ["base"]\n')
        write_files(root / "packages" / "v" / "vendor", {
            "gnb.toml": (
                'name = "vendor"\nkind = "library"\n'
                f'[versions.default]\nurl = "{sdk}"\n'
                '[versions."1.0.0".deps.base]\nversion = "1.0.0"\n'
            ),
            "BUILD.gn": (
                'gnb_package("base") {}\n'
                'config("vendor_public") {\n  include_dirs = [ "${srcdir}/include" ]\n'
                '  libs = [ "${srcdir}/lib/libvendor.a" ]\n}\n'
                'group("vendor") { public_configs = [ ":vendor_public" ]\n'
                '  deps = [ ":base" ] }\n'
                'group("default") { public_deps = [ ":vendor" ] }\n'
            ),
        })
        write_files(root, {
            "main.c": self.MAIN,
            "BUILD.gn": 'gnb_package("vendor") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":vendor" ]\n}\n',
        })
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 0, err
        cps_text = (work / "out" / "packages" / "vendor" / "cps" / "vendor.cps").read_text()
        document = json.loads(cps_text)
        components = document["components"]
        assert set(components) == {"vendor", "default"}
        assert "out/packages" not in cps_text and "out/interfaces" not in cps_text

    def test_two_exports_linking_one_object_are_refused(self, capsys, work):
        """A prebuilt package names object files directly; two exported components naming
        the same one would define its symbols twice."""
        sdk = work / "sdk"
        write_files(sdk, {
            "include/vendor.h": "int vendor_value(void);\n",
            "vendor.c": "int vendor_value(void) { return 7; }\n",
        })
        subprocess.run(["cc", "-c", sdk / "vendor.c", "-o", sdk / "vendor.o"], check=True)
        root = write_project(work / "app", "[versions.default.deps.vendor]\n")
        write_files(root / "packages" / "v" / "vendor", {
            "gnb.toml": (
                'name = "vendor"\nkind = "library"\n'
                f'[versions.default]\nurl = "{sdk}"\n[versions."1.0.0"]\n'
            ),
            "BUILD.gn": (
                'config("a_public") {\n  include_dirs = [ "${srcdir}/include" ]\n'
                '  libs = [ "${srcdir}/vendor.o" ]\n}\n'
                'config("b_public") {\n  libs = [ "${srcdir}/vendor.o" ]\n}\n'
                'group("a") { public_configs = [ ":a_public" ] }\n'
                'group("b") { public_configs = [ ":b_public" ] }\n'
                'group("default") { public_deps = [ ":a", ":b" ] }\n'
            ),
        })
        write_files(root, {
            "main.c": self.MAIN,
            "BUILD.gn": 'gnb_package("vendor") {}\n\nexecutable("app") {\n'
                        '  sources = [ "main.c" ]\n  deps = [ ":vendor" ]\n}\n',
        })
        code, _, err = gnb(capsys, "config", "out", "-b", root)
        assert code == 2
        assert "'a'" in err and "'b'" in err and "vendor.o" in err

    def test_a_cmake_package_finds_a_prebuilt_package_through_find_package(
        self, capsys, work
    ):
        """A prebuilt package writes a `.cps` like any other: CMake's `find_package`
        reads the vendor's include directory, define and both libraries from it."""
        sdk = self.sdk(work)
        root = write_project(work / "app", "[versions.default.deps.calc]\n")
        write_files(root / "packages" / "v" / "vendor", {
            "gnb.toml": (
                'name = "vendor"\nkind = "library"\n'
                f'[versions.default]\nurl = "{sdk}"\n[versions."1.0.0"]\n'
                '[versions.default.exports]\nlibs = ["vendor"]\n'
            ),
            "BUILD.gn": self.BUILD_GN,
        })
        calc_src = root / "third_party" / "calc"
        write_files(calc_src, {
            "CMakeLists.txt": (
                "cmake_minimum_required(VERSION 3.19)\nproject(calc C)\n"
                "find_package(vendor REQUIRED)\n"
                "add_library(calc STATIC calc.c)\n"
                "target_link_libraries(calc PUBLIC vendor::vendor)\n"
            ),
            "calc.c": '#include "vendor.h"\nint calc(void) { return vendor_value(); }\n',
        })
        write_recipe(root / "packages", "calc", {"1.0.0": {"deps": {"vendor": "1.0.0"}}},
                     url=str(calc_src), entry="CMakeLists.txt",
                     extra='[versions.default.exports]\nlibs = ["calc"]\n')
        write_files(root, {
            "main.c": "#include <stdio.h>\nint calc(void);\n"
                      'int main(void) { printf("%d\\n", calc()); return 0; }\n',
            "BUILD.gn": 'gnb_package("vendor") {}\ngnb_package("calc") {}\n'
                        'executable("app") {\n  sources = [ "main.c" ]\n'
                        '  deps = [ ":calc" ]\n}\n',
        })
        assert gnb(capsys, "config", "out", "-b", root)[0] == 0
        build(capsys, work / "out")
        assert program(work / "out") == "42"  # vendor_value() needs helper_value()
