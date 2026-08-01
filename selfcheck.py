"""Find self.<attr> references that nothing in the class ever defines."""
import ast, sys
from pathlib import Path

# inherited from tk.Frame / Toplevel / Canvas and friends
TK_INHERITED = {
    "pack","pack_forget","grid","grid_forget","grid_propagate","place","place_forget",
    "bind","bind_all","unbind","after","after_cancel","after_idle","configure","config",
    "cget","destroy","update","update_idletasks","winfo_width","winfo_height",
    "winfo_x","winfo_y","winfo_rootx","winfo_rooty","winfo_exists","winfo_children",
    "master","tk","children","title","geometry","minsize","maxsize","iconphoto",
    "iconbitmap","protocol","deiconify","withdraw","lift","focus_set","focus_force",
    "grab_set","grab_release","transient","state","wait_window","mainloop","quit",
    "columnconfigure","rowconfigure","register","nametowidget","clipboard_get",
    "attributes","overrideredirect","resizable","call","wm_attributes",
    "winfo_reqwidth","winfo_reqheight","winfo_screenwidth","winfo_screenheight",
    "winfo_ismapped","winfo_toplevel","winfo_pointerxy","winfo_id",
}

def _collect(target, defined):
    """Handle a = b, (a, b) = ..., [a, b] = ..., self.x = ... uniformly."""
    if isinstance(target, (ast.Tuple, ast.List)):
        for el in target.elts:
            _collect(el, defined)
    elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) \
            and target.value.id == "self":
        defined.add(target.attr)
    elif isinstance(target, ast.Name):
        defined.add(target.id)
    elif isinstance(target, ast.Starred):
        _collect(target.value, defined)


def check(path):
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    problems = []
    for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
        defined = set(TK_INHERITED)
        for n in ast.walk(cls):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defined.add(n.name)
            elif isinstance(n, ast.Assign):
                for t in n.targets:
                    _collect(t, defined)
                # ctypes.Structure declares its attributes via _fields_
                if any(isinstance(t, ast.Name) and t.id == "_fields_"
                       for t in n.targets) and isinstance(n.value, (ast.List, ast.Tuple)):
                    for el in n.value.elts:
                        if isinstance(el, (ast.Tuple, ast.List)) and el.elts:
                            first = el.elts[0]
                            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                                defined.add(first.value)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Attribute) \
                    and isinstance(n.target.value, ast.Name) and n.target.value.id == "self":
                defined.add(n.target.attr)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                defined.add(n.target.id)
        for n in ast.walk(cls):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) \
               and n.value.id == "self" and isinstance(n.ctx, ast.Load):
                if n.attr not in defined:
                    problems.append((cls.name, n.attr, n.lineno))
    return problems

bad = check(sys.argv[1])
if not bad:
    print("  selfcheck: every self.<attr> resolves")
else:
    for cls, attr, line in sorted(set(bad)):
        print(f"  MISSING  {cls}.{attr}  (used at line {line})")
sys.exit(1 if bad else 0)
