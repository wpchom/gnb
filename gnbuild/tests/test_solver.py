from pathlib import Path

import pytest

from gnbuild import GnbError
from gnbuild.plan import Plan
from gnbuild.plan import target
from gnbuild.plan.solver import _dependency_order

from .conftest import write_project, write_recipe


@pytest.fixture
def world(tmp_path):
    """tmp_path/app is the project; its recipes live in tmp_path/app/packages."""
    root = tmp_path / "app"
    packages = root / "packages"
    packages.mkdir(parents=True)
    profile = tmp_path / "p.toml"
    profile.write_text('[profile]\nname = "p"\n')

    class World:
        def recipe(self, name, versions, **kw):
            return write_recipe(packages, name, versions, **kw)

        def project(self, deps):
            write_project(root, deps)

        def profile(self, text):
            profile.write_text('[profile]\nname = "p"\n' + text)

        def plan(self):
            return Plan.create(root, tmp_path / "out", profile, cache=tmp_path / "cache")

        def versions(self):
            plan = self.plan()
            return {
                name: plan.packages[name].version
                for name in plan.order if name != plan.project.name
            }

    return World()


def test_diamond_picks_the_highest_version_both_sides_accept(world):
    world.recipe("a", {"1.0.0": {"deps": {"c": "^1"}}})
    world.recipe("b", {"1.0.0": {"deps": {"c": "^1.1"}}})
    world.recipe("c", {v: "" for v in ("1.0.0", "1.1.0", "1.2.0", "2.0.0")})
    world.project("[deps.a]\n[deps.b]\n")
    assert world.versions()["c"] == "1.2.0"


def test_a_recipe_is_found_under_the_first_letter_of_its_name(world, tmp_path):
    world.recipe("lvgl", {"1.0.0": ""})
    world.project("[deps.lvgl]\n")
    packages = tmp_path / "app" / "packages"
    assert world.plan().packages["lvgl"].recipe == str(packages / "l" / "lvgl" / "gnb.toml")


def test_a_recipe_outside_the_letter_directory_is_not_found(world, tmp_path):
    (tmp_path / "app" / "packages" / "lvgl").mkdir()
    (tmp_path / "app" / "packages" / "lvgl" / "gnb.toml").write_text("name = \"lvgl\"\n")
    world.project("[deps.lvgl]\n")
    with pytest.raises(GnbError, match="package 'lvgl' not found in repos"):
        world.plan()


def test_order_is_dependencies_first(world):
    world.recipe("a", {"1.0.0": {"deps": {"b": "*"}}})
    world.recipe("b", {"1.0.0": {"deps": {"c": "*"}}})
    world.recipe("c", {"1.0.0": ""})
    world.project("[deps.a]\n")
    assert world.plan().order == ["c", "b", "a", "app"]
    assert world.plan().packages["a"].deps == ["b"]


def test_backtracks_when_the_newest_candidate_conflicts(world):
    world.recipe("a", {"1.0.0": {"deps": {"c": "^1"}}, "2.0.0": {"deps": {"c": "^2"}}})
    world.recipe("c", {"1.0.0": "", "2.0.0": ""})
    world.project('[deps.a]\n[deps.c]\nversion = "^1"\n')
    assert world.versions() == {"c": "1.0.0", "a": "1.0.0"}


def test_dependencies_of_a_rejected_candidate_do_not_leak(world):
    world.recipe("a", {"1.0.0": "", "2.0.0": {"deps": {"ghost": "*"}}})
    world.project('[deps.a]\nversion = "^1"\n')
    assert world.versions() == {"a": "1.0.0"}


def test_a_recipe_top_level_version_pins_a_plain_dependency(world):
    """`version = "1.2.0"` on the recipe is the pin a plain dependency selects."""
    directory = world.recipe("lib", {"1.0.0": "", "2.0.0": ""})
    path = directory / "gnb.toml"
    path.write_text(path.read_text().replace('name = "lib"\n', 'name = "lib"\nversion = "1.0.0"\n', 1))
    world.project("[deps.lib]\n")
    assert world.versions()["lib"] == "1.0.0"
    world.project('[deps.lib]\nversion = "^2"\n')
    assert world.versions()["lib"] == "2.0.0"


