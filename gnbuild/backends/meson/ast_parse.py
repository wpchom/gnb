"""Reading what a package's `meson.build` declares for its consumers.

meson's own introspection cannot say which flags of a target are public: it lists a
target's parameters whole, private ones included, and its `declare_dependency`
objects — where the public requirements actually live — appear in no introspection
output at all. So gnb parses the build files themselves: the `declare_dependency`
call a library's `dependencies:` names is its public interface, exactly as CMake's
`INTERFACE_*` properties are.

What can be collected is what the file spells out: literal strings and arrays, and
variables assigned from those (`pub = declare_dependency(...)`, `inc =
include_directories('include')`). A computed value (`get_option(...)`, an `if`
branch, a `foreach` loop, a method call) is beyond that; a package whose interface
is built that way states it in the recipe's `exports` table instead, and this
module reports what it could not collect so the caller can fall back.

The parser is meson's own (`mesonbuild.mparser`), an internal API: when a meson
version stops offering it, collecting from source is off and the `exports` table
is all there is — an error message says so, nothing breaks.
"""

from pathlib import Path

from ... import GnbError, log

# the calls that build a library (its name is the public interface's key) and the
# kinds of libraries meson has; `both_libraries` builds both, the file differs
LIBRARY_FUNCS = ("static_library", "shared_library", "library", "both_libraries")


def _meson_parser():
    """meson's parser module, or None when this meson does not offer it."""
    try:
        from mesonbuild import mparser
    except ImportError:  # pragma: no cover - depends on the meson install
        return None
    return mparser


def _parsed(root: Path, mparser) -> list[tuple[dict, str]]:
    """The AST JSON of every `meson.build` of the package with its subdirectory
    ("" for the root file): the root file and the files its `subdir('...')` calls
    name (literal subdirectories only)."""
    todo = [(root / "meson.build", "")]
    parsed: list[tuple[dict, str]] = []
    seen: set[Path] = set()
    while todo:
        path, subdirectory = todo.pop()
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            code = path.read_text(encoding="utf-8")
            tree = mparser.Parser(code, str(path)).parse()
        except Exception as error:  # meson's parser errors are many and private
            raise GnbError(
                f"{path}: cannot parse the meson build file: {error}"
            ) from error
        document = _json_of(tree, mparser)
        parsed.append((document, subdirectory))
        todo += [
            (path.parent / sub / "meson.build", f"{subdirectory}{sub}/")
            for sub in _subdirs(document)
        ]
    return parsed


def _json_of(tree, mparser) -> dict:
    """The AST as the JSON `meson introspect --ast` prints it."""
    from mesonbuild.ast import AstConditionLevel, AstIDGenerator, AstIndentationGenerator
    from mesonbuild.mintro import AstJSONPrinter

    for visitor in (AstIDGenerator(), AstIndentationGenerator(), AstConditionLevel()):
        tree.accept(visitor)
    printer = AstJSONPrinter()
    tree.accept(printer)
    return printer.result


