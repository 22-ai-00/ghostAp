import ast, sys
from pathlib import Path
for f in sorted(Path("src").rglob("*.py")):
    src = f.read_text(errors="ignore")
    try: tree = ast.parse(src)
    except Exception: continue
    lines = src.splitlines()
    has_func_class = any(isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)) for n in tree.body)
    total=len(lines)
    if total>=30 and not has_func_class:
        imp=sum(1 for l in lines if l.strip().startswith(("import ","from ")))
        print(f"{total:5d}L imports={imp:3d}  {f}")
