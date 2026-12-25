import json
import os
from pathlib import Path
import pytest

from gnbuild import GnbError
from gnbuild.package.cache import Cache
from gnbuild.plan import Plan
from gnbuild.plan.toolchain import Toolchain

from .conftest import write_project, write_recipe


@pytest.fixture
def app(tmp_path):
    root = tmp_path / "app"
    write_project(root, "[deps.lib]\n")
    write_recipe(root / "packages", "lib", {"1.0.0": ""})
    return root


@pytest.fixture
def plan(app, tmp_path):
    return Plan.create(app, tmp_path / "out", cache=tmp_path / "cache")


def test_create_is_pure(app, tmp_path):
    Plan.create(app, tmp_path / "out", cache=tmp_path / "cache")
    assert not (tmp_path / "out").exists()
    assert not (tmp_path / "cache").exists()


def test_cli_overrides_reach_the_project_only(app, tmp_path):
    plan = Plan.create(
        app, tmp_path / "out", configs={"cflags": ["-g"]}, options={"K": True},
        cache=tmp_path / "cache",
    )
    # the merged configs/options live on the project's own package node
    assert plan.packages["app"].configs == {"cflags": ["-g"]}
    assert plan.packages["app"].options == {"K": True}
    assert plan.packages["lib"].options == {}


def test_a_platform_scoped_dependency_on_an_unrecognised_host_is_an_error(app, tmp_path, monkeypatch):
    """Dropping it silently would build a package the recipe said is for other targets."""
    from gnbuild.plan import target

    write_recipe(app / "packages", "lib", {"1.0.0": ""})
    write_project(app, '[deps.lib]\nplatform = "linux"\n')
    monkeypatch.setattr(target, "host_key", lambda: None)
    with pytest.raises(GnbError, match="not recognised"):
        Plan.create(app, tmp_path / "out", cache=tmp_path / "cache")


def test_an_unscoped_dependency_survives_an_unrecognised_host(app, tmp_path, monkeypatch):
    from gnbuild.plan import target

    monkeypatch.setattr(target, "host_key", lambda: None)
    plan = Plan.create(app, tmp_path / "out", cache=tmp_path / "cache")
    assert "lib" in plan.packages


def test_override_values_are_validated(app, tmp_path):
    with pytest.raises(GnbError, match="list of scalars"):
        Plan.create(app, tmp_path / "out", configs={"cflags": "-g"})


