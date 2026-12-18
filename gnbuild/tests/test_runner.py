import subprocess
import sys

import pytest

from gnbuild.backends import runner

from .conftest import needs_ninja

pytestmark = needs_ninja


@pytest.fixture
def nested(tmp_path):
    """A ninja build in tmp/build copying tmp/src/in.txt (and an include) to tmp/build/out."""
    src, build = tmp_path / "src dir", tmp_path / "build"
    src.mkdir()
    build.mkdir()
    (src / "in.txt").write_text("data")
    (src / "extra.h").write_text("header")
    (build / "gen.txt").write_text("generated inside the build directory")
    (build / "build.ninja").write_text(
        "rule cp\n  command = cp $in $out\n"
        f"build out: cp {str(src / 'in.txt').replace(' ', '$ ')} | gen.txt\n"
    )
    return tmp_path, src, build


def run_runner(tmp_path, build, *extra):
    depfile = tmp_path / "out.d"
    command = [
        sys.executable, runner.__file__, "--depfile", str(depfile), "--output", "libout.a",
        "--dir", str(build), "--targets", "out", *extra,
    ]
    return subprocess.run(command, capture_output=True, text=True), depfile


def test_the_depfile_lists_what_the_nested_build_read_outside_its_directory(nested):
    tmp_path, src, build = nested
    result, depfile = run_runner(tmp_path, build, "--", "ninja", "-C", str(build), "out")
    assert result.returncode == 0, result.stderr
    target, _, deps = depfile.read_text().partition(": ")
    assert target == "libout.a"
    assert str(src / "in.txt").replace(" ", "\\ ") in deps  # spaces are escaped
    assert str(build / "build.ninja") in deps  # its own manifest
    assert "gen.txt" not in deps and str(build / "out") not in deps  # its own files are not


def test_two_runs_for_one_build_directory_take_turns(nested):
    """Ninja may run two actions of one package in parallel; both invoke nested ninja in the
    same build directory, so the runner serializes them with a lock."""
    tmp_path, _, build = nested
    overlap = tmp_path / "overlap"
    script = (
        "import pathlib, time\n"
        "p = pathlib.Path(" + repr(str(overlap)) + ")\n"
        "assert not p.exists()\n"
        "p.write_text('inside')\n"
        "time.sleep(0.4)\n"
        "p.unlink()\n"
    )

    def command(name):
        return [
            sys.executable, "-B", runner.__file__, "--depfile", str(tmp_path / f"{name}.d"),
            "--output", name, "--dir", str(build), "--", sys.executable, "-c", script,
        ]

    first = subprocess.Popen(command("a"))
    second = subprocess.Popen(command("b"))
    assert (first.wait(), second.wait()) == (0, 0)
    assert not overlap.exists()


def test_a_failing_build_fails_the_action_and_writes_no_depfile(nested):
    tmp_path, _, build = nested
    result, depfile = run_runner(tmp_path, build, "--", sys.executable, "-c", "raise SystemExit(3)")
    assert result.returncode == 1 and not depfile.exists()


def test_a_successful_build_prints_nothing_and_a_failing_one_shows_its_output(nested):
    tmp_path, _, build = nested
    quiet, _ = run_runner(tmp_path, build, "--", "ninja", "-C", str(build), "out")
    assert quiet.stdout == "" and quiet.stderr == ""
    say = "import sys; print('to stdout'); print('to stderr', file=sys.stderr); sys.exit(1)"
    loud, _ = run_runner(tmp_path, build, "--", sys.executable, "-c", say)
    assert loud.returncode == 1 and "to stdout" in loud.stderr and "to stderr" in loud.stderr


def test_a_missing_command_is_a_usage_error(nested):
    tmp_path, _, build = nested
    result, _ = run_runner(tmp_path, build)
    assert result.returncode == 2 and "no build command" in result.stderr


def test_dependencies_reported_with_relative_paths_are_resolved_against_the_build_dir(tmp_path):
    src, build = tmp_path / "src", tmp_path / "meson-like" / "build"
    src.mkdir()
    build.mkdir(parents=True)
    (src / "a.c").write_text("x")
    (build / "build.ninja").write_text(
        "rule cp\n  command = cp $in $out\nbuild a.o: cp ../../src/a.c\n"
    )
    subprocess.run(["ninja", "-C", str(build)], check=True, capture_output=True)
    assert str(src / "a.c") in runner.read_inputs("ninja", str(build), ["a.o"])


@pytest.mark.parametrize(
    "path, escaped",
    [("/a b/c", "/a\\ b/c"), ("/a#b", "/a\\#b"), ("/a$b", "/a$$b"), ("/plain", "/plain")],
)
def test_escape_follows_makefile_syntax(path, escaped):
    assert runner.escape(path) == escaped
