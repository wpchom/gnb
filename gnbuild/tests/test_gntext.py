import pytest

from gnbuild import GnbError
from gnbuild.backends import gntext


@pytest.mark.parametrize(
    "text, rendered",
    [
        ("plain", '"plain"'),
        ('LV_CONF="/a b/c.h"', '"LV_CONF=\\"/a b/c.h\\""'),
        ("back\\slash", '"back\\\\slash"'),
        ("$home ${x}", '"\\$home \\${x}"'),
        ("", '""'),
    ],
)
def test_string_escapes_backslash_quote_and_dollar(text, rendered):
    assert gntext.string(text) == rendered


def test_literal_renders_bools_numbers_strings_and_nested_lists():
    assert gntext.literal(True) == "true"
    assert gntext.literal(False) == "false"
    assert gntext.literal(3) == "3"
    assert gntext.literal(["a", ["b", 1], False]) == '["a", ["b", 1], false]'


def test_literal_refuses_what_gn_has_no_syntax_for():
    with pytest.raises(GnbError, match="cannot render"):
        gntext.literal({"a": 1})


def test_literal_refuses_floats_and_out_of_range_integers():
    with pytest.raises(GnbError, match="float"):
        gntext.literal(0.5)
    with pytest.raises(GnbError, match="out of range"):
        gntext.literal(2**63)
    assert gntext.literal(-(2**63)) == str(-(2**63))


def test_string_refuses_a_raw_newline_or_control_character():
    with pytest.raises(GnbError, match="control character"):
        gntext.string("a\nb")
    with pytest.raises(GnbError, match="control character"):
        gntext.string("a\x00b")
    assert gntext.string("a\tb") == '"a\tb"'  # a tab is legal in a GN string


def test_under_keeps_the_variable_but_escapes_the_path():
    assert gntext.under("root_build_dir", "a b/$x/lib.a") == '"$root_build_dir/a b/\\$x/lib.a"'


@pytest.mark.parametrize("name", ["cflags", "_x1", "A"])
def test_assignments_accept_gn_variable_names(name):
    assert gntext.assignments({name: "v"}, "w") == f'  {name} = "v"'


@pytest.mark.parametrize("name", ["", "1a", "a-b", "a b", "a.b"])
def test_assignments_reject_the_rest_naming_the_origin(name):
    with pytest.raises(GnbError, match="^where: .* is not a valid GN variable name"):
        gntext.assignments({name: 1}, "where")


def test_assignments_validate_every_key():
    assert gntext.assignments({"a": 1, "b": ["x"]}, "w", "> ") == '> a = 1\n> b = ["x"]'
    with pytest.raises(GnbError):
        gntext.assignments({"bad-key": 1}, "w")