def test_the_cache_is_the_global_one_unless_gnb_toml_names_a_directory(app, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert Plan.create(app, tmp_path / "out").cache == str(Path.home() / ".gnb")  # not cwd's
    path = app / "gnb.toml"
    path.write_text(path.read_text().replace("name = ", 'cache = ".gnb"\nname = ', 1))
    assert Plan.create(app, tmp_path / "out").cache == str(app.resolve() / ".gnb")  # the project's
    path.write_text(path.read_text().replace('cache = ".gnb"', 'cache = "../shared-cache"'))
    assert Plan.create(app, tmp_path / "out").cache == str(tmp_path / "shared-cache")  # a path


def test_missing_project_directory_and_file_as_output(tmp_path):
    with pytest.raises(GnbError, match="project directory not found"):
        Plan.create(tmp_path / "nope", tmp_path / "out")
    (tmp_path / "file").write_text("x")
    with pytest.raises(GnbError, match="not a directory"):
        Plan.create(tmp_path, tmp_path / "file")


@pytest.fixture
def launchers(tmp_path, monkeypatch):
    """An empty PATH directory; the test drops fake sccache/ccache executables into it."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))

    def install(*names):
        for name in names:
            (bin_dir / name).write_text("#!/bin/sh\n")
            (bin_dir / name).chmod(0o755)

    return install


def _launcher_profile(tmp_path, line):
    profile = tmp_path / "p.toml"
    profile.write_text(f"[profile]\nname = 'p'\n{line}\n")
    return profile


@pytest.mark.parametrize(
    "installed, line, expected",
    [
        (("ccache", "sccache"), "", "sccache"),
        (("ccache",), "", "ccache"),
        ((), "", ""),
        (("sccache",), "launcher = ''", ""),
        (("sccache", "ccache"), "launcher = 'ccache'", "ccache"),
    ],
)
def test_launcher_is_resolved_at_config_time(
    app, tmp_path, launchers, installed, line, expected
):
    launchers(*installed)
    profile = _launcher_profile(tmp_path, line)
    plan = Plan.create(app, tmp_path / "out", profile, cache=tmp_path / "cache")
    assert plan.profile.launcher == expected


def test_named_launcher_must_be_on_path(app, tmp_path, launchers):
    launchers("ccache")
    profile = _launcher_profile(tmp_path, "launcher = 'sccache'")
    with pytest.raises(GnbError, match="sccache.*not found"):
        Plan.create(app, tmp_path / "out", profile, cache=tmp_path / "cache")


class TestToolchainChoice:
    """`[profile] toolchain` names a builtin toolchain, a toml of the profile's own or a package."""

    def create(self, app, tmp_path, toolchain=None):
        profile = tmp_path / "p.toml"
        line = f'toolchain = "{toolchain}"\n' if toolchain is not None else ""
        profile.write_text(f'[profile]\nname = "p"\n{line}')
        return Plan.create(app, tmp_path / "out", profile, cache=tmp_path / "cache")

    def test_a_builtin_toolchain_is_resolved_by_name_and_host_is_the_default(self, app, tmp_path):
        plan = self.create(app, tmp_path, "clang")
        assert plan.profile.toolchain == Toolchain("clang", "clang", "clang++", "llvm-ar")
        assert self.create(app, tmp_path).profile.toolchain.name == "host"

    def test_an_unknown_name_lists_the_builtin_ones(self, app, tmp_path):
        with pytest.raises(GnbError, match="neither a builtin .*clang.*emscripten.*gcc.*host"):
            self.create(app, tmp_path, "nope")

    def test_a_toolchain_file_is_relative_to_the_profile_and_fingerprinted(self, app, tmp_path):
        with pytest.raises(GnbError, match="file not found"):
            self.create(app, tmp_path, "tc.toml")
        (tmp_path / "sr").mkdir()
        (tmp_path / "tc.toml").write_text(
            'prefix = "x-"\ncc = "gcc"\ncxx = "g++"\nar = "ar"\nsysroot = "sr"\n'
        )
        plan = self.create(app, tmp_path, "tc.toml")
        tc = str((tmp_path / "tc.toml").resolve())
        assert plan.profile.toolchain.name == tc and tc in plan.inputs
        assert plan.profile.toolchain.sysroot == str((tmp_path / "sr").resolve())

    def test_a_toolchain_without_its_compilers_is_refused(self, app, tmp_path):
        (tmp_path / "tc.toml").write_text('cc = "gcc"\n')
        with pytest.raises(GnbError, match="a toolchain needs cxx, ar"):
            self.create(app, tmp_path, "tc.toml")


class TestPackageToolchain:
    """`toolchain = "@name"` uses the `toolchain.toml` beside the recipe of package `name`."""

    TABLE = 'prefix = "x-"\ncc = "gcc"\ncxx = "g++"\nar = "ar"\n'

    @pytest.fixture
    def tools(self, app):
        self.recipe(app)

    def recipe(self, app, toolchain=None, **fields):
        directory = write_recipe(app / "packages", "cc", {"1.0.0": ""}, kind="binary", **fields)
        if toolchain is not None:
            (directory / "toolchain.toml").write_text(toolchain)
        return directory

    def create(self, app, tmp_path, toolchain="@cc"):
        profile = tmp_path / "p.toml"
        profile.write_text(f'[profile]\nname = "p"\ntoolchain = "{toolchain}"\n')
        return Plan.create(app, tmp_path / "out", profile, cache=tmp_path / "cache")

    def test_the_profile_brings_the_package_and_its_toolchain(self, app, tmp_path):
        self.recipe(app, self.TABLE)
        plan = self.create(app, tmp_path)
        assert set(plan.packages) == {"lib", "cc", "app"}
        assert plan.profile.toolchain == Toolchain("@cc", "gcc", "g++", "ar", prefix="x-")
        assert str(app / "packages" / "c" / "cc" / "toolchain.toml") in plan.inputs

    def test_a_profile_without_it_does_not_bring_the_package(self, app, tmp_path, tools):
        assert set(self.create(app, tmp_path, "gcc").packages) == {"lib", "app"}

    def test_the_package_must_be_binary(self, app, tmp_path):
        write_recipe(app / "packages", "cc", {"1.0.0": ""})
        (app / "packages" / "c" / "cc" / "toolchain.toml").write_text(self.TABLE)
        with pytest.raises(GnbError, match="'cc' is kind 'source'.*must be kind = \"binary\""):
            self.create(app, tmp_path)

    def test_the_package_must_have_a_toolchain_file(self, app, tmp_path, tools):
        with pytest.raises(GnbError, match="'cc' has no toolchain.toml beside its recipe"):
            self.create(app, tmp_path)

    def test_an_unknown_package_is_reported_with_the_profile_as_origin(self, app, tmp_path):
        with pytest.raises(GnbError, match="'cc' not found.*profile .*p.toml toolchain"):
            self.create(app, tmp_path)

    def test_the_sysroot_is_relative_to_the_unpacked_package_and_variables_expand(
        self, app, tmp_path
    ):
        source = tmp_path / "sdk"
        source.mkdir()
        for written, resolved in (
            ("x/root", source / "x" / "root"),
            ("${srcdir}/y-${version}", source / "y-1.0.0"),
            ("${pkgdir}/own", app / "packages" / "c" / "cc" / "own"),
        ):
            self.recipe(app, f'{self.TABLE}sysroot = "{written}"\n', url=str(source))
            assert self.create(app, tmp_path).profile.toolchain.sysroot == str(resolved)

    @pytest.mark.parametrize("written", ["../out", "/usr", "${srcdir}/../out"])
    def test_the_sysroot_must_stay_inside_the_package(self, app, tmp_path, written):
        source = tmp_path / "sdk"
        source.mkdir()
        self.recipe(app, f'{self.TABLE}sysroot = "{written}"\n', url=str(source))
        with pytest.raises(GnbError, match="sysroot .* is outside the package"):
            self.create(app, tmp_path)


def test_inputs_are_fingerprinted_and_change_with_content(app, tmp_path):
    first = Plan.create(app, tmp_path / "out", cache=tmp_path / "c")
    (app / "gnb.toml").write_text((app / "gnb.toml").read_text() + "\n")
    second = Plan.create(app, tmp_path / "out", cache=tmp_path / "c")
    key = str(app.resolve() / "gnb.toml")
    assert first.inputs[key] != second.inputs[key]
    assert str(app.resolve() / "packages" / "l" / "lib" / "gnb.toml") in first.inputs


def test_the_license_of_the_recipe_is_in_the_plan_and_survives_a_round_trip(app, tmp_path):
    recipe = app / "packages" / "l" / "lib" / "gnb.toml"
    recipe.write_text(recipe.read_text().replace("[version", 'license = "MIT"\n[version', 1))
    plan = Plan.create(app, tmp_path / "out", cache=tmp_path / "c")
    plan.write()
    assert Plan.load(tmp_path / "out").packages["lib"].license == "MIT"


def test_descriptions_are_recorded_in_the_plan_and_survive_a_round_trip(app, tmp_path):
    project_file = app / "gnb.toml"
    project_file.write_text('description = "the project"\n' + project_file.read_text())
    recipe = app / "packages" / "l" / "lib" / "gnb.toml"
    recipe.write_text(
        recipe.read_text().replace("[version", 'description = "the package"\n[version', 1)
    )
    plan = Plan.create(app, tmp_path / "out", cache=tmp_path / "c")
    plan.write()
    loaded = Plan.load(tmp_path / "out")
    assert loaded.project.description == "the project"
    assert loaded.packages["lib"].description == "the package"


class TestPreviousVersions:
    @pytest.fixture
    def versions(self, app):
        write_recipe(app / "packages", "lib", {"1.0.0": "", "1.1.0": "", "2.0.0": ""})
        return app

    def create(self, app, tmp_path, previous=None):
        return Plan.create(app, tmp_path / "out", cache=tmp_path / "c", previous=previous)

    def test_without_a_previous_plan_the_newest_version_is_selected(self, versions, tmp_path):
        assert self.create(versions, tmp_path).packages["lib"].version == "2.0.0"

    def test_a_previous_version_beats_a_newer_one(self, versions, tmp_path):
        plan = self.create(versions, tmp_path, {"lib": "1.1.0"})
        assert plan.packages["lib"].version == "1.1.0"

    def test_a_previous_version_the_constraint_no_longer_allows_is_replaced(
        self, versions, tmp_path
    ):
        gnb_toml = versions / "gnb.toml"
        raised = gnb_toml.read_text().replace(
            "[versions.default.deps.lib]", '[versions.default.deps.lib]\nversion = "^2"'
        )
        gnb_toml.write_text(raised)
        assert self.create(versions, tmp_path, {"lib": "1.1.0"}).packages["lib"].version == "2.0.0"

    def test_a_previous_version_the_recipe_dropped_is_ignored(self, versions, tmp_path):
        assert self.create(versions, tmp_path, {"lib": "0.5.0"}).packages["lib"].version == "2.0.0"

    def test_replan_keeps_the_versions_of_the_plan_it_comes_from(self, versions, tmp_path):
        first = self.create(versions, tmp_path, {"lib": "1.0.0"})
        write_recipe(versions / "packages", "lib", {"1.0.0": "", "2.0.0": "", "3.0.0": ""})
        assert first.replan().packages["lib"].version == "1.0.0"


class TestWriteAndLoad:
    def test_round_trip(self, plan):
        path = plan.write()
        assert path == plan.path
        assert Plan.load(plan.project.builddir).to_json() == plan.to_json()

    def test_file_is_private_and_directory_ignored(self, plan):
        path = plan.write()
        assert path.stat().st_mode & 0o777 == 0o600
        assert (path.parent / ".gitignore").read_text() == "*\n"
        assert sorted(p.name for p in path.parent.iterdir()) == [".gitignore", "build.json"]

    def test_existing_gitignore_is_kept(self, plan):
        out = plan.path.parent
        out.mkdir()
        (out / ".gitignore").write_text("keep\n")
        plan.write()
        assert (out / ".gitignore").read_text() == "keep\n"

    def test_unchanged_plan_is_not_rewritten(self, plan):
        path = plan.write()
        before = path.stat().st_mtime_ns
        plan.write()
        assert path.stat().st_mtime_ns == before

    def test_changed_plan_replaces_the_file(self, plan):
        plan.write()
        plan.packages["app"].options["NEW"] = 1
        plan.write()
        assert Plan.load(plan.project.builddir).packages["app"].options == {"NEW": 1}

    def test_json_is_deterministic_and_sorted(self, plan):
        text = plan.dumps()
        assert text == Plan.create(
            plan.project.root, plan.project.builddir, cache=plan.cache
        ).dumps()
        assert list(json.loads(text)) == sorted(json.loads(text))

    def test_other_project_cannot_overwrite(self, plan, tmp_path):
        plan.write()
        other = tmp_path / "other"
        write_project(other, name="other")
        with pytest.raises(GnbError, match="belongs to another project"):
            Plan.create(other, plan.project.builddir, cache=plan.cache).write()

    def test_load_without_a_plan_says_to_run_config(self, tmp_path):
        with pytest.raises(GnbError, match="run `gnb config` first"):
            Plan.load(tmp_path)

    def test_a_plan_of_another_gnb_shape_says_how_to_get_one(self, plan):
        """A plan written before a field existed cannot be read: say so, and name the
        command that writes this gnb's plan, instead of the bare field error."""
        path = plan.write()
        data = json.loads(path.read_text())
        data["profile"]["toolchain"].pop("whole_archive")
        path.write_text(json.dumps(data))
        with pytest.raises(GnbError) as caught:
            Plan.load(path.parent)
        assert "invalid generated profile" in str(caught.value)
        assert "run `gnb config`" in str(caught.value)

    def test_a_plan_of_another_gnb_shape_is_upgraded_by_config(self, plan):
        """`gnb config` on an output directory of an older gnb replaces its plan: which
        project the directory belongs to is all that decides, and that pair is in every
        shape of the file."""
        path = plan.write()
        data = json.loads(path.read_text())
        data["schema"] = 2
        data["profile"]["toolchain"].pop("whole_archive")
        path.write_text(json.dumps(data))
        with pytest.raises(GnbError):
            Plan.load(path.parent)  # building from it says to run `gnb config`
        plan.write()
        assert "schema" not in json.loads(path.read_text())
        assert Plan.load(path.parent).order == plan.order

    @pytest.mark.parametrize(
        "text", ["{not json", "{}", '{"project": []}', '{"project": {"root": 1}}']
    )
    def test_corrupt_or_foreign_file_is_never_overwritten(self, plan, text):
        path = plan.write()
        path.write_text(text)
        with pytest.raises(GnbError, match="invalid generated configuration"):
            plan.write()
        assert path.read_text() == text

    def test_the_project_directory_cannot_be_the_output_directory(self, app, tmp_path):
        """`gnb config . -b .` would write a wildcard `.gitignore` into the project and GN
        refuses to build there anyway: refuse it before touching anything."""
        with pytest.raises(GnbError, match="is the project directory"):
            Plan.create(app, app, cache=tmp_path / "cache")
        assert not (app / ".gitignore").exists()

    def test_symlink_is_refused(self, plan, tmp_path):
        plan.path.parent.mkdir()
        os.symlink(tmp_path / "elsewhere.json", plan.path)
        with pytest.raises(GnbError, match="symlink"):
            plan.write()
        with pytest.raises(GnbError, match="symlink"):
            Plan.load(plan.project.builddir)

    def test_hard_link_is_refused(self, plan, tmp_path):
        path = plan.write()
        os.link(path, tmp_path / "alias.json")
        with pytest.raises(GnbError, match="hard link"):
            plan.write()


def mutated(plan, change):
    data = json.loads(plan.dumps())
    change(data)
    return data


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(cache=3),
        lambda d: d["profile"].pop("launcher"),
        lambda d: d["profile"].pop("toolchain"),
        lambda d: d["profile"]["target"].update(os="beos"),
        lambda d: d["profile"].pop("target"),
        lambda d: d["profile"]["toolchain"].update(cc=1),
        lambda d: d["profile"]["toolchain"].update(bogus="x"),
        lambda d: d["project"].update(repos="x"),
        lambda d: d["packages"]["lib"].update(kind="weird"),
        lambda d: d["packages"]["lib"].pop("url"),
        lambda d: d["packages"]["lib"].update(deps=[1]),
        lambda d: d["packages"]["lib"]["configs"].update(cflags="x"),
        lambda d: d["packages"]["lib"]["options"].update({"bad key": 1}),
        lambda d: d.update(order=[]),
        lambda d: d.update(order=["lib", "lib"]),
        lambda d: d["inputs"].update({"f": "ABC"}),
        lambda d: d["inputs"].update({"f": 7}),
        lambda d: d["project"].pop("config_overrides"),
        lambda d: d["project"].update(option_overrides=3),
        lambda d: d["project"]["option_overrides"].update({"bad key": 1}),
        lambda d: d["download"].update(jobs=0),
        lambda d: d["download"].update(jobs=True),
        lambda d: d["download"].update(proxy=7),
        lambda d: d["download"].pop("jobs"),
        lambda d: d.pop("download"),
    ],
)
def test_from_json_rejects_malformed_plans(plan, change):
    with pytest.raises(GnbError):
        Plan.from_json(mutated(plan, change), plan.path)


