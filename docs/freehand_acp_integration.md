# Freehand 原生 ACP 接入说明

## 概述

GhostAP 通过 Freehand 原生 ACP v1 stdio 协议（`freehand acp`）将 `freehand` 作为一等可见编程后端接入：

- **进入方式**：飞书直接发送 `/freehand`（及别名 `/enter_freehand`、单句 `/freehand <需求>`、会话详情 `/freehand_info`）
- **传输协议**：ACP v1 over newline-delimited JSON-RPC stdio（支持 `initialize`、`session/new`、`session/load`、`session/prompt`、`session/cancel`、图片输入、思考链 `agent_thought_chunk` 与工具调用流式事件）
- **模型与思考强度**：支持 `/model`、`/effort` 与 `/wf` Workflow 团队配置（支持 `none` / `low` / `medium` / `high` / `xhigh` / `max`）

## CLI 启动与参数契约

Freehand 将 `--model` 与 `--effort` 定义在顶层 CLI parser 上，因此启动参数**必须位于 `acp` 子命令之前**：

```bash
freehand acp
freehand --model gemini-neon acp
freehand --model gemini-neon --effort high acp
freehand --effort xhigh acp
```

`FreehandACPProvider`（`src/acp/providers/__init__.py`）自动拆分 GhostAP 持久化的 `model/effort` 复合值并按上述顺序拼装启动命令：

- `default` → `["acp"]`（继承 `~/.freehand/config.json` 默认配置）
- `default/<effort>` → `["--effort", "<effort>", "acp"]`
- `<model>` → `["--model", "<model>", "acp"]`
- `<model>/<effort>` → `["--model", "<model>", "--effort", "<effort>", "acp"]`

## 模型发现与热切换

- **无副作用发现**：`freehand acp` 的 `session/new` 会在磁盘创建会话目录且不返回模型列表；因此 `src/acp/freehand_selection.py` 优先调用 `freehand models` 查询当前 Provider 可用模型，离线时回退到 `$FREEHAND_HOME/models.json` 与 `$FREEHAND_HOME/config.json`，避免模型探测产生空会话目录。
- **切换模型 / Effort**：Freehand ACP v1 未实现 `session/set_model` / `session/set_config_option`，`SyncACPSession.set_model()` 对 `freehand` 洁净返回 `False`，由 `acp_activation` 自动回收旧会话并在下条消息以新启动参数拉起新会话。
- **配置驾驶舱**：`/settings` 通过 `load_freehand_config_summary()` 仅读取 `provider`、`model`、`reasoning_effort` 三项非敏感字段，不暴露凭据或网关地址。
