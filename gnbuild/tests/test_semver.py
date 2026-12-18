import pytest

from gnbuild.plan import semver


@pytest.mark.parametrize(
    "spec, version, ok",
    [
        ("1.2", "1.2.9", True),  # missing parts are wildcards
        ("1.2", "1.3.0", False),
        ("^1.2.3", "1.9.0", True),
        ("^1.2.3", "2.0.0", False),
        ("^1.2.3", "1.2.2", False),
        ("^0.3.0", "0.3.9", True),  # leftmost nonzero locks
        ("^0.3.0", "0.4.0", False),
        ("^0.0.3", "0.0.4", False),
        ("^0", "0.9.0", True),
        ("^0", "1.0.0", False),
        ("~1.2.3", "1.2.9", True),
        ("~1.2.3", "1.3.0", False),
        ("~1", "1.9.9", True),
        ("~1", "2.0.0", False),
        ("*", "7.1.0", True),
        ("v1.0.0", "1.0.0", True),
    ],
)
def test_match(spec, version, ok):
    assert semver.satisfies(semver.parse_constraint(spec), version) is ok


@pytest.mark.parametrize("spec", ["^1", "~1.2", "*", "1.0.0", "^2.0.0-rc1"])
def test_a_range_never_matches_a_prerelease(spec):
    assert not semver.satisfies(semver.parse_constraint(spec), "1.2.0-rc1")
    assert not semver.satisfies(semver.parse_constraint(spec), "2.0.0-rc1")


@pytest.mark.parametrize(
    "spec, version",
    [
        ("2.0.0-rc1", "2.0.0-rc1"),
        ("v2.0.0-rc1", "2.0.0-rc1"),
        ("2.0.0-rc1", "v2.0.0-rc1"),
        ("2.0.0-rc1+build.5", "2.0.0-rc1"),
        ("2.0.0-rc1", "2.0.0-rc1+sha.abc"),
    ],
)
def test_an_exact_prerelease_matches_itself(spec, version):
    assert semver.satisfies(semver.parse_constraint(spec), version)


@pytest.mark.parametrize(
    "spec, version",
    [
        ("2.0.0", "2.0.0-rc1"),  # a release never matches a prerelease of it
        ("2.0.0-rc1", "2.0.0-rc2"),
        ("2.0.0-rc1", "2.0.0"),  # nor the prerelease pin the release
    ],
)
def test_an_exact_pin_matches_no_other_version(spec, version):
    assert not semver.satisfies(semver.parse_constraint(spec), version)


def test_resolve_honours_an_exact_prerelease_pin():
    versions = ["1.0.0", "2.0.0-rc1", "2.0.0-rc2"]
    assert semver.highest_satisfying("2.0.0-rc1", versions) == "2.0.0-rc1"
    with pytest.raises(ValueError):
        semver.highest_satisfying("^2", versions)


@pytest.mark.parametrize("spec", ["", "  ", "abc", "1.2.3.4", "1..2", "^"])
def test_invalid_constraint(spec):
    with pytest.raises(ValueError):
        semver.parse_constraint(spec)


def test_resolve_picks_highest_numerically():
    assert semver.highest_satisfying("^1", ["1.2.0", "1.10.0", "1.9.0", "2.0.0"]) == "1.10.0"


def test_resolve_without_match_names_candidates():
    with pytest.raises(ValueError, match="1.0.0"):
        semver.highest_satisfying("^2", ["1.0.0"])


def test_sort_key_orders_by_number_not_text():
    assert sorted(["1.10.0", "1.9.0", "1.2.0"], key=semver.SortKey) == ["1.2.0", "1.9.0", "1.10.0"]
