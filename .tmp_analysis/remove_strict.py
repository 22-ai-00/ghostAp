import ast
from pathlib import Path
targets = {
 "src/feishu/slash_commands.py": ["observe_empty"],
 "src/feishu/ws_card_pipeline.py": ["_get_chat_mode"],
 "src/project/context.py": ["get_acp_config","replace_acp_configuration"],
 "src/project/mapper.py": ["register_trusted_origin_with_tenant"],
 "src/feishu/product_catalog.py": ["get_owner_actions"],
 "src/spec_engine/storage.py": ["legacy_artifact_base_dir"],
}
for f, names in targets.items():
    p=Path(f); src=p.read_text(); tree=ast.parse(src); lines=src.splitlines(keepends=True)
    cuts=[]
    for node in ast.walk(tree):
        if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name in names:
            start=node.lineno
            if node.decorator_list: start=min(d.lineno for d in node.decorator_list)
            cuts.append((start-1,node.end_lineno))
    for s,e in sorted(cuts,reverse=True): del lines[s:e]
    p.write_text("".join(lines)); print("removed",len(cuts),f)
