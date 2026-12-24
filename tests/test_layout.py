"""The package layout: no module at the root, every package directory documented with its
public modules, absolute imports that all resolve, data paths that exist, and imports that
follow the layer order without a cycle."""
import ast
import functools
import importlib
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PACKAGE = SRC / "obs"
LAUNCHERS = (ROOT / "bin" / "obs", ROOT / "bin" / "session-logs")
# The layer order in AGENTS.md: a subsystem imports only its own entry or an earlier one,
# and the subsystems of one entry import each other only without a cycle. `obs.__main__`,
# the `python -m obs` entry point, sits above every layer.
LAYERS = [("state", "intervals", "quiet_hours", "evidence", "decoder"), ("index",), ("harness", "work", "environment"),
          ("timing", "views", "spend", "evals"), ("outcomes", "drift", "cleanup", "session_logs", "pilots"),
          ("reports", "collect"), ("postmortem",), ("dashboard",), ("commands", "cli")]
ENTRY_POINT = "obs.__main__"
# The order inside postmortem: a module imports only modules of an earlier rank.
POSTMORTEM_ORDER = {"metadata": 0, "eligibility": 1, "task_profile": 1, "filing": 2, "investigate": 3}

# (module, constant) pairs naming a data path the module reads; later tasks move rows here
# as the constants move.
DATA_PATHS = (
    ("obs.views.holders", "SQL"),
    ("obs.views.context", "PARTS"),
    ("obs.reports._usage_cohort", "SQL"),
    ("obs.views.apply", "VIEWS"),
    ("obs.views.apply", "OWNER_STAGES"),
    ("obs.views.reuse", "SQL"),
    ("obs.dashboard.snapshot", "SQL"),
    ("obs.dashboard.snapshot", "PAGE"),
    ("obs.cleanup._retained", "TASKS_SCHEMAS"),
    ("obs.cleanup._retained", "LORE_SCHEMAS"),
    ("obs.drift._catalog", "METRICS"),
)


def sources(*roots):
    """Every .py file under the given directories, plus any given file."""
    found = []
    for root in roots:
        if root.is_file():
            found.append(root)
        else:
            found += [p for p in sorted(root.rglob("*.py")) if "__pycache__" not in p.parts]
    return found


@functools.cache
def bound_names(path):
    """The names a module binds at its top level, inside top-level if/try/with blocks too."""
    names, pending = set(), list(ast.parse(path.read_text(), str(path)).body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name))
        elif isinstance(node, (ast.If, ast.Try, ast.With)):
            pending += [*node.body, *getattr(node, "orelse", []), *getattr(node, "finalbody", []),
                        *[s for h in getattr(node, "handlers", []) for s in h.body]]
    return names


def module_file(dotted):
    """The file a dotted obs module name imports, or None."""
    path = SRC.joinpath(*dotted.split("."))
    if (path / "__init__.py").is_file():
        return path / "__init__.py"
    if path.with_suffix(".py").is_file():
        return path.with_suffix(".py")
    return None


def module_name(path):
    """The dotted name of a module file under src/."""
    parts = path.relative_to(SRC).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


@functools.cache
def import_graph():
    """{importer: {(imported module, line)}} over every module under src/obs/, module- and
    function-level imports alike; `from package import module` names the module."""
    graph = {}
    for path in sources(PACKAGE):
        edges = graph.setdefault(module_name(path), set())
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                targets = [f"{node.module}.{alias.name}" if module_file(f"{node.module}.{alias.name}")
                           else node.module for alias in node.names]
            else:
                continue
            edges.update((target, node.lineno) for target in targets
                         if target.split(".")[0] == "obs" and module_file(target))
    return graph


def subsystem(module):
    """The subsystem a module belongs to: its package below obs, or a top-level module's name."""
    return module.split(".")[1] if "." in module else module


def caller_label(path):
    """A caller's name in failure messages: its dotted module name, or its repository path."""
    return module_name(path) if path.is_relative_to(PACKAGE) else str(path.relative_to(ROOT))


def caller_subsystem(path):
    """The subsystem a caller belongs to; None for a script or a launcher, outside every one."""
    return subsystem(module_name(path)) if path.is_relative_to(PACKAGE) else None


