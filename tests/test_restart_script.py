from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
RESTART_SCRIPT = ROOT / "restart.sh"


def test_restart_script_defers_codex_acp_fallback_dependency_by_default():
    text = RESTART_SCRIPT.read_text(encoding="utf-8")

    assert "CODEX_ACP_NPM_PACKAGE=" in text
    assert "@agentclientprotocol/codex-acp@1.2.0" in text
    assert 'PREPARE_CODEX_ACP="${GHOSTAP_PREPARE_CODEX_ACP:-0}"' in text
    assert "prepare_codex_acp_dependency()" in text
    assert 'npx --yes "$CODEX_ACP_NPM_PACKAGE" --version' in text
    assert 'npx --yes "$CODEX_ACP_NPM_PACKAGE" --help' not in text
    assert "prepare_codex_acp_dependency" in text.split("start_service() {", 1)[1]


def test_restart_default_codex_preparation_performs_no_external_probe(tmp_path):
    capture = tmp_path / "events"
    shell = r'''
unset GHOSTAP_PREPARE_CODEX_ACP
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
log_restart() { printf '%s\n' "$*" >> "$CAPTURE"; }
codex_native_acp_available() { exit 9; }
npx() { exit 9; }
prepare_codex_acp_dependency
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "codex acp fallback preheat skipped"
    ]


def test_application_startup_defers_acp_connections_by_default(monkeypatch):
    import src.acp.helper as acp_helper
    import src.main as main_module
    from src.config.settings import Settings

    events = []
    preheat_calls = []

    class FakeFeishuClient:
        def __init__(self, *, message_callback):
            self.message_callback = message_callback

        def start(self):
            events.append("feishu-start")

        def close(self):
            events.append("feishu-close")
            return True

    def fake_acp_preheat(*_args, **_kwargs):
        preheat_calls.append("acp")

    monkeypatch.setattr(acp_helper, "kickoff_acp_model_preheat", fake_acp_preheat)
    monkeypatch.setattr(main_module, "_load_feishu_runtime", lambda: (None, None, FakeFeishuClient))
    monkeypatch.setattr(main_module.Application, "_install_signal_handlers", lambda _self: None)
    monkeypatch.setattr(
        main_module.Application,
        "_shutdown_lock_managers",
        staticmethod(lambda: events.append("locks-close")),
    )

    app = object.__new__(main_module.Application)
    app.settings = SimpleNamespace(
        validate_feishu_config=lambda: True,
        app_id="test-app-id",
        command_timeout=30,
        default_acp_tool=None,
    )
    app.feishu_client = None

    app.run()

    assert Settings.model_fields["acp_model_preheat_on_startup"].default is False
    assert preheat_calls == []
    assert events == ["feishu-start", "feishu-close", "locks-close"]


def test_application_installs_sigterm_handler_after_runtime_import(monkeypatch):
    import src.main as main_module

    events = []

    class FakeFeishuClient:
        def __init__(self, *, message_callback):
            del message_callback
            events.append("client-created")

        def start(self):
            events.append("feishu-start")

        def close(self):
            events.append("feishu-close")
            return True

    def load_runtime():
        events.append("runtime-loaded")
        return None, None, FakeFeishuClient

    monkeypatch.setattr(main_module, "_load_feishu_runtime", load_runtime)
    monkeypatch.setattr(
        main_module.Application,
        "_install_signal_handlers",
        lambda _self: events.append("signals-installed"),
    )
    monkeypatch.setattr(
        main_module.Application,
        "_shutdown_lock_managers",
        staticmethod(lambda: events.append("locks-close")),
    )

    app = object.__new__(main_module.Application)
    app.settings = SimpleNamespace(
        validate_feishu_config=lambda: True,
        app_id="test-app-id",
        command_timeout=30,
        default_acp_tool=None,
    )
    app.feishu_client = None

    app.run()

    assert events == [
        "runtime-loaded",
        "client-created",
        "signals-installed",
        "feishu-start",
        "feishu-close",
        "locks-close",
    ]


@pytest.mark.parametrize(
    ("close_result", "expected_shutdown_events"),
    [
        (True, ["feishu-close", "locks-close"]),
        (False, ["feishu-close"]),
    ],
)
def test_application_startup_can_preheat_model_capabilities_when_explicitly_enabled(
    monkeypatch,
    close_result,
    expected_shutdown_events,
):
    import src.acp.helper as acp_helper
    import src.main as main_module

    events = []
    preheat_calls = []

    class ThreadMustNotBeJoined:
        def join(self, *_args, **_kwargs):
            raise AssertionError("application startup must not join ACP preheat")

    class FakeFeishuClient:
        def __init__(self, *, message_callback):
            self.message_callback = message_callback

        def start(self):
            events.append("feishu-start")

        def close(self):
            events.append("feishu-close")
            return close_result

    def fake_codex_preheat(tool_names, cwd):
        preheat_calls.append((tool_names, cwd))
        events.append("codex-preheat")
        return ThreadMustNotBeJoined()

    monkeypatch.setattr(acp_helper, "kickoff_acp_model_preheat", fake_codex_preheat)
    monkeypatch.setattr(main_module.os, "getcwd", lambda: "/repo")
    monkeypatch.setattr(
        main_module,
        "_load_feishu_runtime",
        lambda: (None, None, FakeFeishuClient),
    )
    monkeypatch.setattr(
        main_module.Application,
        "_install_signal_handlers",
        lambda _self: None,
    )
    monkeypatch.setattr(
        main_module.Application,
        "_shutdown_lock_managers",
        staticmethod(lambda: events.append("locks-close")),
    )

    app = object.__new__(main_module.Application)
    app.settings = SimpleNamespace(
        validate_feishu_config=lambda: True,
        app_id="test-app-id",
        command_timeout=30,
        default_acp_tool=None,
        acp_model_preheat_on_startup=True,
    )
    app.feishu_client = None

    app.run()

    assert preheat_calls == [
        (["coco", "claude", "aiden", "codex", "gemini", "traex", "grok", "dsh", "agy", "freehand"], "/repo")
    ]
    assert events == [
        "codex-preheat",
        "feishu-start",
        *expected_shutdown_events,
    ]


def test_restart_script_syncs_python_without_installing_execution_sandbox():
    text = RESTART_SCRIPT.read_text(encoding="utf-8")
    start_body = text.split("start_service() {", 1)[1]

    assert "GHOSTAP_SYNC_PYTHON_DEPENDENCIES" in text
    assert "uv sync --check --group dev" in text
    assert "uv sync --group dev" in text
    assert "uv sync --group dev --compile-bytecode" in text
    assert "venv_has_stale_entrypoint_shebang" in text
    assert "uv sync --group dev --reinstall --compile-bytecode" in text
    assert "正在初始化 GhostAP Python 服务并等待 readiness" in start_body
    assert "dependency_seconds=" in start_body
    assert "readiness_seconds=" in start_body
    assert "prepare_python_dependencies || return 1" in start_body
    assert "GHOSTAP_PREPARE_EMPLOYEE_SANDBOX" not in text
    assert "bubblewrap" not in text
    assert "sandbox-exec" not in text


def test_python_dependency_check_does_not_reinstall_up_to_date_environment(
    tmp_path: Path,
) -> None:
    capture = tmp_path / "uv-calls"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
log_restart() { :; }
venv_has_stale_entrypoint_shebang() { return 1; }
uv() {
    printf '%s\n' "$*" >> "$CAPTURE"
    return 0
}
prepare_python_dependencies
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "sync --check --group dev"
    ]
    assert "正在检查 GhostAP Python 依赖" in result.stdout
    assert "Python 依赖已是最新" in result.stdout
    assert "依赖变更" not in result.stdout


def test_python_dependency_change_syncs_and_precompiles_bytecode(
    tmp_path: Path,
) -> None:
    capture = tmp_path / "uv-calls"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
log_restart() { :; }
venv_has_stale_entrypoint_shebang() { return 1; }
uv() {
    printf '%s\n' "$*" >> "$CAPTURE"
    if [ "$*" = "sync --check --group dev" ]; then
        return 1
    fi
    return 0
}
prepare_python_dependencies
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "sync --check --group dev",
        "sync --group dev --compile-bytecode",
    ]
    assert "正在解析、安装并预编译 Python 字节码" in result.stdout
    assert "Python 依赖同步完成" in result.stdout


def test_restart_script_syntax_is_valid():
    result = subprocess.run(
        ["bash", "-n", str(RESTART_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_restart_process_discovery_is_scoped_to_project_cwd():
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
source "$1"
uname() { echo Linux; }
ps() {
    if [ "$1" = "-axo" ]; then
        printf '%s\n' \
            '4242 uv run python -m src.main' \
            '4343 /tmp/other/.venv/bin/python -m src.main' \
            '4545 harmless uv run python -m src.main marker' \
            "4444 $PROJECT_DIR/.venv/bin/python -m src.main"
        return
    fi
    command ps "$@"
}
readlink() {
    case "$2" in
        */4444/cwd|*/4545/cwd) printf '%s\n' "$PROJECT_DIR" ;;
        */4444/exe|*/4545/exe|"$PYTHON_BIN") printf '%s\n' "$PYTHON_BIN" ;;
        *) printf '%s\n' '/tmp/other-checkout' ;;
    esac
}
get_running_pids
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["4444"]


def test_restart_pid_file_is_validated_before_signalling():
    text = RESTART_SCRIPT.read_text(encoding="utf-8")

    assert 'kill -0 "$target_pid" 2>/dev/null' in text
    assert 'pid_is_ghostap_service "$target_pid"' in text
    assert "stale pid file ignored" in text
    assert "ps -axo pid=,command=" in text


def test_stale_pid_in_project_cwd_must_match_service_command():
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
source "$1"
uname() { echo Linux; }
readlink() { printf '%s\n' "$PROJECT_DIR"; }
ps() {
    if [ "$1" = "-p" ]; then
        printf '%s\n' "$FAKE_PROCESS_COMMAND"
        return
    fi
    command ps "$@"
}
FAKE_PROCESS_COMMAND='uv run pytest tests/'
if pid_is_ghostap_service 4242; then
    exit 9
fi
FAKE_PROCESS_COMMAND="$PROJECT_DIR/.venv/bin/python -m src.main"
pid_is_ghostap_service 4343
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_non_service_command_is_rejected_before_project_cwd_lookup(tmp_path):
    capture = tmp_path / "cwd-lookups"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
pid_belongs_to_project() {
    printf '%s\n' "$1" >> "$CAPTURE"
    return 0
}
if pid_is_ghostap_service 4242 '/usr/bin/python unrelated.py'; then
    exit 9
fi
[ ! -e "$CAPTURE" ]
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_default_launchctl_labels_are_isolated_per_checkout(tmp_path):
    labels: list[str] = []
    for name in ("checkout-a", "checkout-b"):
        checkout = tmp_path / name
        checkout.mkdir()
        script = checkout / "restart.sh"
        shutil.copy2(RESTART_SCRIPT, script)
        result = subprocess.run(
            [
                "bash",
                "-c",
                'unset GHOSTAP_LAUNCHCTL_LABEL; '
                'export GHOSTAP_RESTART_LIBRARY_ONLY=1; '
                'source "$1"; printf "%s\n" "$LAUNCHCTL_LABEL"',
                "bash",
                str(script),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        labels.append(result.stdout.strip())

    assert labels[0] != labels[1]
    for label in labels:
        assert label.startswith("com.ghostap.local.")


def test_remote_restart_launches_python_gate_without_shared_worker_script(
    tmp_path,
):
    checkout = tmp_path / "checkout with spaces"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "worker-args"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
uname() { echo Linux; }
snapshot_restart_generation() { printf '%s\n' AAAAAAAAAAAAAAAAAAAAAAAA; }
setsid() {
    printf '%s\n' "$@" > "$CAPTURE"
}
disown() { :; }
remote_restart
for _ in 1 2 3 4 5; do
    [ -s "$CAPTURE" ] && break
    sleep 0.05
done
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    args = capture.read_text(encoding="utf-8").splitlines()
    assert args[:6] == [
        "uv",
        "run",
        "--project",
        str(checkout),
        "python",
        "-m",
    ]
    assert args[6:8] == ["src.utils.restart_gate", "worker"]
    assert args[args.index("--project-dir") + 1] == str(checkout)
    assert "--gate-dir" not in args
    assert "--timeout" not in args
    assert args[args.index("--expected-generation") + 1] == "A" * 24
    assert args[args.index("--restart-script") + 1] == str(script)
    assert args[args.index("--log-file") + 1] == str(checkout / "logs.log")
    assert not (checkout / ".restart_worker.sh").exists()


def test_remote_restart_macos_uses_unique_launchctl_label_per_request(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "launchctl-args"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
uname() { echo Darwin; }
snapshot_restart_generation() { printf '%s\n' AAAAAAAAAAAAAAAAAAAAAAAA; }
launchctl() {
    printf '%s\n' "$*" >> "$CAPTURE"
}
disown() { :; }
remote_restart
remote_restart
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    calls = capture.read_text(encoding="utf-8").splitlines()
    submits = [line for line in calls if line.startswith("submit -l ")]
    assert len(submits) == 2
    labels = [line.split()[2] for line in submits]
    assert labels[0] != labels[1]
    assert all(".restart." in label for label in labels)
    assert all("launch-wrapper" in line for line in submits)
    assert all("--launchd-label" in line for line in submits)
    assert all("--expected-generation AAAAAAAAAAAAAAAAAAAAAAAA" in line for line in submits)
    assert all(f"--project {checkout}" in line for line in submits)
    assert not any(line.startswith("remove ") for line in calls)


def test_remote_restart_preflight_failure_is_synchronous_and_does_not_detach(
    tmp_path,
):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
uname() { echo Linux; }
snapshot_restart_generation() {
    printf '%s\n' snapshot-failed >> "$CAPTURE"
    return 75
}
setsid() {
    printf '%s\n' detached >> "$CAPTURE"
}
log_restart() { :; }
remote_restart
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert capture.read_text(encoding="utf-8").splitlines() == ["snapshot-failed"]
    assert "安全重启预检失败" in result.stdout


def test_in_service_sync_restart_delegates_before_stopping_parent(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
restart_invoked_from_service_tree() { return 0; }
log_restart() { printf 'log:%s\n' "$*" >> "$CAPTURE"; }
remote_restart() { printf '%s\n' remote-worker >> "$CAPTURE"; }
stop_service() { printf '%s\n' stopped-parent >> "$CAPTURE"; return 9; }
start_service() { printf '%s\n' started-child >> "$CAPTURE"; return 9; }
restart_service
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "log:in-service restart delegated to remote worker",
        "remote-worker",
    ]


def test_restart_script_detects_a_real_parent_process_as_ancestor():
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
source "$1"
process_is_descendant_of "$PPID"
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_external_sync_restart_still_waits_for_stop_and_start(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
restart_invoked_from_service_tree() { return 1; }
remote_restart() { printf '%s\n' remote-worker >> "$CAPTURE"; return 9; }
stop_service() { printf '%s\n' stopped >> "$CAPTURE"; return 2; }
start_service() {
    printf 'started:%s\n' "$LOG_MODE" >> "$CAPTURE"
    return 0
}
restart_service
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2, result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "stopped",
        "started:append",
    ]


def test_macos_service_launch_uses_positional_argv_for_quoted_paths(tmp_path):
    checkout = tmp_path / "checkout with ' quote"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "launchctl-argv"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
submitted=0
command() {
    if [ "$1" = "-v" ] && [ "$2" = "setsid" ]; then
        return 1
    fi
    builtin command "$@"
}
launchctl() {
    case "$1" in
        print) [ "$submitted" = "1" ] && printf '%s\n' 'pid = 4242' ;;
        submit)
            printf '%s\n' "$@" > "$CAPTURE"
            submitted=1
            ;;
    esac
}
start_service_process append
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    argv = capture.read_text(encoding="utf-8").splitlines()
    command_text = argv[argv.index("-lc") + 1]
    assert str(checkout) not in command_text
    assert "'$PROJECT_DIR'" not in command_text
    assert 'cd "$1"' in command_text
    assert str(checkout) in argv
    assert str(checkout / "logs.log") in argv


def test_macos_service_launch_failure_is_propagated(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
source "$1"
command() {
    if [ "$1" = "-v" ] && [ "$2" = "setsid" ]; then
        return 1
    fi
    builtin command "$@"
}
launchctl() {
    [ "$1" != "submit" ]
}
if start_service_process append; then
    exit 9
fi
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_macos_service_launch_waits_for_previous_launchctl_pid(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
command() {
    if [ "$1" = "-v" ] && [ "$2" = "setsid" ]; then
        return 1
    fi
    builtin command "$@"
}
launchctl() {
    case "$1" in
        print) printf '%s\n' 'pid = 4242' ;;
        remove) printf '%s\n' remove >> "$CAPTURE" ;;
        submit) printf '%s\n' submit >> "$CAPTURE" ;;
    esac
}
wait_for_pid_exit() {
    printf 'wait:%s:%s\n' "$1" "$2" >> "$CAPTURE"
}
start_service_process append
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "remove",
        "wait:4242:10",
        "submit",
    ]


def test_macos_service_launch_records_new_launchctl_pid(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
source "$1"
submitted=0
command() {
    if [ "$1" = "-v" ] && [ "$2" = "setsid" ]; then
        return 1
    fi
    builtin command "$@"
}
launchctl() {
    case "$1" in
        print)
            if [ "$submitted" = "1" ]; then
                printf '%s\n' 'pid = 4242'
            else
                return 1
            fi
            ;;
        submit) submitted=1 ;;
    esac
}
sleep() { :; }
start_service_process append
printf '%s\n' "$STARTED_PID"
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "4242"


def test_readiness_checks_preferred_pid_even_when_it_was_previously_seen(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "probes"
    capture.touch()
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
READINESS_TIMEOUT=0
get_running_pids() { printf '%s\n' 4242; }
verify_service_readiness() {
    printf '%s\n' "$1" >> "$CAPTURE"
    printf '%s\n' AAAAAAAAAAAAAAAAAAAAAAAA
}
kill() { [ "$1" = "-0" ]; }
wait_for_service_readiness 4242 4242
printf '%s:%s\n' "$PID" "$READY_GENERATION"
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == ["4242"]
    assert result.stdout.strip() == "4242:AAAAAAAAAAAAAAAAAAAAAAAA"


def test_start_service_stops_when_process_launch_fails(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
prepare_python_dependencies() { :; }
prepare_codex_acp_dependency() { :; }
log_restart() { :; }
get_running_pids() { :; }
start_service_process() {
    printf '%s\n' launch-failed >> "$CAPTURE"
    return 1
}
wait_for_service_readiness() {
    printf '%s\n' unexpected-readiness-poll >> "$CAPTURE"
}
start_service
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert capture.read_text(encoding="utf-8").splitlines() == ["launch-failed"]


def test_start_service_publishes_generation_only_after_readiness(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
prepare_python_dependencies() { printf '%s\n' dependencies >> "$CAPTURE"; }
prepare_codex_acp_dependency() { :; }
log_restart() { :; }
start_service_process() {
    STARTED_PID=4242
    printf '%s\n' spawned >> "$CAPTURE"
}
get_running_pids() {
    printf '%s\n' 4242
}
wait_for_service_readiness() {
    printf '%s\n' ready >> "$CAPTURE"
    RUNNING_PIDS=4242
}
publish_restart_generation() {
    printf '%s\n' published >> "$CAPTURE"
}
sleep() { :; }
start_service
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "dependencies",
        "spawned",
        "ready",
        "published",
    ]


def test_start_service_cleans_spawned_process_when_readiness_fails(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
prepare_python_dependencies() { :; }
prepare_codex_acp_dependency() { :; }
log_restart() { :; }
start_service_process() {
    STARTED_PID=4242
    printf '%s\n' spawned >> "$CAPTURE"
}
wait_for_service_readiness() {
    printf '%s\n' readiness-failed >> "$CAPTURE"
    return 1
}
cleanup_failed_start() {
    printf 'cleanup:%s\n' "$1" >> "$CAPTURE"
}
publish_restart_generation() {
    printf '%s\n' unexpected-publish >> "$CAPTURE"
}
start_service
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "spawned",
        "readiness-failed",
        "cleanup:4242",
    ]
    assert "readiness" in result.stdout.lower()


def test_start_service_cleans_ready_process_when_generation_publish_fails(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
prepare_python_dependencies() { :; }
prepare_codex_acp_dependency() { :; }
log_restart() { :; }
start_service_process() { STARTED_PID=4242; }
wait_for_service_readiness() { RUNNING_PIDS=4242; }
publish_restart_generation() {
    printf '%s\n' publish-failed >> "$CAPTURE"
    return 1
}
cleanup_failed_start() {
    printf 'cleanup:%s\n' "$1" >> "$CAPTURE"
}
start_service
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "publish-failed",
        "cleanup:4242",
    ]


def test_failed_start_removes_launchctl_job_before_terminating_pid(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
command() {
    if [ "$1" = "-v" ] && [ "$2" = "launchctl" ]; then
        return 0
    fi
    builtin command "$@"
}
remove_launchctl_service() { printf '%s\n' remove-launchctl >> "$CAPTURE"; }
kill() { [ "$1" = "-0" ]; }
pid_is_ghostap_service() { return 0; }
terminate_service_pid() { printf 'terminate:%s:%s\n' "$1" "$2" >> "$CAPTURE"; }
cleanup_failed_start 4242
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "remove-launchctl",
        "terminate:4242:5",
    ]


def test_forced_stop_is_degraded_and_process_group_is_only_killed_after_grace(
    tmp_path,
):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
TERM_GRACE_DELAY=0
printf '%s\n' 4242 > "$PID_FILE"
alive=1
pid_is_ghostap_service() { return 0; }
get_running_pids() { :; }
log_restart() { printf 'log:%s\n' "$*" >> "$CAPTURE"; }
kill() {
    if [ "$1" = "-0" ]; then
        [ "$alive" = "1" ]
        return
    fi
    printf 'kill:%s\n' "$*" >> "$CAPTURE"
    if [ "$1" = "-9" ]; then
        alive=0
    fi
}
sleep() { printf 'sleep:%s\n' "$1" >> "$CAPTURE"; }
stop_service
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    events = capture.read_text(encoding="utf-8").splitlines()
    assert events.index("kill:4242") < events.index("kill:-9 4242")
    assert "kill:-- -4242" not in events
    assert "kill:-9 -- -4242" in events
    assert "强制" in result.stdout
    assert "✅ 服务已停止" not in result.stdout


def test_stop_waits_for_service_discovered_before_launchctl_remove(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
removed=0
log_restart() { :; }
get_running_pids() {
    if [ "$removed" = "0" ]; then
        printf '%s\n' 4242
    fi
}
launchctl() {
    if [ "$1" = "remove" ]; then
        printf 'launchctl:%s\n' "$*" >> "$CAPTURE"
        removed=1
    fi
}
kill() {
    [ "$1" = "-0" ]
}
wait_for_pid_exit() {
    printf 'wait:%s:%s\n' "$1" "$2" >> "$CAPTURE"
}
stop_service
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    events = capture.read_text(encoding="utf-8").splitlines()
    assert len(events) == 2
    assert events[0].startswith("launchctl:remove com.ghostap.local.")
    assert events[1] == "wait:4242:10"


def test_stop_removes_launchctl_job_before_terminating_pid_file_process(
    tmp_path,
):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "events"
    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
printf '%s\n' 4242 > "$PID_FILE"
log_restart() { :; }
get_running_pids() { :; }
command() {
    if [ "$1" = "-v" ] && [ "$2" = "launchctl" ]; then
        return 0
    fi
    builtin command "$@"
}
remove_launchctl_service() { printf '%s\n' remove-launchctl >> "$CAPTURE"; }
kill() { [ "$1" = "-0" ]; }
pid_is_ghostap_service() { return 0; }
terminate_service_pid() { printf 'terminate:%s:%s\n' "$1" "$2" >> "$CAPTURE"; }
stop_service
'''

    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(script), str(capture)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "remove-launchctl",
        "terminate:4242:30",
    ]


