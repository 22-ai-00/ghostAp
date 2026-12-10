import ast, re
from pathlib import Path

# collect all settings field names from settings classes
settings_src = Path("src/config/settings.py").read_text()
tree = ast.parse(settings_src)
fields=[]
for node in ast.walk(tree):
    if isinstance(node, ast.ClassDef):
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                fields.append(stmt.target.id)
            elif isinstance(stmt, ast.Assign):
                for t in stmt.targets:
                    if isinstance(t, ast.Name):
                        fields.append(t.id)
fields = sorted(set(f for f in fields if not f.startswith("_")))

# all repo text
texts={}
for base in ["src","tests","scripts"]:
    for p in Path(base).rglob("*.py"):
        texts[str(p)]=p.read_text(errors="ignore")
alltext="\n".join(texts.values())

dead=[]
for f in fields:
    # count attribute access .f and bare f / env F
    pat=re.compile(r"(?<![A-Za-z0-9_])"+re.escape(f)+r"(?![A-Za-z0-9_])")
    cnt=len(pat.findall(alltext))
    # definition itself counts 1; also alias env names
    if cnt<=1:
        dead.append((f,cnt))
print(f"total settings-ish fields: {len(fields)}; zero/self-only refs: {len(dead)}")
for f,c in dead: print(f"  {c}  {f}")