def test_a_default_pin_that_no_longer_exists_is_reported(world):
    directory = world.recipe("lib", {"1.0.0": "", "2.0.0": ""})
    path = directory / "gnb.toml"
    path.write_text(path.read_text().replace('name = "lib"\n', 'name = "lib"\nversion = "3.0.0"\n', 1))
    world.project("[deps.lib]\n")
    with pytest.raises(GnbError, match="default version pin '3.0.0'"):
        world.plan()


def test_profile_version_constraint_narrows_the_choice(world):
    world.recipe("a", {"1.0.0": "", "2.0.0": ""})
    world.project("[deps.a]\n")
    world.profile('[packages.override.a]\nversion = "^1"\n')
    plan = world.plan()
    assert plan.packages["a"].version == "1.0.0"


def test_cycle_is_reported_with_the_chain(world):
    world.recipe("a", {"1.0.0": {"deps": {"b": "*"}}})
    world.recipe("b", {"1.0.0": {"deps": {"a": "*"}}})
    world.project("[deps.a]\n")
    with pytest.raises(GnbError, match="cycle: a -> b -> a"):
        world.plan()


def test_missing_package_names_the_requirer(world):
    world.project("[deps.ghost]\n")
    with pytest.raises(GnbError, match=r"'ghost' not found.*required by project"):
        world.plan()


def test_unsatisfiable_constraint_lists_available_versions(world):
    world.recipe("a", {"1.0.0": "", "2.0.0": ""})
    world.project('[deps.a]\nversion = "^3"\n')
    with pytest.raises(GnbError, match=r"no version satisfies.*available: 1.0.0, 2.0.0"):
        world.plan()


def test_conflicting_scalar_options_at_the_same_depth_fail(world):
    world.recipe("a", {"1.0.0": {"deps": {"c": ("*", "options = { X = 1 }\n")}}})
    world.recipe("b", {"1.0.0": {"deps": {"c": ("*", "options = { X = 2 }\n")}}})
    world.recipe("c", {"1.0.0": ""})
    world.project("[deps.a]\n[deps.b]\n")
    with pytest.raises(GnbError, match="option 'X' conflict"):
        world.plan()


def test_a_declared_list_option_checks_every_consumer_and_item_type(world):
    world.recipe(
        "c", {"1.0.0": ""},
        extra='[versions.default.options]\nL = ["template"]\n',
    )
    world.project('[deps.c]\noptions = { L = ["near"] }\n')
    assert world.plan().packages["c"].options["L"] == ["template", "near"]
    world.project('[deps.c]\noptions = { L = [1] }\n')
    with pytest.raises(GnbError, match="does not match its recipe's declared type"):
        world.plan()


def test_a_list_option_never_merges_with_a_scalar_of_the_same_key(world):
    world.recipe("a", {"1.0.0": {"deps": {"c": ("*", 'options = { L = ["x"] }\n')}}})
    world.recipe("c", {"1.0.0": ""})
    world.project('[deps.a]\n[deps.c]\noptions = { L = "x" }\n')
    with pytest.raises(GnbError, match="option 'L' conflict"):
        world.plan()


def test_a_scalar_option_conflict_at_any_depth_fails_and_the_overlay_arbitrates(world):
    world.recipe("a", {"1.0.0": {"deps": {"c": ("*", 'options = { X = 1, L = ["far"] }\n')}}})
    world.recipe("c", {"1.0.0": ""})
    world.project('[deps.a]\n[deps.c]\noptions = { X = 9, L = ["near"] }\n')
    # one instance serves every consumer: two values for X cannot both hold
    with pytest.raises(GnbError, match="option 'X' conflict"):
        world.plan()
    world.project('[deps.a]\n[deps.c]\noptions = { L = ["near"] }\n')
    options = world.plan().packages["c"].options
    assert options["L"] == ["far", "near"]  # lists merge, a union
    world.profile("[packages.override.c.options]\nX = 5\n")
    assert world.plan().packages["c"].options["X"] == 5


