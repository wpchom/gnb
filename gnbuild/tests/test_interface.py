import subprocess
from pathlib import Path

import pytest

from gnbuild import GnbError
from gnbuild.backends.interface import Interface, TargetInterface, render

from .conftest import needs_gn

OUT = Path("/o")
BUILD = OUT / "packages" / "p" / "build"
RUNNER = Path("/r/runner.py")


def target(name, **kwargs):
    kwargs.setdefault("artifact", f"{BUILD}/lib{name}.a")
    return TargetInterface(name=name, **kwargs)


def text(interface, package="p", build=(BUILD, "/usr/bin/ninja", RUNNER)):
    return render(package, interface, OUT, "package 'p'", build)


def gn_accepts(source: str) -> bool:
    result = subprocess.run(
        ["gn", "format", "--stdin"], input=source, capture_output=True, text=True
    )
    return result.returncode == 0


def test_closure_lists_dependencies_first_without_repeats():
    a, b, c = target("a", link_deps=["b", "c"]), target("b", link_deps=["c"]), target("c")
    interface = Interface({"a": a, "b": b, "c": c}, ["a", "b"])
    assert [t.name for t in interface.closure()] == ["c", "b", "a"]


def test_closure_leaves_out_targets_nothing_exports_needs():
    interface = Interface({"a": target("a"), "unused": target("unused")}, ["a"])
    assert [t.name for t in interface.closure()] == ["a"]


def test_an_export_naming_an_unknown_component_is_an_error():
    interface = Interface(
        {"a": TargetInterface(name="a", libs=["/x/liba.a"])}, exports=["ghost"]
    )
    with pytest.raises(GnbError, match="exports unknown component 'ghost'"):
        interface.closure("pkg")


def test_a_dangling_reference_is_an_error_not_a_key_error():
    interface = Interface({"a": target("a", link_deps=["missing"])}, ["a"])
    with pytest.raises(GnbError, match="component 'a' requires unknown component 'missing'"):
        interface.closure()


def test_a_component_cycle_is_an_error_not_a_hang():
    interface = Interface({"a": target("a", link_deps=["b"]), "b": target("b", link_deps=["a"])},
                          ["a"])
    with pytest.raises(GnbError, match="component dependency cycle: a -> b -> a"):
        interface.closure()


def test_a_long_chain_does_not_hit_the_recursion_limit():
    names = [str(n) for n in range(1500)]
    targets = {names[n]: target(names[n], link_deps=[names[n - 1]]) for n in range(1, 1500)}
    targets["0"] = target("0")
    assert [t.name for t in Interface(targets, [names[-1]]).closure()] == names


@needs_gn
def test_the_registration_is_valid_gn():
    interface = Interface(
        {
            "a": target(
                "a", link_deps=["b"], include_dirs=["/inc"], cflags=["-isystem", "/s"],
                defines=['LV_CONF="/x y/c.h"', "A=$HOME"], libs=["m"],
            ),
            "b": target("b", link_deps=["h"]),
            "h": TargetInterface("h", include_dirs=["/h"]),  # header-only
        },
        ["a"],
    )
    assert gn_accepts(text(interface))


def test_defines_with_quotes_and_dollars_are_escaped():
    rendered = text(Interface({"a": target("a", defines=['X="a b"', "Y=$Z"])}, ["a"]))
    assert 'defines = ["X=\\"a b\\"", "Y=\\$Z"]' in rendered


def test_each_target_has_its_own_action_and_a_consumer_waits_for_that_one():
    """Two libraries are two archives: one action each, so naming `a` builds `a` only."""
    interface = Interface({"a": target("a", link_deps=["b"]), "b": target("b")}, ["a"])
    rendered = text(interface)
    assert 'action("b_build")' in rendered and 'action("a_build")' in rendered
    assert (
        '  outputs = [ "$root_build_dir/packages/p/build/libb.a" ]' in rendered
        and '  outputs = [ "$root_build_dir/packages/p/build/liba.a" ]' in rendered
    )
    assert (
        'group("a") {\n  public_configs = [ ":a_public" ]\n'
        '  public_deps = [ ":b", ":a_build" ]'
    ) in rendered
    assert 'group("default") {\n  public_deps = [ ":a" ]' in rendered


def test_path_entries_use_forward_slashes_whatever_the_host_separator():
    component = target("t", include_dirs=["C:\\sdk\\include"], lib_dirs=[], defines=["A=1"])
    source = text(Interface({"t": component}, ["t"]))
    assert '"C:/sdk/include"' in source and "C:\\\\sdk" not in source
    assert '"A=1"' in source


def test_a_consumer_links_the_dependencies_but_gets_only_the_targets_own_requirements():
    interface = Interface(
        {
            "a": target("a", link_deps=["b"], defines=["A"]),
            "b": target("b", defines=["B"]),
        },
        ["a"],
    )
    rendered = text(interface)
    a_public = rendered.split('config("a_public")')[1].split("}")[0]
    assert 'defines = ["A"]' in a_public
    # b is linked by naming it, not by nesting its config into a's
    assert "\n  configs = [" not in rendered


def test_link_options_and_directories_reach_the_consumers_link():
    rendered = text(Interface(
        {"a": target("a", ldflags=["-Wl,--gc-sections"], lib_dirs=["/opt/x/lib"])}, ["a"]
    ))
    assert 'ldflags = ["-Wl,--gc-sections"]' in rendered
    assert 'lib_dirs = ["/opt/x/lib"]' in rendered


