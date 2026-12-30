"""A merge can rename a function on one side while the other side still calls it: no conflict, and an error only when
that line runs. Every name our modules take from each other must exist."""
import ast
import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("folder", ["server", "worker", "adapters", "common"])
def test_names_taken_from_other_modules_exist(folder):
    import server.app  # noqa: F401  (the order the service itself loads them in)
    missing = []
    for path in sorted((ROOT / folder).glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        ours, taken = {}, set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in ("server", "worker", "adapters", "common"):
                ours |= {a.asname or a.name: node.module + "." + a.name for a in node.names}
            elif isinstance(node, ast.arg):
                taken.add(node.arg)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                taken.add(node.id)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and isinstance(node.value, ast.Name)):
                continue
            name = node.value.id
            if name in ours and name not in taken:
                try:
                    module = importlib.import_module(ours[name])
                except ImportError:      # a function or a value, not a module
                    continue
                if not hasattr(module, node.attr):
                    missing.append(f"{path.name}:{node.lineno} {name}.{node.attr}")
    assert not missing