@functools.cache
def file_imports(path):
    """(line, target, name, bound) for every obs import in one file, module- and function-level:
    `target` is the module imported; `name` the name `from target import name` takes from it
    (None when the import binds a module); `bound` the local name holding a bound module."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "obs" and module_file(alias.name):
                    local = alias.asname or "obs"
                    found.append((node.lineno, alias.name, None, (local, alias.name if alias.asname else "obs")))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module \
                and node.module.split(".")[0] == "obs" and module_file(node.module):
            for alias in node.names:
                dotted = f"{node.module}.{alias.name}"
                if module_file(dotted):
                    found.append((node.lineno, dotted, None, (alias.asname or alias.name, dotted)))
                else:
                    found.append((node.lineno, node.module, alias.name, None))
    return found


@functools.cache
def outside_imports():
    """(caller path, line, target module) for every import of a module from outside its
    subsystem: by another subsystem, a top-level module, a script or a launcher. Imports of a
    package itself (`import obs`) name no module and are left out."""
    found = []
    for path in sources(PACKAGE, ROOT / "scripts", *LAUNCHERS):
        source = caller_subsystem(path)
        for line, target, _name, _bound in file_imports(path):
            if module_file(target).name != "__init__.py" and subsystem(target) != source:
                found.append((path, line, target))
    return found


def declared_all(init):
    """The `__all__` list an `__init__.py` assigns."""
    for node in ast.parse(init.read_text()).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            return ast.literal_eval(node.value)
    return None


def package_modules():
    """Every module file under src/obs/ but the `__init__` files and the `python -m obs` entry
    point, as dotted names."""
    return [module_name(path) for path in sources(PACKAGE)
            if path.name != "__init__.py" and module_name(path) != ENTRY_POINT]


def private(name):
    """A leading-underscore name that is not a dunder."""
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def attribute_parts(node):
    """['a', 'b', 'c'] for the expression `a.b.c`, or None when it is not a dotted name."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return [node.id, *reversed(parts)] if isinstance(node, ast.Name) else None


def attribute_module(module, parts):
    """The module `module.<parts>` names, following submodules and the modules each module
    binds by import (`pl.task_records`, where pl imported task_records); None when a part
    names no module."""
    for part in parts:
        if module_file(f"{module}.{part}"):
            module = f"{module}.{part}"
            continue
        rebound = dict(bound for _line, _target, _name, bound in file_imports(module_file(module)) if bound)
        if part not in rebound:
            return None
        module = rebound[part]
    return module


def test_file(dotted):
    """The test module file a dotted name under tests/ imports, or None."""
    path = (ROOT / "tests").joinpath(*dotted.split(".")).with_suffix(".py")
    return path if path.is_file() and path.name.startswith("test_") else None


def defined_cases(path):
    """The TestCase classes a test module defines: classes holding a test method."""
    return {c.name for c in ast.parse(path.read_text()).body if isinstance(c, ast.ClassDef)
            and any(isinstance(f, ast.FunctionDef) and f.name.startswith("test") for f in c.body)}


def cycles(graph):
    """Tarjan's strongly connected components of {node: {node}} larger than one node."""
    index, low, stack, on_stack, found = {}, {}, [], set(), []

    def visit(node):
        index[node] = low[node] = len(index)
        stack.append(node)
        on_stack.add(node)
        for target in sorted(graph.get(node, ())):
            if target not in index:
                visit(target)
                low[node] = min(low[node], low[target])
            elif target in on_stack:
                low[node] = min(low[node], index[target])
        if low[node] == index[node]:
            component = set()
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.add(member)
                if member == node:
                    break
            if len(component) > 1:
                found.append(sorted(component))

    for node in sorted(graph):
        if node not in index:
            visit(node)
    return found


