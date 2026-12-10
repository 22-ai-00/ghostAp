import ast
from pathlib import Path

targets = {
 "src/feishu/slash_commands.py": ["observe_empty"],
 "src/feishu/ws_card_pipeline.py": ["_get_chat_mode"],
 "src/project/context.py": ["get_acp_config","replace_acp_configuration"],
 "src/project/mapper.py": ["register_trusted_origin_with_tenant"],
 "src/thread/models.py": ["session_key_suffix"],
 "src/workflow_engine/agent_pool.py": ["tool_model_key"],
 "src/engine_base.py": ["satisfied_criteria"],
 "src/card/builders/project.py": ["build_current_project_card"],
 "src/card/builders/core.py": ["_build_footer_note"],
 "src/card/hooks.py": ["has_hooks"],
 "src/card/events/factories.py": ["card_split"],
 "src/card/delivery/types.py": ["is_permanent"],
 "src/card/timers/manager.py": ["retry_timer","cancel_all"],
 "src/card/delivery/lock_pool.py": ["accepting_work","enter_delivery"],
 "src/acp/child_lifecycle.py": ["has_transient","all_terminal"],
 "src/card/render/model_cascade.py": ["validate_model_selection"],
 "src/feishu/ws_lifecycle.py": ["classify_lifecycle_error"],
 "src/workflow_engine/teamwork.py": ["list_teamwork_presets"],
}

for f, names in targets.items():
    p = Path(f)
    src = p.read_text()
    tree = ast.parse(src)
    lines = src.splitlines(keepends=True)
    cuts = []  # (start0, end0exclusive)
    for node in ast.walk(tree):
        if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name in names:
            start = node.lineno
            if node.decorator_list:
                start = min(d.lineno for d in node.decorator_list)
            cuts.append((start-1, node.end_lineno))  # 0-indexed half-open
    if not cuts:
        print("MISSING", f, names); continue
    for s,e in sorted(cuts, reverse=True):
        del lines[s:e]
    p.write_text("".join(lines))
    print(f"removed {len(cuts)} from {f}")
