"""Generate typings/isaacgym-stubs/gymapi.pyi from the compiled Isaac Gym bindings.

isaacgym.gymapi copies its members at runtime from a pybind11 extension
(_bindings/linux-x86_64/gym_38.so) with globals().update(), so static type
checkers and language servers (ty, pyright, ...) cannot see them. This script
imports the extension, reads the signatures pybind11 embeds in each docstring,
and writes a stub file with classes, enums, functions, constants and docs.

Anything that cannot be expressed as a valid annotation becomes `Any`.

Usage (needs the pixi env for LD_LIBRARY_PATH):
    pixi run python typings/generate_gymapi_stub.py [-o OUTPUT] [--allow-missing]
"""

import argparse
import ast
import builtins
import importlib
import inspect
import keyword
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUTPUT = os.path.join(HERE, "isaacgym-stubs", "gymapi.pyi")

TYPING_NAMES = {
    "Any", "Callable", "Dict", "Iterable", "Iterator", "List", "Optional",
    "Sequence", "Set", "Tuple", "Union",
}
BUILTIN_TYPES = {
    "bool", "bytes", "complex", "dict", "float", "int", "list", "object",
    "set", "slice", "str", "tuple", "type", "None",
}
# pybind11 spells some types in ways that are not Python
TYPE_REPLACEMENTS = {
    "buffer": "Any", "capsule": "Any", "handle": "Any", "function": "Callable[..., Any]",
    "numpy.ndarray": "numpy.ndarray", "iterator": "Iterator[Any]", "sequence": "Sequence[Any]",
}
SKIP_CLASS_ATTRS = {
    "__dict__", "__doc__", "__module__", "__weakref__", "__qualname__",
    "__entries", "__members__", "__slotnames__",
}
OPEN, CLOSE = "([{<", ")]}>"
# ast.Index only exists (and is needed) before Python 3.9
ALLOWED_TYPE_NODES = tuple(
    getattr(ast, n) for n in ("Subscript", "Tuple", "Index", "Load", "Constant", "List", "Slice")
    if hasattr(ast, n)
)


# --------------------------------------------------------------------- parsing
def split_top_level(text, sep=","):
    """Split on `sep` where it is not nested inside brackets or quotes."""
    parts, depth, quote, start = [], 0, None, 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch in OPEN:
            depth += 1
        elif ch in CLOSE:
            depth -= 1
        elif depth == 0 and text.startswith(sep, i):
            parts.append(text[start:i])
            start = i + len(sep)
    parts.append(text[start:])
    return [p.strip() for p in parts]


def find_signatures(name, doc):
    """Return [(params_text, return_text)] for each pybind11 signature line of `name`."""
    sigs = []
    pattern = re.compile(r"^\s*(?:\d+\.\s+)?" + re.escape(name) + r"\((.*)\)\s*->\s*(.+?)\s*$")
    for line in (doc or "").splitlines():
        m = pattern.match(line)
        if m and m.group(1) not in ("*args, **kwargs",):
            sigs.append((m.group(1), m.group(2)))
    return sigs


def description(name, doc):
    """Docstring text with the signature / 'Overloaded function.' lines removed."""
    lines = []
    for line in (doc or "").splitlines():
        stripped = line.strip()
        if re.match(r"^(?:\d+\.\s+)?" + re.escape(name) + r"\(.*\)\s*(->.*)?$", stripped):
            continue
        if stripped == "Overloaded function.":
            continue
        lines.append(line)
    return inspect.cleandoc("\n".join(lines)).strip()