class Layout(unittest.TestCase):
    maxDiff = None

    def test_no_added_harness_native_names_in_consumer(self):
        from obs import decoder
        with tempfile.TemporaryDirectory() as home:
            capabilities = decoder.capabilities({'PATH': os.defpath, 'HOME': home}, ROOT)
        harness = capabilities['harnesses']['agy']
        forbidden = set(harness['index']['known_kinds']) | set(harness['index']['tool_kinds'])
        forbidden.update(item[key] for item in harness['side_inputs'].values()
                         for key in ('path', 'table'))
        forbidden.update(('.gemini', 'antigravity-cli'))
        paths = sorted(p for root in (SRC, ROOT / 'scripts') for p in root.rglob('*')
                       if p.is_file() and '__pycache__' not in p.parts)
        for path in paths:
            text = path.read_text()
            for name in sorted(forbidden):
                # A native name is a whole token; SKILL.md is the shared skill filename.
                pattern = r'(?<!\w)' + re.escape(name) + r'(?!\w|\\?\.md)'
                with self.subTest(path=str(path.relative_to(ROOT)), native=name):
                    self.assertIsNone(re.search(pattern, text))

    def test_no_python_file_at_root(self):
        self.assertEqual(sorted(p.name for p in ROOT.glob("*.py")), [])

    def test_every_package_dir_has_docstring_and_all(self):
        directories = {p.parent for p in sources(PACKAGE)}
        self.assertIn(PACKAGE, directories)
        for directory in sorted(directories):
            with self.subTest(directory=str(directory.relative_to(ROOT))):
                init = directory / "__init__.py"
                self.assertTrue(init.is_file())
                tree = ast.parse(init.read_text())
                docstring = ast.get_docstring(tree)
                self.assertTrue(docstring and docstring.splitlines()[0].strip())
                self.assertTrue(any(isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
                    for node in tree.body))

    def test_imports_are_absolute(self):
        for path in sources(PACKAGE, ROOT / "scripts", *LAUNCHERS):
            for node in ast.walk(ast.parse(path.read_text(), str(path))):
                if isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0, f"{path.relative_to(ROOT)}:{node.lineno}")

    def test_every_import_resolves(self):
        """Module- and function-level alike: a lazy import of a moved name fails only when its
        rare branch runs, so every `obs` import must name a file, or a name its module binds,
        and every `tools` import a file still in tools/."""
        checked = 0
        for path in sources(PACKAGE, ROOT / "scripts", *LAUNCHERS, ROOT / "tests"):
            for node in ast.walk(ast.parse(path.read_text(), str(path))):
                where = f"{path.relative_to(ROOT)}:{getattr(node, 'lineno', 0)}"
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".")[0] == "tools":
                            checked += 1
                            self.assertTrue(ROOT.joinpath(*alias.name.split(".")).with_suffix(".py").is_file(),
                                            f"{where}: {alias.name}")
                        if alias.name.split(".")[0] == "obs":
                            checked += 1
                            self.assertIsNotNone(module_file(alias.name), f"{where}: {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module \
                        and node.module.split(".")[0] == "tools":
                    checked += 1   # tools/ holds vendored copies only; obs's scripts left it
                    self.assertTrue(ROOT.joinpath(*node.module.split(".")).with_suffix(".py").is_file(),
                                    f"{where}: {node.module}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module \
                        and node.module.split(".")[0] == "obs":
                    target = module_file(node.module)
                    self.assertIsNotNone(target, f"{where}: {node.module}")
                    for alias in node.names:
                        checked += 1
                        if target.name == "__init__.py" and module_file(f"{node.module}.{alias.name}"):
                            continue
                        self.assertIn(alias.name, bound_names(target), f"{where}: {node.module}.{alias.name}")
        self.assertGreater(checked, 500)

    def test_layer_order(self):
        rank = {name: position for position, entry in enumerate(LAYERS) for name in entry}
        between, upward, checked = {}, [], 0
        for importer, edges in sorted(import_graph().items()):
            if importer in ("obs", ENTRY_POINT):
                continue
            source = subsystem(importer)
            self.assertIn(source, rank, f"{importer}: subsystem {source} has no layer")
            for target, line in sorted(edges):
                destination = subsystem(target)
                if target == "obs" or destination == source:
                    continue
                checked += 1
                self.assertIn(destination, rank, f"{importer}:{line}: {target} has no layer")
                if rank[destination] > rank[source]:
                    upward.append(f"{importer}:{line} -> {target}")
                between.setdefault(source, set()).add(destination)
        self.assertGreater(checked, 100)
        self.assertEqual(upward, [], "imports of a later layer")
        self.assertEqual(cycles(between), [], "subsystems of one layer import each other in a cycle")

    def test_postmortem_order(self):
        modules = {module_name(path).rpartition(".")[2] for path in sources(PACKAGE / "postmortem")}
        self.assertEqual(modules - {"postmortem"}, set(POSTMORTEM_ORDER))
        backward = []
        for importer, edges in sorted(import_graph().items()):
            if not importer.startswith("obs.postmortem."):
                continue
            for target, line in sorted(edges):
                if target.startswith("obs.postmortem."):
                    low, high = (POSTMORTEM_ORDER[name.rpartition(".")[2]] for name in (target, importer))
                    if low >= high:
                        backward.append(f"{importer}:{line} -> {target}")
        self.assertEqual(backward, [])

    def test_no_module_cycle(self):
        graph = {importer: {target for target, _ in edges if target != importer}
                 for importer, edges in import_graph().items()}
        self.assertGreater(sum(map(len, graph.values())), 200)
        self.assertEqual(cycles(graph), [])

    def test_outside_imports_are_listed_in_all(self):
        """Each `__all__` lists exactly the modules callers outside the subsystem import."""
        imported = {}
        for path, line, target in outside_imports():
            imported.setdefault(target, []).append(f"{caller_label(path)}:{line}")
        self.assertGreater(len(imported), 50)
        unlisted, extra = [], []
        for init in sorted(p for p in sources(PACKAGE) if p.name == "__init__.py"):
            package = module_name(init)
            listed = declared_all(init) or []
            outside = {target.rpartition(".")[2] for target in imported if target.rpartition(".")[0] == package}
            unlisted += [f"{package}.{name} (imported by {', '.join(imported[f'{package}.{name}'])})"
                         for name in sorted(outside - set(listed))]
            extra += [f"{package}.{name}" for name in listed if name not in outside]
        self.assertEqual({"missing from __all__": unlisted, "no outside caller": extra},
                         {"missing from __all__": [], "no outside caller": []},
                         "__all__ against the modules imported from outside their subsystem")

    def test_public_modules_have_outside_callers(self):
        imported = {target for _path, _line, target in outside_imports()}
        lonely = [module for module in package_modules()
                  if not private(module.rpartition(".")[2]) and module not in imported]
        self.assertEqual(lonely, [], "public modules without outside callers")

    def test_internal_modules_have_none(self):
        internal = {module for module in package_modules() if private(module.rpartition(".")[2])}
        self.assertTrue(internal)
        reached = [f"{caller_label(path)}:{line} -> {target}" for path, line, target in outside_imports()
                   if target in internal]
        self.assertEqual(reached, [], "internal modules imported from outside their subsystem")

    def test_no_outside_underscore_names(self):
        """`from m import _x`, or `m._x` on a name an import binds to module m, from outside m's
        subsystem; inside one subsystem the underscore may cross modules, and tests are exempt."""
        offenders, checked = [], 0
        for path in sources(PACKAGE, ROOT / "scripts", *LAUNCHERS):
            source, label = caller_subsystem(path), caller_label(path)
            bindings = {}
            for line, target, name, bound in file_imports(path):
                if bound:
                    bindings.setdefault(bound[0], set()).add(bound[1])
                elif private(name) and subsystem(target) != source:
                    offenders.append(f"{label}:{line}: from {target} import {name}")
            for node in ast.walk(ast.parse(path.read_text(), str(path))):
                if not isinstance(node, ast.Attribute):
                    continue
                parts = attribute_parts(node.value)
                if not parts or parts[0] not in bindings:
                    continue
                for module in sorted(bindings[parts[0]]):
                    target = attribute_module(module, parts[1:])
                    if target is None:
                        continue
                    checked += 1
                    if private(node.attr) and subsystem(target) != source:
                        offenders.append(f"{label}:{node.lineno}: {target}.{node.attr}")
        self.assertGreater(checked, 500)
        self.assertEqual(offenders, [], "underscore names used from outside their subsystem")

    def test_tests_mirror_the_package(self):
        """tests/<subsystem>/ mirrors src/obs/<subsystem>/: each directory is a package, only the
        six repository checks sit directly under tests/, and a test module uses from another
        only constants and helpers (a TestCase it imported or subclassed would run once per
        importing module), whether by `from m import Case`, `m.Case` or `pkg.m.Case`; tests/support/
        imports no test module, so helpers shared by tests live in support."""
        tests = ROOT / "tests"
        subsystems = {p.name for p in PACKAGE.iterdir() if (p / "__init__.py").is_file()}
        self.assertFalse((tests / "__init__.py").exists(), "tests/ itself has no __init__.py")
        directories = {p.name for p in tests.iterdir() if p.is_dir() and p.name != "__pycache__"}
        self.assertEqual(sorted(directories - subsystems - {"fixtures", "support"}), [])
        for name in sorted(directories - {"fixtures"}):
            self.assertEqual((tests / name / "__init__.py").read_text(), "", f"tests/{name}/__init__.py")
        self.assertEqual(sorted(p.name for p in tests.glob("test_*.py")),
                         ["test_check_gate.py", "test_cli_dispatch.py", "test_cli_surface.py",
                          "test_launchers.py", "test_layout.py", "test_lineage_guard.py"])
        offenders, inverted, checked = [], [], 0
        for path in sources(tests):
            tree, label = ast.parse(path.read_text(), str(path)), path.relative_to(ROOT)
            modules = {}   # local name -> dotted name of the test module (or package) it holds
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if path.is_relative_to(tests / "support") and test_file(alias.name):
                            inverted.append(f"{label}:{node.lineno}: import {alias.name}")
                        if alias.asname:
                            modules[alias.asname] = alias.name
                        else:
                            modules[alias.name.split(".")[0]] = alias.name.split(".")[0]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    for alias in node.names:
                        dotted = f"{node.module}.{alias.name}"
                        if test_file(dotted):
                            modules[alias.asname or alias.name] = dotted
                        elif target := test_file(node.module):
                            checked += 1
                            if alias.name in defined_cases(target):
                                offenders.append(f"{label}:{node.lineno}: from {node.module} import {alias.name}")
                            if path.is_relative_to(tests / "support"):
                                inverted.append(f"{label}:{node.lineno}: from {node.module} import {alias.name}")
            if path.is_relative_to(tests / "support"):
                inverted += [f"{label}: {dotted}" for dotted in modules.values() if test_file(dotted)]
            for node in ast.walk(tree):
                parts = attribute_parts(node) if isinstance(node, ast.Attribute) else None
                if not parts or parts[0] not in modules:
                    continue
                dotted = ".".join([modules[parts[0]], *parts[1:-1]])
                if target := test_file(dotted):
                    checked += 1
                    if parts[-1] in defined_cases(target):
                        offenders.append(f"{label}:{node.lineno}: {dotted}.{parts[-1]}")
        self.assertGreater(checked, 10)
        self.assertEqual(offenders, [], "TestCases used from another test module run once per importer")
        self.assertEqual(inverted, [], "tests/support/ modules import test modules: move the helper into support")

    def test_main_guards_sit_at_end_of_test_modules(self):
        """A mid-file `if __name__ == "__main__":` silently skips every test class defined below
        it on direct script execution."""
        def is_main_guard(node):
            if not (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                    and len(node.test.ops) == 1 and isinstance(node.test.ops[0], ast.Eq)
                    and len(node.test.comparators) == 1):
                return False
            pair = (node.test.left, node.test.comparators[0])
            return (any(isinstance(x, ast.Name) and x.id == "__name__" for x in pair)
                    and any(isinstance(x, ast.Constant) and x.value == "__main__" for x in pair))

        offenders = []
        for path in sources(ROOT / "tests"):
            if not path.name.startswith("test_"):
                continue
            body = ast.parse(path.read_text(), str(path)).body
            guards = [i for i, node in enumerate(body) if is_main_guard(node)]
            if len(guards) > 1:
                lines = ", ".join(str(body[i].lineno) for i in guards)
                offenders.append(f"{path.relative_to(ROOT)}: duplicate __main__ guards at lines {lines}")
            for i in guards:
                trailing = [n.name for n in body[i + 1:]
                            if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))]
                if trailing:
                    offenders.append(f"{path.relative_to(ROOT)}:{body[i].lineno}: trailing {', '.join(trailing)}")
        self.assertEqual(offenders, [], "mid-file or duplicate __main__ guards in tests/")

    def test_subprocesses_build_environments_key_by_key(self):
        """Tests never copy host `os.environ` into a subprocess `env=` or omit `env=` on
        `subprocess.{run,Popen,check_output,check_call}`, so credentials cannot leak into
        failure tracebacks."""
        from unittest import mock
        from support.subprocess_env import subprocess_env

        with mock.patch.dict(os.environ, {"PATH": "/usr/bin", "OBS_SECRET_SENTINEL": "leaked"}, clear=True):
            built = subprocess_env("/tmp/test-home", xdg_config_home="/tmp/cfg",
                                   xdg_state_home="/tmp/state", git=True, TOKEN="fake", OMIT=None)
        self.assertEqual(built, {
            "PATH": "/usr/bin", "HOME": "/tmp/test-home",
            "XDG_CONFIG_HOME": "/tmp/cfg", "XDG_STATE_HOME": "/tmp/state",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "TOKEN": "fake",
        })
        self.assertNotIn("OBS_SECRET_SENTINEL", built)

        def is_os_environ(node):
            return (isinstance(node, ast.Attribute) and node.attr == "environ"
                    and isinstance(node.value, ast.Name) and node.value.id == "os")

        offenders = []
        for path in sources(ROOT / "tests"):
            tree = ast.parse(path.read_text(), str(path))
            rel = path.relative_to(ROOT)
            for node in ast.walk(tree):
                if isinstance(node, ast.Dict):
                    for key, value in zip(node.keys, node.values):
                        if key is None and is_os_environ(value):
                            offenders.append(f"{rel}:{node.lineno}: **os.environ copy")
                elif isinstance(node, ast.Call):
                    if (isinstance(node.func, ast.Attribute)
                            and node.func.attr in ("copy", "items")
                            and is_os_environ(node.func.value)):
                        offenders.append(f"{rel}:{node.lineno}: os.environ.{node.func.attr}() copy")
                    elif (isinstance(node.func, ast.Name) and node.func.id == "dict"
                            and node.args and is_os_environ(node.args[0])):
                        offenders.append(f"{rel}:{node.lineno}: dict(os.environ) copy")
                    elif (isinstance(node.func, ast.Attribute)
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id == "subprocess"
                            and node.func.attr in ("run", "Popen", "check_output", "check_call")):
                        has_env = any(kw.arg == "env" or kw.arg is None for kw in node.keywords)
                        if not has_env:
                            offenders.append(f"{rel}:{node.lineno}: subprocess.{node.func.attr} without env=")
        self.assertEqual(offenders, [], "subprocess env copies or missing env= in tests/")

    def test_data_paths_exist(self):
        for module, constant in DATA_PATHS:
            with self.subTest(module=module, constant=constant):
                path = getattr(importlib.import_module(module), constant)
                self.assertTrue(Path(path).exists(), path)
                self.assertTrue(Path(path).resolve().is_relative_to(ROOT))

    def test_retained_import_fails_without_schemas(self):
        """Each vendored schema directory is required, and an empty one fails at import too."""
        tasks, lore = Path("vendor/tasks/schemas"), Path("vendor/lore/schemas")
        cases = {  # vendored directories copied, directories left empty: the expected refusal
            "neither": ((), (), f"{{root}}/{tasks} is not a directory"),
            "tasks only": ((tasks,), (), f"{{root}}/{lore} is not a directory"),
            "lore only": ((lore,), (), f"{{root}}/{tasks} is not a directory"),
            "tasks empty": ((lore,), (tasks,), f"{{root}}/{tasks} lacks retained-operation.schema.json"),
            "lore empty": ((tasks,), (lore,), f"{{root}}/{lore} lacks record.schema.json"),
        }
        for case, (copied, empty, refusal) in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                shutil.copytree(SRC, root / "src", ignore=shutil.ignore_patterns("__pycache__"))
                for directory in copied:
                    shutil.copytree(ROOT / directory, root / directory)
                for directory in empty:
                    (root / directory).mkdir(parents=True)
                (root / "home").mkdir()
                env = {"PATH": os.environ["PATH"], "HOME": str(root / "home")}
                code = "import sys; sys.path.insert(0, sys.argv[1]); import obs.cleanup._retained"
                done = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(root / "src")],
                                      cwd=root, env=env, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(f"FileNotFoundError: retained-item schemas missing: {refusal.format(root=root)}",
                              done.stderr)


