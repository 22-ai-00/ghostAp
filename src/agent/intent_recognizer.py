import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Optional

from ..config import get_settings
from ..mode import PROGRAMMING_MODE_VALUES
from ..mode.backends import ALL_BACKEND_METAS, get_backend_meta

logger = logging.getLogger(__name__)


class IntentType(Enum):
    ENTER_COCO = "enter_coco"
    EXIT_COCO = "exit_coco"
    ENTER_CLAUDE = "enter_claude"
    EXIT_CLAUDE = "exit_claude"
    ENTER_CLAUDE_W = "enter_claude_w"
    ENTER_AIDEN = "enter_aiden"
    EXIT_AIDEN = "exit_aiden"
    ENTER_CODEX = "enter_codex"
    EXIT_CODEX = "exit_codex"
    ENTER_CODEX_W = "enter_codex_w"
    ENTER_GEMINI = "enter_gemini"
    EXIT_GEMINI = "exit_gemini"
    ENTER_TRAEX = "enter_traex"
    EXIT_TRAEX = "exit_traex"
    ENTER_GROK = "enter_grok"
    EXIT_GROK = "exit_grok"
    ENTER_DSH = "enter_dsh"
    ENTER_AGY = "enter_agy"
    ENTER_AGY_B = "enter_agy_b"
    ENTER_FREEHAND = "enter_freehand"
    EXIT_MODE = "exit_mode"
    CHANGE_DIR = "change_dir"
    SHELL_COMMAND = "shell"
    COCO_MESSAGE = "coco_message"
    CLAUDE_MESSAGE = "claude_message"
    CLAUDE_W_MESSAGE = "claude_w_message"
    AIDEN_MESSAGE = "aiden_message"
    CODEX_MESSAGE = "codex_message"
    CODEX_W_MESSAGE = "codex_w_message"
    GEMINI_MESSAGE = "gemini_message"
    TRAEX_MESSAGE = "traex_message"
    GROK_MESSAGE = "grok_message"
    DSH_MESSAGE = "dsh_message"
    AGY_MESSAGE = "agy_message"
    AGY_B_MESSAGE = "agy_b_message"
    FREEHAND_MESSAGE = "freehand_message"
    CREATE_PROJECT = "create_project"
    SWITCH_PROJECT = "switch_project"
    LIST_PROJECTS = "list_projects"
    CLOSE_PROJECT = "close_project"
    PROJECT_STATUS = "project_status"
    NEW_CHAT_PROJECT = "new_chat_project"
    ENTER_DEEP = "enter_deep"
    DEEP_STATUS = "deep_status"
    STOP_DEEP = "stop_deep"
    DEEP_UPDATE = "deep_update"
    ENTER_SPEC = "enter_spec"
    SPEC_STATUS = "spec_status"
    STOP_SPEC = "stop_spec"
    SPEC_GUIDE = "spec_guide"
    SHOW_HELP = "show_help"
    SHOW_TOOLS = "show_tools"
    TOOLS_STATUS = "tools_status"
    UNKNOWN = "unknown"


@dataclass
class TaskStep:
    intent: IntentType
    description: str
    data: dict = field(default_factory=dict)


@dataclass
class IntentResult:
    tasks: list[TaskStep] = field(default_factory=list)
    confidence: float = 0.0
    original_text: str = ""
    reasoning: str = ""

    @property
    def is_multi_task(self) -> bool:
        return len(self.tasks) > 1

    @property
    def primary_intent(self) -> IntentType:
        return self.tasks[0].intent if self.tasks else IntentType.UNKNOWN

    @property
    def primary_data(self) -> dict:
        return self.tasks[0].data if self.tasks else {}

    @classmethod
    def single(
        cls,
        intent: IntentType,
        confidence: float = 0.0,
        data: dict = None,
        original_text: str = "",
        reasoning: str = "",
        description: str = "",
    ) -> "IntentResult":
        return cls(
            tasks=[TaskStep(intent=intent, description=description, data=data or {})],
            confidence=confidence,
            original_text=original_text,
            reasoning=reasoning,
        )


QuickMatchRule = Callable[["IntentRecognizer", str, str], Optional[IntentResult]]