class TypeCleaner:
    def __init__(self, module_prefix, known_names):
        self.module_prefix = module_prefix
        self.known = set(known_names)
        # Opaque handle classes (Env, Sim, Viewer, ...): pybind11 passes them as
        # C++ pointers, which accept None (e.g. viewer_camera_look_at(viewer, None, ...))
        self.nullable_params = set()

    def __call__(self, text):
        t = text.strip().replace(self.module_prefix, "")
        t = re.sub(r"\b(?:\w+::)+(\w+)", r"\1", t)  # carb::gym::Gym -> Gym
        t = self._strip_ndarray_params(t)
        for old, new in TYPE_REPLACEMENTS.items():
            t = re.sub(r"(?<![\w.])" + re.escape(old) + r"(?![\w.\[])", new, t)
        try:
            node = ast.parse(t, mode="eval").body
        except SyntaxError:
            return "Any"
        return t if self._valid(node) else "Any"

    @staticmethod
    def _strip_ndarray_params(t):
        # numpy.ndarray[numpy.float32[3, 1]] -> numpy.ndarray
        out, i = [], 0
        key = "numpy.ndarray["
        while True:
            j = t.find(key, i)
            if j < 0:
                out.append(t[i:])
                return "".join(out)
            out.append(t[i:j] + "numpy.ndarray")
            depth, k = 0, j + len(key) - 1
            while k < len(t):
                depth += t[k] == "["
                depth -= t[k] == "]"
                k += 1
                if depth == 0:
                    break
            i = k

    def _valid(self, node):
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name):
                if sub.id not in self.known | BUILTIN_TYPES | TYPING_NAMES | {"numpy"}:
                    return False
            elif isinstance(sub, ast.Attribute):
                root = sub
                while isinstance(root, ast.Attribute):
                    root = root.value
                if not (isinstance(root, ast.Name) and root.id == "numpy"):
                    return False
            elif isinstance(sub, ast.Constant) and sub.value not in (None, Ellipsis):
                return False  # e.g. float[3]
            elif not isinstance(sub, ALLOWED_TYPE_NODES):
                return False
        return True


# -------------------------------------------------------------------- emitting
def docstring_lines(text, indent):
    if not text:
        return []
    text = text.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    if text.endswith('"'):
        text += " "
    body = "\n".join((indent + l) if l.strip() else "" for l in text.splitlines())
    return [indent + '"""' + body.lstrip() + '"""']


def valid_python(src):
    try:
        ast.parse(src)
        return True
    except SyntaxError:
        return False


def build_def(name, params_text, ret_text, clean, is_method, decorators, indent):
    params = []
    for i, p in enumerate(split_top_level(params_text) if params_text.strip() else []):
        default = ""
        head = p
        eq = split_top_level(p, " = ")
        if len(eq) > 1:
            head, default = eq[0], " = ..."
        colon = split_top_level(head, ":")
        pname = colon[0].strip()
        bare = pname.lstrip("*")
        if keyword.iskeyword(bare) or not bare.isidentifier():
            pname = pname[: len(pname) - len(bare)] + "arg%d" % i
        if is_method and i == 0 and pname == "self":
            params.append("self")
            continue
        ann = clean(colon[1]) if len(colon) > 1 else ""
        if ann in clean.nullable_params:
            ann = "Optional[%s]" % ann
        ann = ": " + ann if ann else ""
        params.append(pname + ann + default)
    if is_method and (not params or params[0] != "self") and "@staticmethod" not in decorators:
        params.insert(0, "self")
    line = "%sdef %s(%s) -> %s: ..." % (indent, name, ", ".join(params), clean(ret_text))
    deco = ["%s%s" % (indent, d) for d in decorators]
    if valid_python("\n".join(l.strip() for l in deco + [line.strip()])):
        return deco + [line]
    fallback_params = ("self, " if is_method and "@staticmethod" not in decorators else "")
    return deco + ["%sdef %s(%s*args: Any, **kwargs: Any) -> Any: ..." % (indent, name, fallback_params)]