def test_restart_script_has_no_generated_shared_worker_or_heredoc():
    text = RESTART_SCRIPT.read_text(encoding="utf-8")

    assert ".restart_worker.sh" not in text
    assert "WORKER_EOF" not in text


def _build_isolated_bin(tmp_path: Path) -> Path:
    import os

    sys_bin = tmp_path / "sys_bin"
    sys_bin.mkdir(parents=True, exist_ok=True)
    for name in (
        "awk",
        "basename",
        "bash",
        "cat",
        "chmod",
        "cksum",
        "cp",
        "date",
        "dirname",
        "env",
        "find",
        "head",
        "mkdir",
        "pwd",
        "rm",
        "sed",
        "sh",
        "sleep",
        "tr",
        "uname",
    ):
        resolved = shutil.which(name)
        if resolved:
            link = sys_bin / name
            if not link.exists():
                link.symlink_to(resolved)
    assert os.access(sys_bin / "sh", os.X_OK)
    return sys_bin


def test_refresh_uv_path_finds_user_local_bin(tmp_path):
    sys_bin = _build_isolated_bin(tmp_path)
    home_dir = tmp_path / "home"
    uv_bin = home_dir / ".local" / "bin" / "uv"
    uv_bin.parent.mkdir(parents=True)
    uv_bin.write_text("#!/bin/sh\necho uv\n", encoding="utf-8")
    uv_bin.chmod(0o755)

    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