def test_configs_layer_profile_then_recipe_then_dependency_then_overlay(world):
    world.recipe("c", {"1.0.0": ""}, extra='configs = { cflags = ["-Orecipe"], keep = ["r"] }\n')
    world.project('[deps.c]\nconfigs = { cflags = ["-Odep"] }\n')
    world.profile('[configs]\ncflags = ["-Oprofile"]\nshared = ["s"]\n')
    assert world.plan().packages["c"].configs == {
        "cflags": ["-Oprofile", "-Orecipe", "-Odep"], "shared": ["s"], "keep": ["r"],
    }
    world.profile(
        '[configs]\ncflags = ["-Oprofile"]\n[packages.override.c.configs]\ncflags = ["-Ooverlay"]\n'
    )
    assert world.plan().packages["c"].configs["cflags"] == ["-Ooverlay"]


def test_project_configs_merge_shared_profile_and_project_lists(world):
    """The project's own configs follow the profile's: a shared key is merged and
    deduplicated, not replaced."""
    world.recipe("a", {"1.0.0": ""})
    world.project("[deps.a]\n[versions.default.configs]\ncflags = [\"-Oproject\"]\n")
    world.profile('[configs]\ncflags = ["-Oprofile", "-Oproject"]\n')
    assert world.plan().packages["app"].configs == {
        "cflags": ["-Oprofile", "-Oproject"],
    }


def test_variables_expand_per_node(world):
    c = world.recipe("c", {"1.0.0": ""})
    world.project(
        '[deps.c]\noptions = { INC = "${pkgdir}/inc", V = "${version}", U = "${unknown}",'
        ' P = "${project_dir}/x" }\n'
    )
    node = world.plan().packages["c"]
    assert node.options["INC"] == f"{c.resolve()}/inc"
    assert (node.options["V"], node.options["U"]) == ("1.0.0", "${unknown}")
    assert node.options["P"].endswith("/app/x")


def test_backend_follows_the_entry_file(world):
    world.recipe("g", {"1.0.0": ""})
    world.recipe("m", {"1.0.0": ""}, entry="CMakeLists.txt")
    world.recipe("o", {"1.0.0": ""}, entry="weird.txt")
    world.recipe("b", {"1.0.0": ""}, kind="binary")
    world.project("[deps.g]\n[deps.m]\n[deps.o]\n[deps.b]\n")
    plan = world.plan()
    backends = {n: plan.packages[n].backend() for n in plan.order}
    assert backends == {"g": "gn", "m": "cmake", "o": None, "b": None, "app": "gn"}


def test_local_source_directory_must_exist(world):
    world.recipe("a", {"1.0.0": ""}, url="missing_dir")
    world.project("[deps.a]\n")
    with pytest.raises(GnbError, match="local source directory not found"):
        world.plan()


def test_remote_source_root_is_a_planned_cache_path(world, tmp_path):
    world.recipe("a", {"1.0.0": ""}, url="https://example.invalid/a-${version}.zip")
    world.project("[deps.a]\n")
    node = world.plan().packages["a"]
    assert node.url == "https://example.invalid/a-1.0.0.zip"
    assert node.root == str((tmp_path / "cache").resolve() / "packages" / "a" / "1.0.0")


def test_verbose_logs_the_selection_and_rejected_candidates(world, capsys):
    from gnbuild import log

    world.recipe("a", {"1.0.0": {"deps": {"c": "^1"}}, "2.0.0": {"deps": {"c": "^2"}}})
    world.recipe("c", {"1.0.0": "", "2.0.0": ""})
    world.project('[deps.a]\n[deps.c]\nversion = "^1"\n')
    world.plan()
    assert capsys.readouterr().err == ""
    log.configure(True)
    world.plan()
    err = capsys.readouterr().err
    for line in ("  a@2.0.0 rejected:", "  selected c@1.0.0", "  selected a@1.0.0"):
        assert line in err
    # who asked for what: the project and package a both ask for c
    assert "'^1' (from project" in err and "[deps.c]" in err and "package a@1.0.0" in err