def emit_callable(name, obj, clean, is_method, indent, extra_decorators=()):
    doc = getattr(obj, "__doc__", None) or ""
    sigs = find_signatures(name, doc)
    desc = description(name, doc)
    lines = []
    if not sigs:
        try:  # plain Python function
            sig = str(inspect.signature(obj))
            params = sig[1:sig.rindex(")")]
            params = re.sub(r"=[^,]+", "=...", params)
            line = "%sdef %s(%s) -> Any: ..." % (indent, name, params)
            if valid_python(line.strip()):
                return ["%s%s" % (indent, d) for d in extra_decorators] + [line]
        except (TypeError, ValueError):
            pass
        sigs = [("*args: Any, **kwargs: Any", "Any")]
    overloaded = len(sigs) > 1
    for params, ret in sigs:
        decos = list(extra_decorators) + (["@overload"] if overloaded else [])
        lines += build_def(name, params, ret, clean, is_method, decos, indent)
    if desc and lines:
        # attach the description to the last definition
        last = lines.pop()
        lines.append(last[: -len(" ...")])
        lines += docstring_lines(desc, indent + "    ")
    return lines


def property_type(prop, clean):
    fget = getattr(prop, "fget", None)
    sigs = find_signatures("", getattr(fget, "__doc__", "") or "") if fget else []
    if not sigs and fget is not None:
        m = re.search(r"->\s*(.+)", (getattr(fget, "__doc__", "") or "").splitlines()[0]
                      if getattr(fget, "__doc__", "") else "")
        if m:
            return clean(m.group(1))
    return clean(sigs[0][1]) if sigs else "Any"


def emit_enum(cls):
    # pybind11 enums are not int subclasses at runtime, but they convert to int
    # implicitly (e.g. AssetOptions.default_dof_drive_mode: int = DOF_MODE_POS),
    # so declaring them as int matches how they are used.
    lines = ["class %s(int):" % cls.__name__]
    doc = (cls.__doc__ or "").strip()
    lines += docstring_lines(inspect.cleandoc(doc), "    ") if doc else []
    for member in cls.__members__:
        lines.append("    %s: ClassVar[%s]" % (member, cls.__name__))
    lines += [
        "    def __new__(cls, value: int) -> %s: ..." % cls.__name__,
        "    @property",
        "    def name(self) -> str: ...",
        "    @property",
        "    def value(self) -> int: ...",
    ]
    return lines


def emit_class(cls, clean, module_classes):
    bases = [b.__name__ for b in cls.__bases__ if b.__name__ in module_classes]
    lines = ["class %s%s:" % (cls.__name__, "(%s)" % ", ".join(bases) if bases else "")]
    doc = (cls.__doc__ or "").strip()
    body = docstring_lines(inspect.cleandoc(doc), "    ") if doc else []
    for attr, raw in sorted(vars(cls).items()):
        if attr in SKIP_CLASS_ATTRS:
            continue
        if keyword.iskeyword(attr):
            # e.g. `lambda`: not declarable in a stub, reachable only via getattr()
            body.append("    # %s: skipped, Python keyword (use getattr(obj, %r))" % (attr, attr))
            continue
        kind = type(raw).__name__
        if kind == "pybind11_static_property":  # subclass of property: check first
            body.append("    %s: ClassVar[Any]" % attr)
        elif isinstance(raw, property):
            ptype = property_type(raw, clean)
            pdoc = (raw.__doc__ or "").strip()
            if raw.fset is None:
                body += ["    @property", "    def %s(self) -> %s:%s" % (attr, ptype, "" if pdoc else " ...")]
                body += docstring_lines(pdoc, "        ")
            else:
                body.append("    %s: %s" % (attr, ptype))
                body += docstring_lines(pdoc, "    ")
        elif isinstance(raw, staticmethod):
            body += emit_callable(attr, raw.__func__, clean, True, "    ", ["@staticmethod"])
        elif isinstance(raw, classmethod):
            body += emit_callable(attr, raw.__func__, clean, True, "    ", ["@classmethod"])
        elif callable(raw) and kind not in ("type", "pybind11_type"):
            doc = getattr(raw, "__doc__", "") or ""
            if attr.startswith("__") and not find_signatures(attr, doc):
                continue  # inherited/default dunder without a pybind11 signature
            body += emit_callable(attr, raw, clean, True, "    ")
        elif not attr.startswith("_"):
            tname = type(raw).__name__
            body.append("    %s: ClassVar[%s]" % (attr, tname if tname in module_classes or tname in BUILTIN_TYPES else "Any"))
    return lines + (body or ["    ..."])


