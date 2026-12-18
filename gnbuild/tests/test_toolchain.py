import pytest

from gnbuild import GnbError, resources
from gnbuild.backends.toolchain import compiler_sysroot
from gnbuild.plan import Plan, tomlparse
from gnbuild.plan.toolchain import Toolchain

from .conftest import write_project, write_recipe

TABLE = {"prefix": "arm-", "cc": "gcc", "cxx": "g++", "ar": "ar"}


@pytest.mark.parametrize(
    "preset", sorted(p.stem for p in resources.builtin_toolchains().glob("*.toml"))
)
def test_every_builtin_toolchain_is_complete_and_has_its_style(preset):
    file = resources.builtin_toolchains() / f"{preset}.toml"
    toolchain = Toolchain.from_table(preset, tomlparse.load_toolchain(file))
    assert (resources.styles() / f"{toolchain.style}.gni").is_file()


@pytest.mark.parametrize(
    "preset", sorted(p.stem for p in resources.builtin_toolchains().glob("*.toml"))
)
def test_a_builtin_toolchain_takes_the_styles_whole_archive_spelling(preset):
    """The style decides (it sees the target's os); a builtin toolchain only overrides it
    when its linker differs from what the style assumes for that target."""
    file = resources.builtin_toolchains() / f"{preset}.toml"
    assert Toolchain.from_table(preset, tomlparse.load_toolchain(file)).whole_archive is None


class TestToolchain:
    def test_a_table_gets_the_defaults_for_what_it_leaves_out(self):
        toolchain = Toolchain.from_table("t", {"cc": "a", "cxx": "b", "ar": "c"})
        assert (toolchain.style, toolchain.prefix, toolchain.sysroot) == ("gcc", "", "")

    @pytest.mark.parametrize(
        "table, missing",
        [
            ({}, "cc, cxx, ar"),
            ({"cc": "a", "cxx": "b"}, "ar"),
            ({"cc": "a", "cxx": "", "ar": "c"}, "cxx"),
        ],
    )
    def test_the_three_tools_are_required(self, table, missing):
        with pytest.raises(GnbError, match=f"toolchain t: a toolchain needs {missing}"):
            Toolchain.from_table("t", table)

    @pytest.mark.parametrize(
        "table",
        [
            {"whole_archive": {"begin": "-Wl,--whole-archive"}},
            {"whole_archive": {"begin": [1]}},
            {"whole_archive": {"middle": []}},
            {"whole_archive": []},
        ],
    )
    def test_a_whole_archive_spelling_is_begin_each_end_flag_lists(self, table):
        with pytest.raises(GnbError):
            Toolchain.from_table("t", {"cc": "a", "cxx": "b", "ar": "c", **table})
        from gnbuild.plan import tomlparse as parse

        with pytest.raises(GnbError):
            parse.validate.toolchain("x.toml", "x", {"cc": "a", "cxx": "b", "ar": "c", **table})

    def test_the_keys_of_a_table_are_the_fields_but_the_name(self):
        assert set(Toolchain.table_keys()) == {
            "style", "prefix", "cc", "cxx", "ar", "sysroot", "whole_archive",
        }

    def test_the_tools_are_the_prefixed_names_found_on_path(self, tmp_path, monkeypatch):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "arm-gcc").write_text("#!/bin/sh\n")
        (bin_dir / "arm-gcc").chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir))
        toolchain = Toolchain.from_table("t", TABLE)
        assert toolchain.executable("cc") == str(bin_dir / "arm-gcc")
        assert (toolchain.executable("cxx"), toolchain.executable("ar")) == ("arm-g++", "arm-ar")

    def test_what_build_json_holds_is_read_back_and_checked(self):
        toolchain = Toolchain.from_table("t", TABLE)
        data = {"name": "t", "style": "gcc", "sysroot": "", "whole_archive": None, **TABLE}
        assert Toolchain.from_json(data, "x") == toolchain
        without_ar = {k: v for k, v in data.items() if k != "ar"}
        for bad in ({**data, "cc": 1}, {**data, "bogus": "x"}, without_ar, "gcc"):
            with pytest.raises(GnbError, match="invalid generated x"):
                Toolchain.from_json(bad, "x")


def reporting_compiler(tmp_path, body):
    script = tmp_path / "cc"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return str(script)


def test_the_compilers_own_sysroot_is_reported_when_it_exists(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "root").mkdir()
    root = tmp_path / "bin" / ".." / "root"  # as Arm reports it: <install>/bin/../arm-none-eabi
    cc = reporting_compiler(tmp_path, f'[ "$1" = -print-sysroot ] && echo "{root}"')
    assert compiler_sysroot(cc) == str(tmp_path / "root")


@pytest.mark.parametrize(
    "body",
    [
        "exit 0",  # a host gcc answers nothing
        'echo "/nonexistent/sysroot"',
        'echo "cc: error: unknown argument: -print-sysroot" >&2; exit 1',  # clang
    ],
)
def test_no_sysroot_is_reported_when_the_compiler_has_none_or_does_not_know_the_option(
    tmp_path, body
):
    assert compiler_sysroot(reporting_compiler(tmp_path, body)) == ""


def test_a_compiler_that_cannot_run_or_is_not_named_has_no_sysroot(tmp_path):
    assert compiler_sysroot(str(tmp_path / "missing")) == "" and compiler_sysroot("") == ""


class TestPlanToolchain:
    """What the plan holds of the toolchain a package provides."""

    def test_the_toolchain_of_a_package_comes_from_its_toolchain_file(self, tmp_path):
        (tmp_path / "sdk" / "sysroot").mkdir(parents=True)
        app = tmp_path / "app"
        write_project(app, "")
        recipe = write_recipe(
            app / "packages", "sdk", {"1.0.0": ""}, kind="binary", url=str(tmp_path / "sdk")
        )
        (recipe / "toolchain.toml").write_text(
            'prefix = "arm-"\ncc = "gcc"\ncxx = "g++"\nar = "ar"\nsysroot = "sysroot"\n'
        )
        profile = tmp_path / "p.toml"
        profile.write_text('[profile]\nname = "p"\ntoolchain = "@sdk"\n')
        plan = Plan.create(app, tmp_path / "out", profile, cache=tmp_path / "cache")
        toolchain = plan.profile.toolchain
        assert (toolchain.name, toolchain.cxx) == ("@sdk", "g++")
        assert toolchain.sysroot == str(tmp_path / "sdk" / "sysroot")