def test_libraries_outside_the_build_directory_are_linked_not_built():
    external = target("e", artifact="/usr/lib/libx.a")
    rendered = text(Interface({"a": target("a", link_deps=["e"]), "e": external}, ["a"]))
    assert '"/usr/lib/libx.a"' in rendered
    outputs = rendered.split("outputs =")[1].split("]")[0]
    assert "usr/lib" not in outputs  # linked, never built here


def test_a_target_of_several_files_declares_and_builds_every_one():
    """A GN `source_set` of two sources is two object files: both are the action's outputs and
    its targets, or a consumer asks for a file nothing builds."""
    two = TargetInterface("two", artifact=f"{BUILD}/a.o", libs=[f"{BUILD}/b.o"])
    rendered = text(Interface({"two": two}, ["two"]))
    assert (
        '  outputs = [ "$root_build_dir/packages/p/build/a.o", '
        '"$root_build_dir/packages/p/build/b.o" ]'
    ) in rendered
    assert '"--targets",\n    "a.o",\n    "b.o",\n' in rendered
    assert '"a.o",\n    "b.o",\n  ]' in rendered  # the nested ninja builds both too


def test_a_file_built_once_is_declared_once():
    shared = f"{BUILD}/shared.o"
    a = target("a", libs=[shared])
    b = target("b", libs=[shared])
    rendered = text(Interface({"a": a, "b": b}, ["a", "b"]))
    declared = rendered.split("outputs = [")[1].split("]")[0]
    assert declared.count("shared.o") == 1  # one build makes it, however many link it
    # every config names the one absolute file; no link copy is made under an importer's tree
    assert rendered.count('"/o/packages/p/build/shared.o"') == 2


def test_a_target_of_several_files_does_not_hide_libraries_outside_the_build_directory():
    both = TargetInterface("a", artifact=f"{BUILD}/a.o", libs=["/system/libx.a", f"{BUILD}/b.o"])
    rendered = text(Interface({"a": both}, ["a"]))
    assert '"/system/libx.a"' in rendered
    assert "system/libx" not in rendered.split("outputs =")[1].split("]")[0]


def test_a_library_name_is_still_a_linker_switch():
    interface = Interface({"a": target("a", libs=["m", "-pthread"])}, ["a"])
    rendered = text(interface)
    assert 'libs = [ "/o/packages/p/build/liba.a", "m", "-pthread" ]' in rendered


def test_a_header_only_package_has_no_action():
    rendered = text(Interface({"h": TargetInterface("h", include_dirs=["/h"])}, ["h"]))
    assert "action(" not in rendered and "public_deps = [ \":p_build\"" not in rendered
    assert 'group("h")' in rendered and 'group("default")' in rendered


def test_actions_are_serialized_by_the_runner_lock_not_a_package_pool():
    """A pool name is derived from the package name; a name with `.`/`+` becomes a GN label
    that GN emits into ninja unescaped. The runner holds the lock for the build directory."""
    rendered = text(Interface({"a": target("a"), "b": target("b")}, ["a", "b"]))
    assert "pool(" not in rendered and "pool = " not in rendered
    assert rendered.count("runner.py") == 2


def test_a_prebuilt_package_is_rendered_without_a_build():
    """`build=None`: its libraries exist already, so nothing waits for an action."""
    lib = TargetInterface("v", artifact="/src/libv.a", libs=["/src/libw.a"])
    rendered = text(Interface({"v": lib}, ["v"]), build=None)
    assert "action(" not in rendered and "p_build" not in rendered
    assert 'libs = [ "/src/libv.a", "/src/libw.a" ]' in rendered
    assert 'group("v")' in rendered and 'group("default")' in rendered


@pytest.mark.parametrize("name", ["default", "p_build", "x_public"])
def test_names_gnb_generates_are_refused(name):
    with pytest.raises(GnbError, match="clashes with a name gnb generates"):
        text(Interface({name: target(name)}, [name]))


def test_names_gn_cannot_use_are_refused():
    with pytest.raises(GnbError, match="not usable as a GN target name"):
        text(Interface({"a b": target("a b")}, ["a b"]))


def test_the_full_registration_declares_actions_and_names_files_by_absolute_path():
    """The project's registration declares the build action (its outputs under
    `$root_build_dir`), while the files consumers link are the project's output files by
    absolute path, so the same registration works when imported from a package's own graph."""
    rendered = text(Interface({"a": target("a")}, ["a"]))
    assert 'depfile = "$root_build_dir/packages/p/build/gen/a.d"' in rendered
    assert 'rebase_path("$root_build_dir/packages/p/build/gen/a.d", root_build_dir)' in rendered
    assert 'outputs = [ "$root_build_dir/packages/p/build/liba.a" ]' in rendered
    assert '"-C",\n    "/o/packages/p/build",\n    "liba.a",' in rendered
    assert 'libs = [ "/o/packages/p/build/liba.a" ]' in rendered
    assert 'script = "/r/runner.py"' in rendered


def test_an_interface_registration_has_no_action_or_outputs():
    rendered = render(
        "p", Interface({"a": target("a")}, ["a"]), OUT, "package 'p'",
        (BUILD, "/usr/bin/ninja", RUNNER), interface_only=True,
    )
    assert "action(" not in rendered and 'group("a_build")' not in rendered
    assert "outputs =" not in rendered and "root_build_dir" not in rendered
    assert 'config("a_public")' in rendered and 'libs = [ "/o/packages/p/build/liba.a" ]' in rendered