def test_a_dependency_for_other_targets_stays_out_of_the_plan(world):
    """A dependency entry's `platform` names the targets it is for: `<os>` (every cpu of
    it), `<os>-<cpu>`, or a list of them. What is not for the profile's target is not
    asked for, so it is not in the plan."""
    for name in ("anywhere", "onlylinux", "onlyarm", "either", "transitive"):
        world.recipe(name, {"1.0.0": ""})
    # a package's own dependency entries are filtered the same way
    world.recipe("carrier", {"1.0.0": {"deps": {
        "transitive": ("", 'platform = "none"\n'),
    }}})
    world.project(
        '[deps.anywhere]\n[deps.carrier]\n[deps.onlylinux]\nplatform = "linux"\n'
        '[deps.onlyarm]\nplatform = "none-arm"\n[deps.either]\nplatform = ["win", "none-arm"]\n'
    )
    world.profile('[platform]\nos = "none"\ncpu = "arm"\n')
    plan = world.plan()
    assert [name for name in plan.order if name != plan.project.name] == [
        "anywhere", "transitive", "carrier", "either", "onlyarm",
    ]
    assert plan.packages[plan.project.name].deps == [
        "anywhere", "carrier", "either", "onlyarm",
    ]
    assert plan.packages["carrier"].deps == ["transitive"]

    world.profile("")  # a native build: the target is this host
    native = [name for name in world.plan().order if name != "app"]
    host_os = (target.host_key() or "-").partition("-")[0]
    assert "anywhere" in native and "carrier" in native
    assert ("onlylinux" in native) == (host_os == "linux")
    assert ("onlyarm" in native) == (host_os == "none")
    assert ("either" in native) == (host_os in ("win", "none"))
    assert ("transitive" in native) == (host_os == "none")


@pytest.mark.parametrize(
    "value, message",
    [
        ('platform = "x64"\n', "is not <os> or <os>-<cpu>"),
        ('platform = "linux-"\n', "is not <os> or <os>-<cpu>"),
        ('platform = "linux-sparc"\n', "is not <os> or <os>-<cpu>"),
        ('platform = ["linux", "riscv"]\n', "is not <os> or <os>-<cpu>"),
        ("platform = []\n", "must be a string or a list of strings"),
        ("platform = 7\n", "must be a string or a list of strings"),
        ("platform = true\n", "must be a string or a list of strings"),
    ],
)
def test_a_dependency_platform_is_checked(world, value, message):
    world.recipe("a", {"1.0.0": ""})
    world.project(f"[deps.a]\n{value}")
    with pytest.raises(GnbError, match=message):
        world.plan()


def test_an_override_takes_no_platform(world):
    """A profile's [packages.override.<name>] is found by name: a `platform` there would
    be read and never used, so it is refused."""
    world.recipe("a", {"1.0.0": ""})
    world.project("[deps.a]\n")
    world.profile('[packages.override.a]\nplatform = "linux"\n')
    with pytest.raises(GnbError, match="unknown field.*platform"):
        world.plan()


def test_the_plan_a_dependency_with_a_platform_makes_survives_a_reload(world):
    world.recipe("b", {"1.0.0": ""})
    world.recipe("c", {"1.0.0": ""})
    world.recipe("a", {"1.0.0": {"deps": {
        "b": ("", 'platform = "win"\n'),
        "c": ("", 'platform = "none"\n'),
    }}})
    world.project("[deps.a]\n")
    world.profile('[platform]\nos = "none"\ncpu = "arm"\n')
    out = Path(world.plan().project.builddir)
    plan = world.plan()
    plan.write()
    reloaded = Plan.load(out)
    assert reloaded.packages["a"].deps == ["c"] and "b" not in reloaded.packages


def test_a_dependency_order_has_no_depth_limit():
    depth = 5000
    graph = {f"p{i}": [f"p{i + 1}"] for i in range(depth - 1)}
    graph[f"p{depth - 1}"] = []
    order = _dependency_order(graph)
    assert len(order) == depth and order[0] == f"p{depth - 1}"


def test_a_deep_dependency_chain_is_solved(world, tmp_path):
    """Each package depends on the next: deeper than the default recursion limit."""
    depth = 600
    packages = tmp_path / "app" / "packages"
    for i in range(depth):
        dep = f'[versions."1.0.0".deps.p{i + 1}]\n' if i + 1 < depth else ""
        write_recipe(packages, f"p{i}", {"1.0.0": dep})
    world.project("[deps.p0]\n")
    plan = world.plan()
    assert len(plan.order) == depth + 1 and plan.order[0] == f"p{depth - 1}"