def test_from_json_tolerates_extra_keys(plan):
    data = mutated(plan, lambda d: d.update(status="old"))
    assert Plan.from_json(data, plan.path).packages["lib"].backend() == "gn"


def test_from_json_rejects_non_objects(plan):
    for data in ([], "x", None, 3):
        with pytest.raises(GnbError):
            Plan.from_json(data, plan.path)


@pytest.mark.parametrize(
    "written, moved",
    [
        ("{root}", "{source}"),
        ("{root}/inc", "{source}/inc"),
        ("-I{root}/inc", "-I{source}/inc"),
        ("-DROOT={root}", "-DROOT={source}"),
        # a sibling of the source directory is a different directory and stays
        ("{root}-extra/inc", "{root}-extra/inc"),
        ("/elsewhere{root}/inc", "/elsewhere{root}/inc"),
    ],
)
def test_moving_a_source_rewrites_paths_by_component_not_by_prefix(written, moved):
    """A found-in-the-fallback move rewrites what names the planned source directory, and
    nothing that merely starts with the same characters."""
    from gnbuild.plan.nodes import PackageNode

    root, source = "/cache/packages/lib/1.0.0", "/home/u/.gnb/packages/lib/1.0.0"
    node = PackageNode(
        recipe="", kind="source", version="1.0.0", url="", hash="", root=root,
        builddir="/out", entry=f"{root}/BUILD.gn", exports={},
        configs={"include_dirs": [written.format(root=root)]},
        options={"CONF": written.format(root=root)},
        deps=[], scripts=[f"{root}/tools.gni"], license="", description="",
    )

    class Node:
        pass

    target = Node()
    target.root = root
    node.move_source(Path(source))
    expected = moved.format(root=root, source=source)
    assert node.configs["include_dirs"] == [expected]
    assert node.options["CONF"] == expected
    assert node.entry == f"{source}/BUILD.gn"
    assert node.scripts == [f"{source}/tools.gni"]
    from gnbuild.plan.toolchain import Toolchain

    chain = Toolchain(
        "t", "cc", "c++", "ar", style=f"{root}/style.gni", sysroot=f"{root}/sys"
    )
    moved_chain = chain.moved_source(target, Path(source))
    assert moved_chain.style == f"{source}/style.gni"
    assert moved_chain.sysroot == f"{source}/sys"