source "$1"
refresh_uv_path
command -v uv
'''
    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT)],
        env={"PATH": str(sys_bin), "HOME": str(home_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(uv_bin)


def test_ensure_standard_bin_path_appends_dirs_preserving_precedence(tmp_path):
    sys_bin = _build_isolated_bin(tmp_path)
    home_dir = tmp_path / "home"
    local_bin = home_dir / ".local" / "bin"
    npm_bin = home_dir / ".npm-global" / "bin"
    local_bin.mkdir(parents=True)
    npm_bin.mkdir(parents=True)
    uv_bin = local_bin / "uv"
    uv_bin.write_text("#!/bin/sh\necho uv\n", encoding="utf-8")
    uv_bin.chmod(0o755)

    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
source "$1"
ensure_standard_bin_path
printf '%s\n' "$PATH"
'''
    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT)],
        env={"PATH": f"{local_bin}:{sys_bin}", "HOME": str(home_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    path_parts = result.stdout.strip().split(":")
    assert path_parts[:2] == [str(local_bin), str(sys_bin)]
    assert str(npm_bin) in path_parts
    for system_extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if Path(system_extra).is_dir():
            assert system_extra in path_parts


def test_refresh_uv_path_does_not_leak_unrelated_standard_bin_dirs(tmp_path):
    sys_bin = _build_isolated_bin(tmp_path)
    home_dir = tmp_path / "home"
    local_bin = home_dir / ".local" / "bin"
    npm_bin = home_dir / ".npm-global" / "bin"
    local_bin.mkdir(parents=True)
    npm_bin.mkdir(parents=True)

    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
source "$1"
refresh_uv_path || true
printf '%s\n' "$PATH"
'''
    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT)],
        env={"PATH": str(sys_bin), "HOME": str(home_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    path_parts = result.stdout.strip().split(":")
    assert str(npm_bin) not in path_parts
    for system_extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if not (Path(system_extra) / "uv").is_file():
            assert system_extra not in path_parts


def test_macos_service_launch_bootstraps_standard_bin_path_under_minimal_env(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    capture = tmp_path / "launchctl-argv"
    home_dir = tmp_path / "home with space"
    local_bin = home_dir / ".local" / "bin"
    npm_bin = home_dir / ".npm-global" / "bin"
    local_bin.mkdir(parents=True)
    npm_bin.mkdir(parents=True)
    fake_py = checkout / ".venv" / "bin" / "python"
    fake_py.parent.mkdir(parents=True)
    fake_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_py.chmod(0o755)

    submit_shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
submitted=0
command() {
    if [ "$1" = "-v" ] && [ "$2" = "setsid" ]; then
        return 1
    fi
    builtin command "$@"
}
launchctl() {
    case "$1" in
        print) [ "$submitted" = "1" ] && printf '%s\n' 'pid = 4242' ;;
        submit)
            printf '%s\n' "$@" > "$CAPTURE"
            submitted=1
            ;;
    esac
}
start_service_process append
'''
    result = subprocess.run(
        ["bash", "-c", submit_shell, "bash", str(script), str(capture)],
        env={"PATH": "/usr/bin:/bin", "HOME": str(home_dir)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    argv = capture.read_text(encoding="utf-8").splitlines()
    command_text = argv[argv.index("-lc") + 1]
    assert "/opt/homebrew/bin" in command_text
    assert "/usr/local/bin" in command_text
    assert "$HOME/.local/bin" in command_text
    assert "$HOME/.npm-global/bin" in command_text

    # Execute only the PATH bootstrap prefix under a stripped launchd-like env.
    bootstrap_prefix = command_text.split('cd "$1"', 1)[0]
    probe = subprocess.run(
        ["/bin/bash", "-lc", f'{bootstrap_prefix}printf "%s\\n" "$PATH"'],
        env={"PATH": "/usr/bin:/bin", "HOME": str(home_dir)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    path_parts = probe.stdout.strip().split(":")
    assert str(npm_bin) in path_parts
    assert str(local_bin) in path_parts
    for system_extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if Path(system_extra).is_dir():
            assert system_extra in path_parts


def test_ensure_uv_available_auto_installs_via_curl(tmp_path):
    sys_bin = _build_isolated_bin(tmp_path)
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    capture = tmp_path / "events"

    (sys_bin / "curl").write_text(
        f"""#!/bin/sh
echo "curl:$*" >> "{capture}"
cat <<'EOS'
mkdir -p "$HOME/.local/bin"
printf '#!/bin/sh\\necho uv\\n' > "$HOME/.local/bin/uv"
chmod +x "$HOME/.local/bin/uv"
EOS
""",
        encoding="utf-8",
    )
    (sys_bin / "curl").chmod(0o755)

    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
log_restart() { printf 'log:%s\n' "$*" >> "$CAPTURE"; }
ensure_uv_available
command -v uv >> "$CAPTURE"
'''
    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT), str(capture)],
        env={"PATH": str(sys_bin), "HOME": str(home_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "正在自动安装 uv" in result.stdout
    assert "uv 自动安装完成" in result.stdout
    lines = capture.read_text(encoding="utf-8").splitlines()
    assert "log:uv missing attempting auto-install" in lines
    assert any(line.startswith("curl:-LsSf https://astral.sh/uv/install.sh") for line in lines)
    assert "log:uv auto-install succeeded" in lines
    assert str(home_dir / ".local" / "bin" / "uv") in lines


def test_ensure_uv_available_falls_back_to_wget_when_curl_fails(tmp_path):
    sys_bin = _build_isolated_bin(tmp_path)
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    capture = tmp_path / "events"

    (sys_bin / "curl").write_text(
        f'#!/bin/sh\necho "curl-fail" >> "{capture}"\nexit 22\n',
        encoding="utf-8",
    )
    (sys_bin / "curl").chmod(0o755)
    (sys_bin / "wget").write_text(
        f"""#!/bin/sh
echo "wget:$*" >> "{capture}"
cat <<'EOS'
mkdir -p "$HOME/.local/bin"
printf '#!/bin/sh\\necho uv\\n' > "$HOME/.local/bin/uv"
chmod +x "$HOME/.local/bin/uv"
EOS
""",
        encoding="utf-8",
    )
    (sys_bin / "wget").chmod(0o755)

    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
log_restart() { printf 'log:%s\n' "$*" >> "$CAPTURE"; }
ensure_uv_available
'''
    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT), str(capture)],
        env={"PATH": str(sys_bin), "HOME": str(home_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    lines = capture.read_text(encoding="utf-8").splitlines()
    assert "curl-fail" in lines
    assert any(line.startswith("wget:-qO-") for line in lines)
    assert "log:uv auto-install succeeded" in lines


def test_ensure_uv_available_falls_back_to_pip_when_downloaders_missing(tmp_path):
    sys_bin = _build_isolated_bin(tmp_path)
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    capture = tmp_path / "events"

    (sys_bin / "python3").write_text(
        f"""#!/bin/sh
echo "python3:$*" >> "{capture}"
if [ "$1" = "-m" ] && [ "$2" = "pip" ] && [ "$3" = "--version" ]; then
    echo "pip 24.0"
    exit 0
fi
if [ "$1" = "-m" ] && [ "$2" = "pip" ] && [ "$3" = "install" ]; then
    mkdir -p "$HOME/.local/bin"
    printf '#!/bin/sh\\necho uv\\n' > "$HOME/.local/bin/uv"
    chmod +x "$HOME/.local/bin/uv"
    exit 0
fi
exit 1
""",
        encoding="utf-8",
    )
    (sys_bin / "python3").chmod(0o755)

    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export CAPTURE="$2"
source "$1"
log_restart() { printf 'log:%s\n' "$*" >> "$CAPTURE"; }
ensure_uv_available
'''
    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT), str(capture)],
        env={"PATH": str(sys_bin), "HOME": str(home_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    lines = capture.read_text(encoding="utf-8").splitlines()
    assert "python3:-m pip --version" in lines
    assert "python3:-m pip install --user uv" in lines
    assert "log:uv auto-install succeeded" in lines


def test_ensure_uv_available_respects_auto_install_disabled(tmp_path):
    sys_bin = _build_isolated_bin(tmp_path)
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    capture = tmp_path / "events"

    shell = r'''
export GHOSTAP_RESTART_LIBRARY_ONLY=1
export GHOSTAP_AUTO_INSTALL_UV=0
export CAPTURE="$2"
source "$1"
log_restart() { printf 'log:%s\n' "$*" >> "$CAPTURE"; }
ensure_uv_available
'''
    result = subprocess.run(
        ["bash", "-c", shell, "bash", str(RESTART_SCRIPT), str(capture)],
        env={"PATH": str(sys_bin), "HOME": str(home_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "GHOSTAP_AUTO_INSTALL_UV=0" in result.stdout
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "log:python dependency sync failed missing uv"
    ]


@pytest.mark.parametrize("subcommand", ["install", "bootstrap"])
def test_restart_install_and_bootstrap_subcommands(tmp_path, subcommand):
    import os
    import stat

    sys_bin = _build_isolated_bin(tmp_path)
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    script = checkout / "restart.sh"
    shutil.copy2(RESTART_SCRIPT, script)
    shutil.copy2(ROOT / ".env.example", checkout / ".env.example")
    capture = tmp_path / "uv-calls"

    (sys_bin / "uv").write_text(
        f'#!/bin/sh\necho "$*" >> "{capture}"\nexit 0\n',
        encoding="utf-8",
    )
    (sys_bin / "uv").chmod(0o755)

    res1 = subprocess.run(
        ["bash", str(script), subcommand],
        env={"PATH": str(sys_bin), "HOME": str(home_dir)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res1.returncode == 0, res1.stderr
    env_file = checkout / ".env"
    assert env_file.is_file()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert "sync --check --group dev" in capture.read_text(encoding="utf-8").splitlines()
    assert "./restart.sh start" in res1.stdout

    # Existing .env must not be overwritten on repeat run
    env_file.write_text("APP_ID=custom_keep\n", encoding="utf-8")
    os.chmod(env_file, 0o600)
    res2 = subprocess.run(
        ["bash", str(script), subcommand],
        env={"PATH": str(sys_bin), "HOME": str(home_dir)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode == 0, res2.stderr
    assert env_file.read_text(encoding="utf-8") == "APP_ID=custom_keep\n"
    assert "保留已有配置文件" in res2.stdout
