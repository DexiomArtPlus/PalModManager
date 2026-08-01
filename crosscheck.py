"""Verify attribute access on known objects: app.X / lib.X / grid_view.X."""
import ast, sys
from pathlib import Path

TARGETS = {"app": "App", "lib": "Library", "grid_view": "ModGrid"}
TK = {"pack","pack_forget","after","destroy","configure","bind","winfo_width","master",
      "title","deiconify","lift","grab_set","transient","geometry","place","update"}

tree = ast.parse(Path(sys.argv[1]).read_text(encoding="utf-8"))
classes = {}
for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
    names = set(TK)
    for n in ast.walk(cls):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(n.name)
        elif isinstance(n, ast.Assign):
            stack = list(n.targets)
            while stack:
                t = stack.pop()
                if isinstance(t, (ast.Tuple, ast.List)):
                    stack.extend(t.elts)
                elif isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) \
                        and t.value.id == "self":
                    names.add(t.attr)
                elif isinstance(t, ast.Name):
                    names.add(t.id)
        elif isinstance(n, ast.AnnAssign):
            t = n.target
            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) \
                    and t.value.id == "self":
                names.add(t.attr)
            elif isinstance(t, ast.Name):
                names.add(t.id)
    classes[cls.name] = names

bad = []
for n in ast.walk(tree):
    if not isinstance(n, ast.Attribute) or not isinstance(n.ctx, ast.Load):
        continue
    base = n.value
    var = None
    if isinstance(base, ast.Name) and base.id in TARGETS:
        var = base.id
    elif isinstance(base, ast.Attribute) and base.attr in TARGETS \
            and isinstance(base.value, ast.Name) and base.value.id == "self":
        var = base.attr
    if var is None:
        continue
    owner = TARGETS[var]
    if owner in classes and n.attr not in classes[owner]:
        bad.append((var, owner, n.attr, n.lineno))

if bad:
    for var, owner, attr, line in sorted(set(bad)):
        print(f"  MISSING  {var}.{attr}  -> {owner} has no such member  (line {line})")
else:
    print("  crosscheck: app./lib./grid_view. attribute access all resolves")
sys.exit(1 if bad else 0)
