import re, subprocess
from pathlib import Path

# parse vulture output lines: file:line: message 'name' (conf%)
lines = Path("/tmp/v2.txt").read_text().splitlines()
cands=[]
for ln in lines:
    m = re.match(r"(.+):(\d+): unused (function|class|method|property|variable|import) '([^']+)' \((\d+)% confidence\)", ln)
    if not m: continue
    f, lno, kind, name, conf = m.groups()
    cands.append((f,int(lno),kind,name,int(conf)))

# gather all searchable text
allfiles = []
for base in ["src","tests","scripts","ux"]:
    allfiles += [p for p in Path(base).rglob("*") if p.is_file() and p.suffix in (".py",".js",".json",".html",".md",".sh")]
texts = {}
for p in allfiles:
    try: texts[str(p)] = p.read_text(errors="ignore")
    except: pass
# config/docs
for p in Path(".").glob("*.md"):
    texts[str(p)] = p.read_text(errors="ignore")
for p in Path(".").glob("*.toml"):
    texts[str(p)] = p.read_text(errors="ignore")

def count_refs(name, deffile, defline):
    # word-boundary occurrences across repo excluding the definition line in deffile
    total=0; files=set(); dyn=0
    pat = re.compile(r"(?<![A-Za-z0-9_])"+re.escape(name)+r"(?![A-Za-z0-9_])")
    for fp, txt in texts.items():
        cnt=0
        for i, line in enumerate(txt.splitlines(),1):
            if fp==deffile and i==defline: continue
            c = len(pat.findall(line))
            if c:
                cnt+=c
                if ("getattr" in line or '"'+name+'"' in line or "'"+name+"'" in line):
                    dyn += c
        if cnt: files.add(fp)
        total+=cnt
    return total, sorted(files), dyn

print(f"{'refs':>4} {'dyn':>3} {'kind':<8} {'conf':>4}  name  @file:line")
dead=[]
for f,lno,kind,name,conf in cands:
    if name.startswith("_") and kind in ("function","class") and ("reset" in name or "testing" in name):
        pass
    n, files, dyn = count_refs(name, f, lno)
    if n==0:
        dead.append((f,lno,kind,name,conf))
        print(f"{n:4d} {dyn:3d} {kind:<8} {conf:4d}  {name}  @{f}:{lno}")
print("\nZERO-REF count:", len(dead))