# ------------------------------------------------------------------------ main
def generate(allow_missing):
    gymapi = importlib.import_module("isaacgym.gymapi")
    v = sys.version_info
    binding = importlib.import_module("isaacgym._bindings.linux-x86_64.gym_%d%d" % (v[0], v[1]))
    prefix = binding.__name__ + "."

    names = sorted(n for n in dir(binding) if not n.startswith("_"))
    module_classes = {n for n in names if inspect.isclass(getattr(binding, n))}
    clean = TypeCleaner(prefix, module_classes)

    enums = [n for n in names if n in module_classes and hasattr(getattr(binding, n), "__members__")]
    classes = [n for n in names if n in module_classes and n not in enums]
    funcs = [n for n in names if n not in module_classes and callable(getattr(binding, n))]
    values = [n for n in names if n not in module_classes and n not in funcs]
    clean.nullable_params = {
        n for n in classes
        if not any(isinstance(v, property) for v in vars(getattr(binding, n)).values())
    }

    # Python-level helpers defined in gymapi.py itself (not from the binding)
    py_funcs = sorted(
        n for n, obj in vars(gymapi).items()
        if not n.startswith("_") and inspect.isfunction(obj)
        and obj.__module__ == gymapi.__name__ and n not in names
    )

    out = [
        "# Generated by typings/generate_gymapi_stub.py from %s -- do not edit." % binding.__name__,
        "# Regenerate: pixi run python typings/generate_gymapi_stub.py",
        "from typing import Any, Callable, ClassVar, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, Union, overload",
        "",
        "import numpy",
        "",
    ]
    for n in enums:
        out += emit_enum(getattr(binding, n)) + [""]
    # emit base classes before subclasses
    ordered, seen = [], set()

    def visit(n):
        if n in seen:
            return
        seen.add(n)
        for b in getattr(binding, n).__bases__:
            if b.__name__ in classes:
                visit(b.__name__)
        ordered.append(n)

    for n in classes:
        visit(n)
    for n in ordered:
        out += emit_class(getattr(binding, n), clean, module_classes) + [""]
    for n in funcs:
        out += emit_callable(n, getattr(binding, n), clean, False, "") + [""]
    for n in py_funcs:
        out += emit_callable(n, getattr(gymapi, n), clean, False, "") + [""]
    for n in values:
        tname = type(getattr(binding, n)).__name__
        out.append("%s: %s" % (n, tname if tname in module_classes or tname in BUILTIN_TYPES else "Any"))
    if allow_missing:
        out += ["", "def __getattr__(name: str) -> Any: ..."]

    src = "\n".join(out).rstrip() + "\n"
    ast.parse(src)  # fail loudly rather than write a broken stub
    stats = dict(enums=len(enums), classes=len(classes), functions=len(funcs) + len(py_funcs),
                 constants=len(values), any_fallbacks=src.count("*args: Any, **kwargs: Any"))
    return src, stats


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("-o", "--output", default=DEFAULT_OUTPUT, help="where to write the .pyi")
    parser.add_argument("--allow-missing", action="store_true",
                        help="add a module __getattr__ so unknown names are Any instead of errors")
    args = parser.parse_args()

    src, stats = generate(args.allow_missing)
    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    with open(args.output, "w") as f:
        f.write(src)
    py_typed = os.path.join(os.path.dirname(args.output), "py.typed")
    if not os.path.exists(py_typed):
        with open(py_typed, "w") as f:
            f.write("partial\n")  # only gymapi is stubbed; other isaacgym modules use the source
    print("Wrote %s (%s)" % (args.output, ", ".join("%s=%d" % kv for kv in stats.items())))


if __name__ == "__main__":
    main()
