import pytest

from gnbuild import GnbError
from gnbuild.backends.toolchain import check_target
from gnbuild.plan import Plan, target, tomlparse
from gnbuild.plan.nodes import ProfileNode
from gnbuild.plan.target import Target
from gnbuild.plan.toolchain import Toolchain

from .conftest import write_project


@pytest.mark.parametrize(
    "machine, expected",
    [
        ("x86_64-linux-gnu", ("x64", "linux")),
        ("x86_64-pc-linux-gnu", ("x64", "linux")),
        ("aarch64-linux-android21", ("arm64", "android")),
        ("arm-none-eabi", ("arm", "none")),
        ("thumbv7m-none-unknown-eabi", ("arm", "none")),
        ("arm-none-linux-gnueabihf", ("arm", "linux")),  # "none" is the vendor here
        ("x86_64-w64-mingw32", ("x64", "win")),
        ("arm64-apple-darwin23.0", ("arm64", "mac")),
        ("riscv64-unknown-elf", ("riscv64", "none")),
        ("i686-pc-linux-gnu", ("x86", "linux")),
        ("mips64el-linux-gnuabi64", ("mips64el", "linux")),
        ("wasm32-unknown-emscripten", ("wasm32", "wasm")),
        ("unheard-of", (None, None)),
    ],
)
def test_machine_strings_are_classified_in_gn_terms(machine, expected):
    assert target.classify(machine) == expected


def _old_style(tmp_path):
    path = tmp_path / "old.toml"
    path.write_text('[profile]\nname = "old"\ntarget_os = "linux"\ntarget_cpu = "x64"\n')
    return path


def profile(tmp_path, body, name="p.toml"):
    path = tmp_path / name
    path.write_text(f'[profile]\nname = "p"\n[platform]\n{body}\n')
    return path


class TestProfileFields:
    def test_a_cross_profile_carries_its_target(self, tmp_path):
        loaded = tomlparse.load_profile(profile(
            tmp_path, 'os = "none"\ncpu = "arm"\ntriple = "thumbv7m-none-eabi"'
        ))
        assert loaded.target == Target("none", "arm", "thumbv7m-none-eabi")

    def test_a_native_profile_has_no_target(self, tmp_path):
        loaded = tomlparse.load_profile(profile(tmp_path, ""))
        assert loaded.target == Target() and not loaded.target.cross

    def test_a_sysroot_belongs_to_the_toolchain_not_the_profile(self, tmp_path):
        with pytest.raises(GnbError, match=r"unknown field\(s\) in \[platform\]: sysroot"):
            tomlparse.load_profile(profile(tmp_path, 'os = "linux"\ncpu = "arm64"\nsysroot = "sr"'))

    @pytest.mark.parametrize(
        "body, message",
        [
            ('os = "linux"', "must be given together"),
            ('cpu = "x64"', "must be given together"),
            ('triple = "arm-none-eabi"', "needs os and cpu"),
            ('os = "plan9"\ncpu = "x64"', "os 'plan9' is not supported"),
            ('os = "linux"\ncpu = "z80"', "cpu 'z80' is not supported"),
            ('os = "none"\ncpu = "x64"\ntriple = "thumbv7m-none-eabi"', "is for cpu 'arm'"),
            ('os = "win"\ncpu = "x64"\ntriple = "x86_64-linux-gnu"', "is for os 'linux'"),
            ('os = "linux"\ncpu = "x64"\ntriple = "not a triple"', "invalid triple"),
            ('os = 3', "must be a string"),
        ],
    )
    def test_inconsistent_targets_are_refused(self, tmp_path, body, message):
        with pytest.raises(GnbError, match=message):
            tomlparse.load_profile(profile(tmp_path, body))

    def test_the_old_spelling_in_profile_is_an_unknown_field(self, tmp_path):
        with pytest.raises(GnbError, match="unknown field.*target_os"):
            tomlparse.load_profile(_old_style(tmp_path))

    def test_unknown_platform_fields_are_refused(self, tmp_path):
        with pytest.raises(GnbError, match=r"unknown field\(s\) in \[platform\]: endian"):
            tomlparse.load_profile(profile(tmp_path, 'os = "linux"\ncpu = "x64"\nendian = "big"'))

    def test_the_target_is_recorded_in_the_plan(self, tmp_path):
        project = tmp_path / "app"
        write_project(project, "")
        path = profile(tmp_path, 'os = "none"\ncpu = "arm"')
        plan = Plan.create(project, tmp_path / "out", path, cache=tmp_path / "c")
        plan.write()
        assert Plan.load(tmp_path / "out").profile.cross