def _subdirs(document: dict) -> list[str]:
    """The literal arguments of this file's `subdir(...)` calls."""
    names = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("node") == "FunctionNode" and node.get("name") == "subdir":
                for item in node.get("args", {}).get("positional") or []:
                    if item.get("node") == "StringNode":
                        names.append(item["value"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(document)
    return names


def public_interfaces(root: Path, where: str) -> dict[str, dict[str, list[str]]]:
    """The public requirements of every library target the build files define, as
    target -> {include_dirs, defines, cflags, ldflags, libs}.

    Returns {} when the meson installed offers no parser. A target whose interface
    cannot be collected (computed values, no `dependencies:`) is simply absent: the
    caller decides whether that is an error or a fallback to the recipe."""
    mparser = _meson_parser()
    if mparser is None:
        log.debug(f"{where}: this meson has no importable parser; no source collection")
        return {}
    interfaces: dict[str, dict[str, list[str]]] = {}
    for document, subdirectory in _parsed(root, mparser):
        assignments, targets = _collect(document)
        base = root / subdirectory
        for target, dep_names in targets.items():
            interface = _interface_of(target, dep_names, assignments, base, where)
            if interface is not None:
                interfaces[target] = interface
    return interfaces


def _collect(document: dict) -> tuple[dict, dict[str, list[str]]]:
    """The file's variable assignments (name -> call node) and its library targets
    (target name -> the `dependencies:` variables it names)."""
    assignments: dict[str, dict] = {}
    targets: dict[str, list[str]] = {}
    for statement in document.get("lines") or []:
        node = statement.get("value") if statement.get("node") == "AssignmentNode" else None
        if node is None or node.get("node") != "FunctionNode":
            continue
        name = node.get("name")
        # every call an interface may be built from: the dependency object, and
        # the `include_directories` its `include_directories:` names
        if name in ("declare_dependency", "include_directories") or name in LIBRARY_FUNCS:
            if statement.get("var_name"):
                assignments[statement["var_name"]] = node
        if name in LIBRARY_FUNCS:
            target = _first_string(node)
            if target is not None:
                targets[target] = _dependency_variables(node)
    return assignments, targets


def _first_string(call: dict) -> str | None:
    """The library's name, its first positional argument — a literal only."""
    positional = (call.get("args") or {}).get("positional") or []
    if positional and positional[0].get("node") == "StringNode":
        return positional[0]["value"]
    return None


def _dependency_variables(call: dict) -> list[str]:
    """The variables the library's `dependencies:` names (a single IdNode or an
    array of them)."""
    for kwarg in (call.get("args") or {}).get("kwargs") or []:
        if kwarg.get("key", {}).get("value") != "dependencies":
            continue
        value = kwarg.get("val") or {}
        if value.get("node") == "IdNode":
            return [value["value"]]
        if value.get("node") == "ArrayNode":
            names = []
            for item in (value.get("args") or {}).get("positional") or []:
                if item.get("node") == "IdNode":
                    names.append(item["value"])
            return names
    return []



class _ComputedValue(Exception):
    """A dependency object computes a keyword instead of spelling it out."""

    def __init__(self, target: str, dep_name: str, key: str, where: str) -> None:
        super().__init__(f"dependency {dep_name!r} computes {key}")
        self.target = target
        self.where = where


def _interface_of(
    target: str, dep_names: list[str], assignments: dict, root: Path, where: str
) -> dict[str, list[str]] | None:
    """One library's public requirements from the dependency objects it names.
    None when the library names no `declare_dependency` (nothing to collect: the
    recipe's `exports` is the interface) or one of them computes a keyword.

    A dependency object that is no `declare_dependency` (a system library's, or another
    gnb package's) is skipped: its requirements are its own, and the consumer meets them
    through that package or the system."""
    if not dep_names:
        return None
    interface = {key: [] for key in ("include_dirs", "defines", "cflags", "ldflags", "libs")}
    declared = False  # whether any of the objects is a `declare_dependency`
    for dep_name in dep_names:
        kwargs = _dependency_kwargs(dep_name, assignments)
        if kwargs is None:
            continue  # not a declare_dependency: its requirements are not this library's
        declared = True
        try:
            for kwarg in kwargs:
                _apply_kwarg(interface, kwarg, assignments, root, target, dep_name, where)
        except _ComputedValue as computed:
            log.debug(f"{where}: {target}: {computed}")
            return None
    return interface if declared else None  # nothing declared: the recipe's `exports` is the interface


def _dependency_kwargs(dep_name: str, assignments: dict) -> list | None:
    """The keyword arguments of the `declare_dependency` call `dep_name` names, or
    None when it is not one gnb collected."""
    call = assignments.get(dep_name)
    if call is None or call.get("name") != "declare_dependency":
        return None
    return (call.get("args") or {}).get("kwargs") or []


def _apply_kwarg(
    interface: dict, kwarg: dict, assignments: dict, root: Path,
    target: str, dep_name: str, where: str,
) -> None:
    """Fold one dependency-object keyword into the interface being collected."""
    key = kwarg.get("key", {}).get("value")
    if key == "dependencies":  # the objects it names are the library's own, handled there
        return
    values = _literals(kwarg.get("val"), assignments)
    if values is None:
        raise _ComputedValue(target, dep_name, key, where)
    if key == "include_directories":
        interface["include_dirs"] += [
            value if Path(value).is_absolute() else str(root / value) for value in values
        ]
    elif key == "compile_args":
        interface["cflags"] += values
        interface["defines"] += [value[2:] for value in values if value.startswith("-D")]
    elif key == "link_args":
        interface["ldflags"] += values
    elif key == "libraries":
        interface["libs"] += values


def _literals(node: dict, assignments: dict) -> list[str] | None:
    """The strings a value node spells out: a string, an array of strings, a
    variable holding an `include_directories` call, or such a call inline. None
    when the value is computed."""
    kind = node.get("node")
    if kind == "StringNode":
        return [node["value"]]
    if kind == "ArrayNode":
        return _arguments_of(node, assignments)
    if kind == "IdNode":
        call = assignments.get(node["value"])
        if call is not None and call.get("name") == "include_directories":
            return _arguments_of(call, assignments)
        return None  # any other variable holds something computed
    if kind == "FunctionNode" and node.get("name") == "include_directories":
        return _arguments_of(node, assignments)
    return None


def _arguments_of(call: dict, assignments: dict) -> list[str] | None:
    """The literal positional arguments of an array node or an
    `include_directories` call."""
    values = []
    for item in (call.get("args") or {}).get("positional") or []:
        item_values = _literals(item, assignments)
        if item_values is None:
            return None
        values += item_values
    return values