class IntentMatcher:
    """Ordered registry for quick intent match rules."""

    def __init__(self) -> None:
        self._rules: list[tuple[str, QuickMatchRule]] = []

    def register(self, name: str, rule: QuickMatchRule) -> "IntentMatcher":
        self._rules.append((name, rule))
        return self

    @property
    def rule_names(self) -> tuple[str, ...]:
        return tuple(name for name, _rule in self._rules)

    def match(self, recognizer: "IntentRecognizer", text: str, current_mode: str = "smart") -> Optional[IntentResult]:
        for _name, rule in self._rules:
            result = rule(recognizer, text, current_mode)
            if result is not None:
                return result
        return None


def _build_backend_intent_map() -> dict[str, IntentType]:
    mapping: dict[str, IntentType] = {}
    for spec in ALL_BACKEND_METAS:
        mapping[f"enter_{spec.mode_key}"] = IntentType(f"enter_{spec.mode_key}")
        if spec.legacy_exit_mode == "dedicated_intent":
            mapping[f"exit_{spec.mode_key}"] = IntentType(f"exit_{spec.mode_key}")
        mapping[f"{spec.mode_key}_message"] = IntentType(f"{spec.mode_key}_message")
    return mapping


def _build_backend_exact_commands() -> dict[str, tuple[IntentType, str]]:
    commands: dict[str, tuple[IntentType, str]] = {}
    for spec in ALL_BACKEND_METAS:
        enter_intent = IntentType(f"enter_{spec.mode_key}")
        enter_desc = (
            f"进入 {spec.display_name} 编程模式"
            if spec.visible_in_tools_list
            else f"进入 {spec.display_name} 桥接模式"
        )
        commands[spec.slash_command] = (enter_intent, enter_desc)
        commands[spec.enter_alias_command] = (enter_intent, enter_desc)
        if spec.legacy_exit_mode == "dedicated_intent":
            exit_intent = IntentType(f"exit_{spec.mode_key}")
            exit_desc = f"退出 {spec.display_name} 编程模式"
            commands[f"/end_{spec.mode_key}"] = (exit_intent, exit_desc)
            commands[f"/exit_{spec.mode_key}"] = (exit_intent, exit_desc)
        elif spec.legacy_exit_mode == "shared_exit_alias":
            exit_desc = f"退出 {spec.display_name} 桥接模式"
            commands[f"/end_{spec.mode_key}"] = (IntentType.EXIT_MODE, exit_desc)
            commands[f"/exit_{spec.mode_key}"] = (IntentType.EXIT_MODE, exit_desc)
    return commands