class RetiredNativeFormatParsers(unittest.TestCase):
    def test_retired_files_are_absent(self):
        paths = ("src/obs/pilots/exposure.py", "scripts/context_exposure_pilot.py",
                 "evals/context-exposure", "docs/context-exposure-pilot.md",
                 "src/obs/harness/codex.py", "src/obs/evidence/codex_runs.py",
                 "src/obs/evidence/codex_outcomes.py", "src/obs/evidence/skill_reads.py",
                 "src/obs/evidence/truncation.py")
        for path in paths:
            with self.subTest(path=path):
                self.assertFalse((ROOT / path).exists())

    def test_retired_exports_and_helpers_are_absent(self):
        from obs import harness, pilots
        from obs.evidence import calls, call_targets
        from obs.harness import stores
        from obs.index import db
        self.assertNotIn("codex", harness.__all__)
        self.assertNotIn("exposure", pilots.__all__)
        for module, names in ((stores, ("paths", "_codex_roots")), (db, ("normalize_usage",)),
                              (calls, ("CLAUDE_WRITERS",)), (call_targets, ("_codex", "tools"))):
            self.assertFalse(set(names) & vars(module).keys())
        self.assertFalse(any(name.startswith("codex_") for name in vars(calls)))


if __name__ == "__main__":
    unittest.main()
