"""Only undefined Python names. Inspect candidate blobs without importing anything from the delivery."""
import ast
import builtins
import symtable

try:
    from pyflakes.checker import Checker
    from pyflakes.messages import UndefinedName
except ImportError:
    Checker = None


def undefined(source, filename):
    """(line, name) pairs. Syntax errors and other diagnostics belong to the usual tests."""
    try:
        tree = ast.parse(source, filename)
        if Checker:
            return sorted((m.lineno, m.message_args[0]) for m in Checker(tree, filename).messages
                          if type(m) is UndefinedName)
        table = symtable.symtable(source, filename, "exec")
    except (SyntaxError, ValueError):
        return []

    # symtable resolves locals, comprehensions, closures and nonlocals for us. Only a global
    # reference with no module binding (including writes via 'global') can be missing.
    known = set(vars(builtins)) | {"__file__", "__builtins__", "__cached__", "__annotations__"}
    if filename.rsplit("/", 1)[-1] == "__init__.py":
        known.add("__path__")
    references = set()

    def collect(scope):
        for symbol in scope.get_symbols():
            if scope is table or symbol.is_global():
                if symbol.is_assigned() or symbol.is_imported():
                    known.add(symbol.get_name())
                if symbol.is_referenced():
                    references.add(symbol.get_name())
        for child in scope.get_children():
            collect(child)

    collect(table)
    missing = references - known
    if not missing or any(isinstance(n, ast.ImportFrom) and n.names[0].name == "*" for n in tree.body):
        return []

    # Use the scope of the actual read for its line, not another function's same-named parameter.
    found = []

    def visit(node, scope):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in missing:
            if node.id in scope.get_identifiers() and scope.lookup(node.id).is_global():
                found.append((node.lineno, node.id))
        if isinstance(node, ast.Try) and any(isinstance(exc, ast.Name) and exc.id == "NameError"
                                             for h in node.handlers if h.type for exc in ast.walk(h.type)):
            for child in node.handlers + node.orelse + node.finalbody:
                visit(child, scope)
            return
        kind = type(node).__name__.lower()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
                             ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            name = getattr(node, "name", "genexpr" if kind == "generatorexp" else kind)
            inner = next((c for c in scope.get_children()
                          if c.get_lineno() == node.lineno and c.get_name() == name), scope)
            if hasattr(node, "generators"):
                # The first iterable is evaluated in the enclosing scope, even for generators.
                first = node.generators[0].iter
                visit(first, scope)
                for generator in node.generators:
                    for child in ast.iter_child_nodes(generator):
                        if child is not first:
                            visit(child, inner)
            for field, value in ast.iter_fields(node):
                if field == "generators":
                    continue
                for child in value if isinstance(value, list) else [value]:
                    if isinstance(child, ast.AST):
                        visit(child, inner if field in ("body", "elt", "key", "value") else scope)
        else:
            for child in ast.iter_child_nodes(node):
                visit(child, scope)

    visit(tree, table)
    return sorted(found)