def fake_compiler(tmp_path, machine, fail_on_target=False, **fields):
    """A toolchain whose compiler script answers `machine` to -dumpmachine."""
    script = tmp_path / "fakecc"
    refuse = 'case "$*" in *--target=*) echo "unknown argument: --target" >&2; exit 1;; esac\n'
    script.write_text(f"#!/bin/sh\n{refuse if fail_on_target else ''}echo {machine}\n")
    script.chmod(0o755)
    return Toolchain("t", cc=str(script), cxx="x", ar="x", **fields)


def node(toolchain, target=Target()):
    return ProfileNode(path="p", name="p", launcher="", target=target, toolchain=toolchain)


class TestToolchainMatch:
    def test_a_compiler_for_the_targeted_machine_is_accepted(self, tmp_path):
        check_target(node(fake_compiler(tmp_path, "arm-none-eabi"), Target("none", "arm")), tmp_path)

    def test_a_compiler_for_another_cpu_is_refused(self, tmp_path):
        message = r"builds for x86_64-linux-gnu \(cpu x64\).*targets cpu arm64"
        with pytest.raises(GnbError, match=message):
            check_target(
                node(fake_compiler(tmp_path, "x86_64-linux-gnu"), Target("linux", "arm64")),
                tmp_path,
            )

    def test_a_compiler_for_another_os_is_refused(self, tmp_path):
        with pytest.raises(GnbError, match=r"\(os none\).*targets os linux"):
            check_target(
                node(fake_compiler(tmp_path, "arm-none-eabi"), Target("linux", "arm")), tmp_path
            )

    def test_a_toolchain_with_a_sysroot_needs_a_profile_that_names_a_target(self, tmp_path):
        toolchain = fake_compiler(tmp_path, "x", sysroot=str(tmp_path))
        with pytest.raises(GnbError, match="sets a sysroot.*no \\[platform\\]"):
            check_target(node(toolchain), tmp_path / "out")

    def test_a_native_profile_needs_a_native_compiler(self, tmp_path):
        host_cpu = target.host()[0]
        other = "aarch64-linux-gnu" if host_cpu != "arm64" else "x86_64-linux-gnu"
        with pytest.raises(GnbError, match="builds for the host|so it builds for"):
            check_target(node(fake_compiler(tmp_path, other)), tmp_path)

    def test_the_triple_is_passed_to_the_compiler_when_asking(self, tmp_path):
        with pytest.raises(GnbError, match="only for clang-style compilers"):
            check_target(
                node(
                    fake_compiler(tmp_path, "arm-none-eabi", fail_on_target=True),
                    Target("none", "arm", "thumbv7m-none-eabi"),
                ),
                tmp_path,
            )

    def test_machines_that_are_not_recognised_are_not_judged(self, tmp_path):
        check_target(
            node(fake_compiler(tmp_path, "mystery"), Target("none", "arm")), tmp_path
        )

    def test_a_style_the_gn_templates_do_not_have_is_refused(self, tmp_path):
        with pytest.raises(
            GnbError, match=r"toolchain t: unknown style 'nonesuch' \(darwin, gcc\)"
        ):
            check_target(node(fake_compiler(tmp_path, "x", style="nonesuch")), tmp_path)

    def test_a_sysroot_must_exist_by_the_time_the_toolchain_is_used(self, tmp_path):
        toolchain = fake_compiler(tmp_path, "x", sysroot=str(tmp_path / "nowhere"))
        with pytest.raises(GnbError, match="toolchain t: sysroot not found"):
            check_target(node(toolchain, Target("none", "arm")), tmp_path / "out")


class TestTarget:
    def test_a_target_is_cross_when_it_names_an_os(self):
        assert Target("none", "arm").cross and not Target().cross

    def test_the_build_systems_spellings_come_from_the_target(self):
        target = Target("mac", "arm64")
        assert (target.os_info.cmake, target.os_info.meson) == ("Darwin", "darwin")
        assert (target.cpu_info.cmake, target.cpu_info.meson) == ("aarch64", "aarch64")

    def test_the_plan_gives_it_back_as_it_was_written(self, tmp_path):
        project = tmp_path / "app"
        write_project(project, "")
        path = profile(tmp_path, 'os = "none"\ncpu = "arm"\ntriple = "thumbv7m-none-eabi"')
        Plan.create(project, tmp_path / "out", path, cache=tmp_path / "c").write()
        assert Plan.load(tmp_path / "out").profile.target == Target(
            "none", "arm", "thumbv7m-none-eabi"
        )

    @pytest.mark.parametrize(
        "data",
        [
            {"os": "none", "cpu": "arm"},  # triple missing
            {"os": "none", "cpu": "arm", "triple": "", "endian": "big"},
            {"os": "beos", "cpu": "arm", "triple": ""},
            {"os": "none", "cpu": "z80", "triple": ""},
            {"os": 1, "cpu": "arm", "triple": ""},
            "none-arm",
        ],
    )
    def test_a_target_in_a_generated_plan_is_checked(self, data):
        with pytest.raises(GnbError, match="invalid generated"):
            Target.from_json(data, "profile")