class IntentRecognizer:
    INTENT_MAP = {
        **_build_backend_intent_map(),
        "exit_mode": IntentType.EXIT_MODE,
        "change_dir": IntentType.CHANGE_DIR,
        "shell": IntentType.SHELL_COMMAND,
        "create_project": IntentType.CREATE_PROJECT,
        "switch_project": IntentType.SWITCH_PROJECT,
        "list_projects": IntentType.LIST_PROJECTS,
        "close_project": IntentType.CLOSE_PROJECT,
        "project_status": IntentType.PROJECT_STATUS,
        "new_chat_project": IntentType.NEW_CHAT_PROJECT,
        "enter_deep": IntentType.ENTER_DEEP,
        "deep_status": IntentType.DEEP_STATUS,
        "stop_deep": IntentType.STOP_DEEP,
        "deep_update": IntentType.DEEP_UPDATE,
        "enter_spec": IntentType.ENTER_SPEC,
        "spec_status": IntentType.SPEC_STATUS,
        "stop_spec": IntentType.STOP_SPEC,
        "spec_guide": IntentType.SPEC_GUIDE,
        "show_help": IntentType.SHOW_HELP,
        "show_tools": IntentType.SHOW_TOOLS,
        "tools_status": IntentType.TOOLS_STATUS,
        "unknown": IntentType.UNKNOWN,
    }

    EXACT_COMMANDS = {
        **_build_backend_exact_commands(),
        "/exit": (IntentType.EXIT_MODE, "退出当前模式"),
        "/quit": (IntentType.EXIT_MODE, "退出当前模式"),
        "/projects": (IntentType.LIST_PROJECTS, "查看项目列表"),
        "/switch": (IntentType.SWITCH_PROJECT, "切换项目（打开项目看板）"),
        "/project": (IntentType.PROJECT_STATUS, "查看当前项目"),
        "/status": (IntentType.PROJECT_STATUS, "查看项目状态"),
        "/deep": (IntentType.ENTER_DEEP, "进入 Deep 模式"),
        "/deep_status": (IntentType.DEEP_STATUS, "查看 Deep 任务状态"),
        "/deep_update": (IntentType.DEEP_UPDATE, "更新 Deep 任务上下文"),
        "/stop_deep": (IntentType.STOP_DEEP, "停止 Deep 任务"),
        "/spec": (IntentType.ENTER_SPEC, "进入 Spec 模式"),
        "/spec_status": (IntentType.SPEC_STATUS, "查看 Spec 任务状态"),
        "/stop_spec": (IntentType.STOP_SPEC, "停止 Spec 任务"),
        "/help": (IntentType.SHOW_HELP, "显示帮助信息"),
        "/帮助": (IntentType.SHOW_HELP, "显示帮助信息"),
        "/tools": (IntentType.SHOW_TOOLS, "查看所有可用工具"),
        "/tools_status": (IntentType.TOOLS_STATUS, "查看工具状态"),
    }

    SHELL_COMMANDS = {
        "ls",
        "pwd",
        "cd",
        "cat",
        "head",
        "tail",
        "grep",
        "find",
        "echo",
        "mkdir",
        "touch",
        "rm",
        "cp",
        "mv",
        "chmod",
        "chown",
        "ln",
        "git",
        "npm",
        "yarn",
        "pnpm",
        "python",
        "pip",
        "uv",
        "node",
        "docker",
        "kubectl",
        "curl",
        "wget",
        "ssh",
        "scp",
        "rsync",
        "ps",
        "top",
        "kill",
        "df",
        "du",
        "free",
        "whoami",
        "date",
        "uname",
        "tar",
        "zip",
        "unzip",
        "gzip",
        "gunzip",
        "xz",
        "vim",
        "nano",
        "less",
        "more",
        "wc",
        "sort",
        "uniq",
        "awk",
        "sed",
        "brew",
        "apt",
        "yum",
        "pacman",
        "make",
        "cmake",
        "cargo",
        "go",
        "which",
        "whereis",
        "man",
        "env",
        "export",
        "source",
        "sh",
        "bash",
        "zsh",
        "alias",
        "ping",
        "netstat",
        "ifconfig",
        "ip",
        "nc",
        "telnet",
        "nslookup",
    }

    COMMON_WORDS = {
        "ok",
        "yes",
        "no",
        "hi",
        "hello",
        "hey",
        "thanks",
        "thank",
        "good",
        "nice",
        "great",
        "cool",
        "fine",
        "sure",
        "please",
        "sorry",
        "wow",
        "test",
        "testing",
        "done",
        "ready",
        "start",
        "stop",
        "wait",
        "check",
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "could",
        "should",
        "may",
        "might",
        "must",
        "can",
        "need",
        "want",
        "like",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "my",
        "your",
        "our",
        "what",
        "how",
        "why",
        "when",
        "where",
        "who",
        "which",
    }

    def __init__(self):
        self.settings = get_settings()
        self.intent_matcher = self._build_intent_matcher()

    EXIT_KEYWORDS = {"退出", "结束", "exit", "quit", "不用了", "算了"}
    PROJECT_SWITCH_KEYWORDS = {"切换项目", "换项目", "换到项目", "去项目", "打开项目"}
    PROJECT_LIST_KEYWORDS = {"项目列表", "所有项目", "有哪些项目", "看看项目"}
    DIR_KEYWORDS = {"切换目录", "去目录", "进入目录", "当前目录", "上级目录", "cd "}

    EXIT_MODE_KEYWORDS = {"退出模式", "退出编程模式"}

    _ENTER_TOOL_RULES: tuple[tuple[str, IntentType, str, tuple[str, ...]], ...] = tuple(
        (
            spec.mode_key,
            IntentType(f"enter_{spec.mode_key}"),
            spec.display_name,
            spec.nl_enter_keywords,
        )
        for spec in ALL_BACKEND_METAS
        if spec.nl_enter_keywords
    )
    _INFO_COMMANDS: dict[str, tuple[IntentType, str]] = {
        spec.info_command: (IntentType(f"{spec.mode_key}_message"), spec.display_name)
        for spec in ALL_BACKEND_METAS
        if spec.supports_info_command
    }
    _FALLBACK_INTENT_MAP: dict[str, IntentType] = {
        spec.mode_key: IntentType(f"{spec.mode_key}_message")
        for spec in ALL_BACKEND_METAS
    }
    _TOOL_INTENT_MAP: dict[str, IntentType] = {
        spec.mode_key: IntentType(f"enter_{spec.mode_key}")
        for spec in ALL_BACKEND_METAS
    }

    DEEP_MODE_KEYWORDS = {"deep模式", "深度模式", "deep agent", "复杂任务", "大任务"}

    HELP_KEYWORDS = {"帮助", "help", "使用说明", "怎么用", "如何使用"}

    COMMAND_TYPO_MAP = {
        "/calude": "/claude",
        "/cluade": "/claude",
        "/cluad": "/claude",
        "/calud": "/claude",
        "/claud": "/claude",
        "/cooc": "/coco",
        "/coc": "/coco",
        "/cocoo": "/coco",
        "/exti": "/exit",
        "/eixt": "/exit",
        "/exut": "/exit",
        "/hlep": "/help",
        "/hepl": "/help",
        "/helo": "/help",
    }

    def _build_intent_matcher(self) -> IntentMatcher:
        matcher = IntentMatcher()
        for name, rule in (
            ("command_typo", IntentRecognizer._match_command_typo),
            ("exact_command", IntentRecognizer._match_exact_command),
            ("coco_info", IntentRecognizer._match_coco_info),
            ("new_chat", IntentRecognizer._match_new_chat_command),
            ("new_project", IntentRecognizer._match_new_project_command),
            ("switch_project", IntentRecognizer._match_switch_project_command),
            ("close_project", IntentRecognizer._match_close_project_command),
            ("deep_update", IntentRecognizer._match_deep_update_command),
            ("deep_status", IntentRecognizer._match_deep_status_command),
            ("stop_deep", IntentRecognizer._match_stop_deep_command),
            ("deep", IntentRecognizer._match_deep_command),
            ("spec_guide", IntentRecognizer._match_spec_guide_command),
            ("spec", IntentRecognizer._match_spec_command),
            ("exit_mode_keyword", IntentRecognizer._match_exit_mode_keyword),
            ("info_commands", IntentRecognizer._match_info_commands),
        ):
            matcher.register(name, rule)
        for mode_name, intent, display, keywords in self._ENTER_TOOL_RULES:
            matcher.register(
                f"enter_{mode_name}_keyword",
                lambda _rec, text, _mode, _i=intent, _d=display, _k=keywords: (
                    _rec._match_enter_tool_keyword(text, _i, _d, _k)
                ),
            )
        for name, rule in (
            ("programming_exit_keyword", IntentRecognizer._match_programming_exit_keyword),
            ("project_list_keyword", IntentRecognizer._match_project_list_keyword),
            ("cd_command", IntentRecognizer._match_cd_command),
            ("shell_command", IntentRecognizer._match_shell_command),
            ("shell_heuristic", IntentRecognizer._match_shell_heuristic),
        ):
            matcher.register(name, rule)
        return matcher

    @staticmethod
    def _lower(text: str) -> str:
        return text.lower().strip()

    def _match_command_typo(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = text.lower().strip()
        if text_lower in self.COMMAND_TYPO_MAP:
            corrected = self.COMMAND_TYPO_MAP[text_lower]
            if corrected in self.EXACT_COMMANDS:
                intent, desc = self.EXACT_COMMANDS[corrected]
                return IntentResult.single(
                    intent=intent,
                    confidence=0.95,
                    original_text=text,
                    reasoning=f"纠正拼写错误: {text_lower} -> {corrected}",
                    description=f"{desc}（已纠正拼写）",
                )
        return None

    def _match_exact_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        matched_cmd = text_lower
        if (
            matched_cmd not in self.EXACT_COMMANDS
            and "@" in matched_cmd
            and not any(ch.isspace() for ch in matched_cmd)
        ):
            base_cmd, _, mention_target = matched_cmd.partition("@")
            if (
                base_cmd.startswith("/")
                and mention_target
                and "/" not in mention_target
                and base_cmd in self.EXACT_COMMANDS
            ):
                matched_cmd = base_cmd
        if matched_cmd in self.EXACT_COMMANDS:
            intent, desc = self.EXACT_COMMANDS[matched_cmd]
            return IntentResult.single(
                intent=intent,
                confidence=1.0,
                original_text=text,
                reasoning=f"精确匹配命令: {matched_cmd}",
                description=desc,
            )
        return None

    def _match_coco_info(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower == "/coco_info":
            return IntentResult.single(
                intent=IntentType.COCO_MESSAGE,
                confidence=1.0,
                data={"command": "info"},
                original_text=text,
                reasoning="精确匹配: /coco_info",
                description="查看 Coco 会话信息",
            )
        return None

    def _match_new_chat_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower == "/new-chat" or text_lower.startswith("/new-chat "):
            parts = text.split()
            data = {}
            if len(parts) >= 2:
                data["name"] = parts[1]
            if len(parts) >= 3:
                data["suffix"] = parts[2]
            if len(parts) >= 4:
                data["path"] = parts[3]
            return IntentResult.single(
                intent=IntentType.NEW_CHAT_PROJECT,
                confidence=1.0,
                data=data,
                original_text=text,
                reasoning="精确匹配: /new-chat 命令",
                description="创建项目专属群",
            )
        return None

    def _match_new_project_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower.startswith("/new "):
            parts = text.split(None, 2)
            name = parts[1] if len(parts) >= 2 else "project"
            path = parts[2] if len(parts) >= 3 else ""
            return IntentResult.single(
                intent=IntentType.CREATE_PROJECT,
                confidence=1.0,
                data={"name": name, "path": path},
                original_text=text,
                reasoning="精确匹配: /new 命令",
                description=f"创建项目: {name}",
            )
        return None

    def _match_switch_project_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower.startswith("/switch "):
            name = text[8:].strip()
            return IntentResult.single(
                intent=IntentType.SWITCH_PROJECT,
                confidence=1.0,
                data={"name": name},
                original_text=text,
                reasoning="精确匹配: /switch 命令",
                description=f"切换到项目: {name}",
            )
        return None

    def _match_close_project_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower.startswith("/close "):
            name = text[7:].strip()
            return IntentResult.single(
                intent=IntentType.CLOSE_PROJECT,
                confidence=1.0,
                data={"name": name},
                original_text=text,
                reasoning="精确匹配: /close 命令",
                description=f"关闭项目: {name}",
            )
        return None

    def _match_deep_update_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower.startswith("/deep_update "):
            update_message = text[len("/deep_update ") :].strip()
            return IntentResult.single(
                intent=IntentType.DEEP_UPDATE,
                confidence=1.0,
                data={"message": update_message},
                original_text=text,
                reasoning="精确匹配: /deep_update 命令",
                description="更新 Deep Engine 上下文",
            )
        return None

    def _match_deep_status_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower.startswith("/deep_status "):
            # e.g. /deep_status all
            return IntentResult.single(
                intent=IntentType.DEEP_STATUS,
                confidence=1.0,
                data={"arg": text[len("/deep_status ") :].strip()},
                original_text=text,
                reasoning="前缀匹配: /deep_status 命令",
                description="查看 Deep Agent 任务状态",
            )
        return None

    def _match_stop_deep_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower.startswith("/stop_deep "):
            # e.g. /stop_deep all
            return IntentResult.single(
                intent=IntentType.STOP_DEEP,
                confidence=1.0,
                data={"arg": text[len("/stop_deep ") :].strip()},
                original_text=text,
                reasoning="前缀匹配: /stop_deep 命令",
                description="停止 Deep Agent 任务",
            )
        return None

    def _match_deep_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower.startswith("/deep "):
            requirement = text[6:].strip()
            return IntentResult.single(
                intent=IntentType.ENTER_DEEP,
                confidence=1.0,
                data={"requirement": requirement},
                original_text=text,
                reasoning="精确匹配: /deep 命令",
                description="启动 Deep Engine",
            )
        return None

    def _match_spec_guide_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower.startswith("/spec_guide "):
            guide_message = text[len("/spec_guide ") :].strip()
            return IntentResult.single(
                intent=IntentType.SPEC_GUIDE,
                confidence=1.0,
                data={"message": guide_message},
                original_text=text,
                reasoning="精确匹配: /spec_guide 命令",
                description="注入 Spec 引导信息",
            )
        return None

    def _match_spec_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower.startswith("/spec "):
            requirement = text[6:].strip()
            return IntentResult.single(
                intent=IntentType.ENTER_SPEC,
                confidence=1.0,
                data={"requirement": requirement},
                original_text=text,
                reasoning="精确匹配: /spec 命令",
                description="启动 Spec Engine",
            )
        return None

    def _match_exit_mode_keyword(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if any(kw in text_lower for kw in self.EXIT_MODE_KEYWORDS):
            return IntentResult.single(
                intent=IntentType.EXIT_MODE,
                confidence=0.95,
                original_text=text,
                reasoning="检测到退出模式关键词",
                description="退出当前模式",
            )
        return None

    def _match_enter_tool_keyword(
        self,
        text: str,
        intent: IntentType,
        display_name: str,
        keywords: tuple[str, ...],
    ) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if any(kw in text_lower for kw in keywords):
            return IntentResult.single(
                intent=intent,
                confidence=0.95,
                original_text=text,
                reasoning=f"检测到进入 {display_name} 编程模式关键词",
                description=f"进入 {display_name} 编程模式",
            )
        return None

    def _match_info_commands(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if text_lower in self._INFO_COMMANDS:
            intent, name = self._INFO_COMMANDS[text_lower]
            return IntentResult.single(
                intent=intent,
                confidence=1.0,
                data={"command": "info"},
                original_text=text,
                reasoning=f"精确匹配: {text_lower}",
                description=f"查看 {name} 会话信息",
            )
        return None

    def _match_programming_exit_keyword(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        is_programming = current_mode in PROGRAMMING_MODE_VALUES
        if is_programming and len(text) < 20:
            if any(kw in text_lower for kw in self.EXIT_KEYWORDS):
                return IntentResult.single(
                    intent=IntentType.EXIT_MODE,
                    confidence=0.95,
                    original_text=text,
                    reasoning=f"{current_mode}模式下检测到退出关键词",
                    description="退出当前编程模式",
                )
        return None

    def _match_project_list_keyword(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        if any(kw in text_lower for kw in self.PROJECT_LIST_KEYWORDS):
            return IntentResult.single(
                intent=IntentType.LIST_PROJECTS,
                confidence=0.9,
                original_text=text,
                reasoning="检测到项目列表关键词",
                description="查看项目列表",
            )
        return None

    def _match_cd_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        first_word = text_lower.split()[0] if text_lower else ""
        if first_word == "cd":
            parts = text.strip().split(maxsplit=1)
            path = parts[1] if len(parts) > 1 else ""
            return IntentResult.single(
                intent=IntentType.CHANGE_DIR,
                confidence=1.0,
                data={"path": path},
                original_text=text,
                reasoning="cd 命令匹配为目录切换",
                description=f"切换目录: {path}" if path else "查看当前目录",
            )
        return None

    def _match_shell_command(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        first_word = text_lower.split()[0] if text_lower else ""
        if first_word in self.SHELL_COMMANDS:
            return IntentResult.single(
                intent=IntentType.SHELL_COMMAND,
                confidence=0.95,
                original_text=text,
                reasoning=f"Shell命令白名单匹配: {first_word}",
                description=f"执行命令: {text}",
            )
        return None

    def _match_shell_heuristic(self, text: str, current_mode: str) -> Optional[IntentResult]:
        text_lower = self._lower(text)
        first_word = text_lower.split()[0] if text_lower else ""
        if first_word in self.COMMON_WORDS:
            return None
        if self._looks_like_shell_token(first_word, text_lower):
            return IntentResult.single(
                intent=IntentType.SHELL_COMMAND,
                confidence=0.7,
                original_text=text,
                reasoning=f"可能是命令: {first_word}",
                description=f"执行命令: {text}",
            )

        return None

    def _quick_match(self, text: str, current_mode: str = "smart") -> Optional[IntentResult]:
        return self.intent_matcher.match(self, text, current_mode)

    @staticmethod
    def _looks_like_shell_token(first_word: str, text_lower: str) -> bool:
        """Shared heuristic for command-like tokens.

        Returns True when the first whitespace-delimited token resembles a
        shell command name (lowercase identifier 2-15 chars) AND the text
        does not contain natural-language Chinese hint words that usually
        signal a programming request rather than a shell command.
        """
        if not first_word:
            return False
        if IntentRecognizer._looks_like_local_executable_path(first_word):
            return True
        if not re.match(r"^[a-z][a-z0-9_.-]*$", first_word):
            return False
        if not (2 <= len(first_word) <= 15):
            return False
        if any(kw in text_lower for kw in ("帮", "请", "能", "可以", "想", "吗", "呢")):
            return False
        return True

    @staticmethod
    def _looks_like_local_executable_path(first_word: str) -> bool:
        """Return True for direct local executable invocations like ./restart.sh."""
        token = (first_word or "").strip()
        if not token:
            return False
        if token.startswith(("./", "../", "~/")):
            tail = token.rsplit("/", 1)[-1]
            return bool(tail and tail not in {".", ".."})
        return False

    @classmethod
    def looks_like_shell(cls, text: str) -> bool:
        """Public: does *text* look like a shell command invocation?

        True when the first token is in the SHELL_COMMANDS whitelist, is
        literally ``cd``, or matches the command-token heuristic used by
        ``_quick_match`` (but not when it looks like a natural-language
        programming request). Empty text returns False.

        Callers (e.g. project-chat auto-Coco routing) use this to decide
        whether to fall through to shell execution instead of forwarding
        the text to a programming agent as a new requirement.
        """
        if not text:
            return False
        text_lower = text.lower().strip()
        if not text_lower:
            return False
        first_word = text_lower.split()[0]
        if first_word == "cd":
            return True
        if first_word in cls.SHELL_COMMANDS:
            return True
        if first_word in cls.COMMON_WORDS:
            return False
        return cls._looks_like_shell_token(first_word, text_lower)

    def _get_fallback_intent(self, current_mode: str) -> IntentType:
        return self._FALLBACK_INTENT_MAP.get(current_mode, IntentType.SHELL_COMMAND)

    def recognize(self, text: str, current_mode: str = "smart") -> IntentResult:
        quick_result = self._quick_match(text, current_mode)
        if quick_result:
            return quick_result

        # Default ACP tool: forward unmatched SMART mode messages to configured tool
        default_tool = self.settings.default_acp_tool
        if default_tool and current_mode == "smart":
            spec = get_backend_meta(default_tool)
            intent = self._TOOL_INTENT_MAP.get(
                spec.mode_key if spec is not None else default_tool.lower()
            )
            if intent:
                return IntentResult.single(
                    intent=intent,
                    confidence=0.6,
                    data={"auto_forward": True},
                    original_text=text,
                    reasoning=f"默认工具转发: {default_tool}",
                    description=f"转发到 {default_tool}",
                )
            else:
                logger.warning("无效的 DEFAULT_ACP_TOOL: %s，回退 shell", default_tool)

        # Fallback: in programming mode → forward to current mode; otherwise → shell
        fallback = self._get_fallback_intent(current_mode)
        return IntentResult.single(
            intent=fallback,
            confidence=0.5,
            original_text=text,
            reasoning="规则未匹配，使用默认意图",
            description=f"执行: {text}",
        )
