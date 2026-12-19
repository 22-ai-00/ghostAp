#!/bin/bash

SCRIPT_PATH="${BASH_SOURCE[0]:-$0}"
PROJECT_DIR="$(cd "$(dirname "$SCRIPT_PATH")" && pwd -P)"
LOG_FILE="$PROJECT_DIR/logs.log"
PID_FILE="$PROJECT_DIR/.ghostap.pid"
PYTHON_BIN="$PROJECT_DIR/.venv/bin/python"

RESTART_GRACE_DELAY="${GHOSTAP_RESTART_GRACE_DELAY:-1}"
TERM_GRACE_DELAY="${GHOSTAP_TERM_GRACE_DELAY:-30}"
RESIDUAL_GRACE_DELAY="${GHOSTAP_RESIDUAL_GRACE_DELAY:-10}"
READINESS_TIMEOUT="${GHOSTAP_READINESS_TIMEOUT:-60}"
READINESS_POLL_INTERVAL="${GHOSTAP_READINESS_POLL_INTERVAL:-1}"
START_FAILURE_GRACE_DELAY="${GHOSTAP_START_FAILURE_GRACE_DELAY:-5}"
START_PROCESS_PID_TIMEOUT="${GHOSTAP_START_PROCESS_PID_TIMEOUT:-10}"
LOG_MODE="${GHOSTAP_LOG_MODE:-truncate}"
STARTED_PID=""
RESTART_REQUEST_SEQUENCE=0
PYTHON_DEPENDENCY_SECONDS=0
PROJECT_LAUNCHCTL_ID=$(printf '%s' "$PROJECT_DIR" | cksum | awk '{print $1}')
LAUNCHCTL_LABEL="${GHOSTAP_LAUNCHCTL_LABEL:-com.ghostap.local.${PROJECT_LAUNCHCTL_ID}}"
CODEX_ACP_NPM_PACKAGE="${GHOSTAP_CODEX_ACP_NPM_PACKAGE:-@agentclientprotocol/codex-acp@1.2.0}"
# Keep service readiness independent from npm/Codex network availability.
# Operators may explicitly opt in when they prefer eager adapter installation.
PREPARE_CODEX_ACP="${GHOSTAP_PREPARE_CODEX_ACP:-0}"
SYNC_PYTHON_DEPENDENCIES="${GHOSTAP_SYNC_PYTHON_DEPENDENCIES:-1}"
AUTO_INSTALL_UV="${GHOSTAP_AUTO_INSTALL_UV:-1}"
UV_INSTALLER_URL="${GHOSTAP_UV_INSTALLER_URL:-https://astral.sh/uv/install.sh}"

cd "$PROJECT_DIR"

get_running_pids() {
    local pid command
    while read -r pid command; do
        [ -n "$pid" ] || continue
        if pid_is_ghostap_service "$pid" "$command"; then
            echo "$pid"
        fi
    done < <(ps -axo pid=,command= 2>/dev/null)
}

pid_belongs_to_project() {
    local pid="$1"
    local process_cwd=""
    case "$(uname -s)" in
        Linux)
            process_cwd=$(readlink -f "/proc/$pid/cwd" 2>/dev/null) || return 1
            ;;
        Darwin)
            command -v lsof >/dev/null 2>&1 || return 1
            process_cwd=$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1)
            ;;
        *)
            command -v pwdx >/dev/null 2>&1 || return 1
            process_cwd=$(pwdx "$pid" 2>/dev/null | sed 's/^[^:]*:[[:space:]]*//')
            ;;
    esac
    [ -n "$process_cwd" ] && [ "$process_cwd" = "$PROJECT_DIR" ]
}

pid_is_ghostap_service() {
    local pid="$1"
    local process_command="${2:-}"
    local command_kind=""
    if [ -z "$process_command" ]; then
        process_command=$(ps -p "$pid" -o command= 2>/dev/null) || return 1
    fi
    case "$process_command" in
        "$PYTHON_BIN -m src.main"|".venv/bin/python -m src.main")
            command_kind="python"
            ;;
        "uv run python -m src.main"|*/uv\ run\ python\ -m\ src.main)
            command_kind="uv"
            ;;
        *) return 1 ;;
    esac
    pid_belongs_to_project "$pid" || return 1
    if [ "$(uname -s)" = "Linux" ]; then
        local process_exe expected_exe
        process_exe=$(readlink -f "/proc/$pid/exe" 2>/dev/null) || return 1
        if [ "$command_kind" = "python" ]; then
            expected_exe=$(readlink -f "$PYTHON_BIN" 2>/dev/null) || return 1
        else
            expected_exe=$(command -v uv 2>/dev/null) || return 1
            expected_exe=$(readlink -f "$expected_exe" 2>/dev/null) || return 1
        fi
        [ "$process_exe" = "$expected_exe" ] || return 1
    fi
    return 0
}

log_restart() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') [RESTART] $*" >> "$LOG_FILE"
}

format_elapsed() {
    local total_seconds="${1:-0}"
    if (( total_seconds < 1 )); then
        echo "<1 秒"
    elif (( total_seconds < 60 )); then
        echo "${total_seconds} 秒"
    else
        echo "$((total_seconds / 60)) 分 $((total_seconds % 60)) 秒"
    fi
}

build_restart_python_command() {
    if [ -x "$PYTHON_BIN" ]; then
        RESTART_PYTHON_COMMAND=("$PYTHON_BIN")
    else
        ensure_uv_available || return 1
        RESTART_PYTHON_COMMAND=(uv run --project "$PROJECT_DIR" python)
    fi
}

verify_service_readiness() {
    local service_pid="$1"
    build_restart_python_command || return 1
    "${RESTART_PYTHON_COMMAND[@]}" -m src.utils.restart_gate ready \
        --project-dir "$PROJECT_DIR" \
        --service-pid "$service_pid"
}

publish_restart_generation() {
    local service_pid="${1:-${PID:-}}"
    [ -n "$service_pid" ] || return 1
    verify_service_readiness "$service_pid" >/dev/null
}

snapshot_restart_generation() {
    build_restart_python_command || return 1
    "${RESTART_PYTHON_COMMAND[@]}" -m src.utils.restart_gate snapshot \
        --project-dir "$PROJECT_DIR"
}

get_launchctl_service_pid() {
    command -v launchctl >/dev/null 2>&1 || return 1
    launchctl print "gui/$(id -u)/$LAUNCHCTL_LABEL" 2>/dev/null |
        awk '$1 == "pid" && $2 == "=" && $3 ~ /^[0-9]+$/ { print $3; exit }'
}

wait_for_launchctl_service_pid() {
    local deadline=$((SECONDS + START_PROCESS_PID_TIMEOUT))
    local launchctl_pid=""
    while :; do
        launchctl_pid=$(get_launchctl_service_pid) || true
        if [[ "$launchctl_pid" =~ ^[0-9]+$ ]]; then
            echo "$launchctl_pid"
            return 0
        fi
        if (( SECONDS >= deadline )); then
            return 1
        fi
        sleep "$READINESS_POLL_INTERVAL"
    done
}

remove_launchctl_service() {
    local launchctl_pid=""
    launchctl_pid=$(get_launchctl_service_pid) || true
    launchctl remove "$LAUNCHCTL_LABEL" >/dev/null 2>&1 || true
    if [ -n "$launchctl_pid" ]; then
        wait_for_pid_exit "$launchctl_pid" "$RESIDUAL_GRACE_DELAY"
    fi
}

start_service_process() {
    local mode="${1:-truncate}"
    local detach_cmd=()
    ensure_standard_bin_path
    if command -v setsid >/dev/null 2>&1; then
        detach_cmd=(setsid)
    elif command -v launchctl >/dev/null 2>&1; then
        remove_launchctl_service || return 1
        unset VIRTUAL_ENV
        # launchctl submit executes in launchd's minimal PATH rather than the
        # caller's environment, and /bin/bash -lc does not read ~/.zprofile.
        local launchctl_path_bootstrap='for d in "${HOME:+$HOME/.npm-global/bin}" "${HOME:+$HOME/.local/bin}" /opt/homebrew/bin /usr/local/bin; do [ -n "$d" ] && [ -d "$d" ] && case ":$PATH:" in *":$d:"*) ;; *) PATH="${PATH:+$PATH:}$d";; esac; done; export PATH; '
        if [ -x "$PYTHON_BIN" ]; then
            launchctl submit -l "$LAUNCHCTL_LABEL" -- /bin/bash -lc \
                "${launchctl_path_bootstrap}"'cd "$1" && exec "$2" -m src.main >>"$3" 2>&1' \
                bash "$PROJECT_DIR" "$PYTHON_BIN" "$LOG_FILE" || return 1
        else
            ensure_uv_available || return 1
            launchctl submit -l "$LAUNCHCTL_LABEL" -- /bin/bash -lc \
                "${launchctl_path_bootstrap}"'cd "$1" && exec uv run python -m src.main >>"$2" 2>&1' \
                bash "$PROJECT_DIR" "$LOG_FILE" || return 1
        fi
        STARTED_PID=$(wait_for_launchctl_service_pid) || return 1
        return 0
    fi

    unset VIRTUAL_ENV
    export MALLOC_ARENA_MAX="${GHOSTAP_MALLOC_ARENA_MAX:-2}"
    if [ -x "$PYTHON_BIN" ]; then
        if [ "$mode" = "append" ]; then
            nohup "${detach_cmd[@]}" "$PYTHON_BIN" -m src.main >> "$LOG_FILE" 2>&1 &
        else
            nohup "${detach_cmd[@]}" "$PYTHON_BIN" -m src.main > "$LOG_FILE" 2>&1 &
        fi
    else
        ensure_uv_available || return 1
        if [ "$mode" = "append" ]; then
            nohup "${detach_cmd[@]}" uv run python -m src.main >> "$LOG_FILE" 2>&1 &
        else
            nohup "${detach_cmd[@]}" uv run python -m src.main > "$LOG_FILE" 2>&1 &
        fi
    fi
    STARTED_PID=$!
    disown "$STARTED_PID" 2>/dev/null || true
}

wait_for_service_readiness() {
    local preferred_pid="${1:-}"
    local previous_pids="${2:-}"
    local deadline=$((SECONDS + READINESS_TIMEOUT))
    local candidates candidate generation previous

    while :; do
        if [ -n "$preferred_pid" ]; then
            candidates="$preferred_pid"
        else
            candidates=$(get_running_pids)
        fi
        for candidate in $candidates; do
            previous=0
            if [ -z "$preferred_pid" ]; then
                for prior_pid in $previous_pids; do
                    if [ "$candidate" = "$prior_pid" ]; then
                        previous=1
                        break
                    fi
                done
            fi
            [ "$previous" = "0" ] || continue
            if generation=$(verify_service_readiness "$candidate" 2>/dev/null) &&
                [[ "$generation" =~ ^[A-Za-z0-9_-]{20,64}$ ]]; then
                PID="$candidate"
                READY_GENERATION="$generation"
                RUNNING_PIDS=$(get_running_pids)
                [ -n "$RUNNING_PIDS" ] || RUNNING_PIDS="$candidate"
                return 0
            fi
        done

        if [ -n "$preferred_pid" ] && ! kill -0 "$preferred_pid" 2>/dev/null; then
            return 1
        fi
        if (( SECONDS >= deadline )); then
            return 1
        fi
        sleep "$READINESS_POLL_INTERVAL"
    done
}

service_command_label() {
    if [ -x "$PYTHON_BIN" ]; then
        echo "$PYTHON_BIN -m src.main"
    else
        echo "uv run python -m src.main"
    fi
}

venv_has_stale_entrypoint_shebang() {
    [ -d "$PROJECT_DIR/.venv/bin" ] || return 1
    local script first_line interpreter
    while IFS= read -r -d '' script; do
        IFS= read -r first_line < "$script" || continue
        case "$first_line" in
            '#!'*/.venv/bin/python*)
                interpreter="${first_line#\#!}"
                case "$interpreter" in
                    "$PROJECT_DIR"/.venv/bin/python*) ;;
                    *) return 0 ;;
                esac
                ;;
        esac
    done < <(find "$PROJECT_DIR/.venv/bin" -maxdepth 1 -type f -perm -u+x -print0)
    return 1
}

ensure_standard_bin_path() {
    local candidate_dirs=()
    if [ -n "${HOME:-}" ]; then
        candidate_dirs+=(
            "$HOME/.npm-global/bin"
            "$HOME/.local/bin"
        )
    fi
    candidate_dirs+=(
        "/opt/homebrew/bin"
        "/usr/local/bin"
    )
    local dir=""
    for dir in "${candidate_dirs[@]}"; do
        if [ -d "$dir" ]; then
            case ":$PATH:" in
                *":$dir:"*) ;;
                *) export PATH="${PATH:+$PATH:}$dir" ;;
            esac
        fi
    done
}

refresh_uv_path() {
    # Only expose directories containing uv so unrelated host tools (e.g. brew)
    # do not leak into ensure_uv_available() fallbacks.
    if command -v uv >/dev/null 2>&1; then
        return 0
    fi
    local candidate_dirs=()
    if [ -n "${HOME:-}" ]; then
        candidate_dirs+=(
            "$HOME/.local/bin"
            "$HOME/.cargo/bin"
        )
        local py_user_bin=""
        for py_user_bin in "$HOME"/Library/Python/*/bin; do
            if [ -d "$py_user_bin" ]; then
                candidate_dirs+=("$py_user_bin")
            fi
        done
    fi
    candidate_dirs+=(
        "/opt/homebrew/bin"
        "/usr/local/bin"
    )
    local dir=""
    for dir in "${candidate_dirs[@]}"; do
        if [ -x "$dir/uv" ]; then
            case ":$PATH:" in
                *":$dir:"*) ;;
                *) export PATH="$dir:$PATH" ;;
            esac
            if command -v uv >/dev/null 2>&1; then
                return 0
            fi
        fi
    done
    return 1
}

ensure_uv_available() {
    refresh_uv_path || true
    if command -v uv >/dev/null 2>&1; then
        return 0
    fi

    if [ "$AUTO_INSTALL_UV" = "0" ]; then
        echo "❌ 未找到 uv，且已禁用自动安装（GHOSTAP_AUTO_INSTALL_UV=0）"
        log_restart "python dependency sync failed missing uv"
        return 1
    fi

    echo "📦 未检测到 uv，正在自动安装 uv..."
    log_restart "uv missing attempting auto-install"

    local installed=0
    if command -v curl >/dev/null 2>&1; then
        if (set -o pipefail; curl -LsSf "$UV_INSTALLER_URL" | env UV_NO_MODIFY_PATH=1 sh); then
            installed=1
        fi
    fi
    if [ "$installed" = "0" ] && command -v wget >/dev/null 2>&1; then
        if (set -o pipefail; wget -qO- "$UV_INSTALLER_URL" | env UV_NO_MODIFY_PATH=1 sh); then
            installed=1
        fi
    fi
    if [ "$installed" = "0" ] && command -v brew >/dev/null 2>&1; then
        if brew install uv; then
            installed=1
        fi
    fi
    if [ "$installed" = "0" ] && command -v python3 >/dev/null 2>&1 && python3 -m pip --version >/dev/null 2>&1; then
        if python3 -m pip install --user uv; then
            installed=1
        fi
    fi

    refresh_uv_path || true
    if command -v uv >/dev/null 2>&1; then
        echo "✅ uv 自动安装完成"
        log_restart "uv auto-install succeeded"
        return 0
    fi

    echo "❌ uv 自动安装失败，请手动安装 uv: https://docs.astral.sh/uv/getting-started/installation/"
    log_restart "uv auto-install failed"
    return 1
}

prepare_python_dependencies() {
    local phase_started_at=$SECONDS
    if [ "$SYNC_PYTHON_DEPENDENCIES" = "0" ]; then
        PYTHON_DEPENDENCY_SECONDS=0
        echo "已跳过 GhostAP Python 依赖检查"
        log_restart "python dependency sync skipped"
        return
    fi
    ensure_uv_available || return 1

    echo "正在检查 GhostAP Python 依赖..."
    if venv_has_stale_entrypoint_shebang; then
        echo "检测到项目目录迁移，正在重新安装依赖并预编译字节码..."
        if uv sync --group dev --reinstall --compile-bytecode; then
            PYTHON_DEPENDENCY_SECONDS=$((SECONDS - phase_started_at))
            echo "✅ Python 环境已重建（耗时 $(format_elapsed "$PYTHON_DEPENDENCY_SECONDS")）"
            log_restart "python dependencies reinstalled stale entrypoint shebang seconds=$PYTHON_DEPENDENCY_SECONDS"
            return
        fi
        PYTHON_DEPENDENCY_SECONDS=$((SECONDS - phase_started_at))
        echo "❌ Python 虚拟环境入口脚本修复失败"
        log_restart "python dependency reinstall failed stale entrypoint shebang seconds=$PYTHON_DEPENDENCY_SECONDS"
        return 1
    elif uv sync --check --group dev >/dev/null 2>&1; then
        PYTHON_DEPENDENCY_SECONDS=$((SECONDS - phase_started_at))
        echo "✅ Python 依赖已是最新（检查耗时 $(format_elapsed "$PYTHON_DEPENDENCY_SECONDS")）"
        log_restart "python dependencies already synchronized seconds=$PYTHON_DEPENDENCY_SECONDS"
        return
    fi
    echo "检测到依赖变更，正在解析、安装并预编译 Python 字节码..."
    if uv sync --group dev --compile-bytecode; then
        PYTHON_DEPENDENCY_SECONDS=$((SECONDS - phase_started_at))
        echo "✅ Python 依赖同步完成（耗时 $(format_elapsed "$PYTHON_DEPENDENCY_SECONDS")）"
        log_restart "python dependencies synced seconds=$PYTHON_DEPENDENCY_SECONDS"
    else
        PYTHON_DEPENDENCY_SECONDS=$((SECONDS - phase_started_at))
        echo "❌ Python 依赖同步失败"
        log_restart "python dependency sync failed seconds=$PYTHON_DEPENDENCY_SECONDS"
        return 1
    fi
}

codex_native_acp_available() {
    command -v codex >/dev/null 2>&1 || return 1
    codex acp serve --help 2>&1 | grep -Eiq "(acp serve|acp.*server)"
}

prepare_codex_acp_dependency() {
    if [ "$PREPARE_CODEX_ACP" = "0" ]; then
        log_restart "codex acp fallback preheat skipped"
        return
    fi
    if codex_native_acp_available; then
        log_restart "codex native acp serve available"
        return
    fi
    if ! command -v npx >/dev/null 2>&1; then
        echo "⚠️  未找到 npx，Codex ACP fallback 可能无法启动"
        log_restart "codex acp fallback missing npx"
        return
    fi

    echo "准备 Codex ACP fallback 依赖..."
    if npx --yes "$CODEX_ACP_NPM_PACKAGE" --version >/dev/null 2>&1; then
        log_restart "codex acp fallback ready package=$CODEX_ACP_NPM_PACKAGE"
    else
        echo "⚠️  Codex ACP fallback 依赖预热失败，后续 /codex 可能启动失败"
        log_restart "codex acp fallback preheat failed package=$CODEX_ACP_NPM_PACKAGE"
    fi
}

wait_for_pid_exit() {
    local target_pid="$1"
    local timeout="$2"
    local deadline=$((SECONDS + timeout))

    while kill -0 "$target_pid" 2>/dev/null; do
        if (( SECONDS >= deadline )); then
            return 1
        fi
        sleep 1
    done
    return 0
}

terminate_service_pid() {
    local target_pid="$1"
    local grace_delay="$2"

    kill "$target_pid" 2>/dev/null || true
    if wait_for_pid_exit "$target_pid" "$grace_delay"; then
        return 0
    fi

    echo "进程 $target_pid 未在宽限期内退出，正在强制终止..."
    kill -9 "$target_pid" 2>/dev/null || true
    kill -9 -- -"$target_pid" 2>/dev/null || true
    return 2
}

cleanup_failed_start() {
    local target_pid="${1:-}"

    if command -v launchctl >/dev/null 2>&1; then
        remove_launchctl_service || true
    fi
    [ -n "$target_pid" ] || return 0
    if kill -0 "$target_pid" 2>/dev/null && pid_is_ghostap_service "$target_pid"; then
        terminate_service_pid "$target_pid" "$START_FAILURE_GRACE_DELAY" || true
    fi
    if [ -f "$PID_FILE" ] && [ "$(cat "$PID_FILE" 2>/dev/null)" = "$target_pid" ]; then
        rm -f "$PID_FILE"
    fi
}

stop_service() {
    local stop_started_at=$SECONDS
    local forced=0
    local target_pid=""
    local discovered_pids=""
    local residual_pids=""
    local p=""

    echo "正在停止 GhostAP 服务..."
    log_restart "stop begin"
    discovered_pids=$(get_running_pids)

    # launchctl submit creates a keepalive job on macOS.  Unload it before
    # signalling the PID-file process so launchd cannot respawn a replacement
    # while the original service is still completing graceful shutdown.
    if command -v launchctl >/dev/null 2>&1; then
        if ! remove_launchctl_service; then
            forced=1
        fi
    fi

    if [ -f "$PID_FILE" ]; then
        target_pid=$(cat "$PID_FILE")
        if kill -0 "$target_pid" 2>/dev/null &&
            pid_is_ghostap_service "$target_pid"; then
            if ! terminate_service_pid "$target_pid" "$TERM_GRACE_DELAY"; then
                forced=1
            fi
            echo "已停止进程 PID: $target_pid"
        elif kill -0 "$target_pid" 2>/dev/null; then
            echo "忽略不属于当前项目的 PID 文件记录: $target_pid"
            log_restart "stale pid file ignored pid=$target_pid"
        fi
        rm -f "$PID_FILE"
    fi

    for p in $discovered_pids; do
        if kill -0 "$p" 2>/dev/null &&
            ! wait_for_pid_exit "$p" "$RESIDUAL_GRACE_DELAY"; then
            if pid_is_ghostap_service "$p" &&
                ! terminate_service_pid "$p" "$RESIDUAL_GRACE_DELAY"; then
                forced=1
            fi
        fi
    done

    residual_pids=$(get_running_pids)
    if [ -n "$residual_pids" ]; then
        echo "发现残留进程: $(echo "$residual_pids" | tr '\n' ' ')，正在清理..."
        for p in $residual_pids; do
            if pid_is_ghostap_service "$p" &&
                ! terminate_service_pid "$p" "$RESIDUAL_GRACE_DELAY"; then
                forced=1
            fi
        done
    fi

    if [ "$forced" = "1" ]; then
        local stop_elapsed=$((SECONDS - stop_started_at))
        echo "⚠️  服务已强制停止；本次停止为降级完成（耗时 $(format_elapsed "$stop_elapsed")）"
        log_restart "stop degraded forced termination seconds=$stop_elapsed"
        return 2
    fi

    local stop_elapsed=$((SECONDS - stop_started_at))
    echo "✅ 服务已停止（耗时 $(format_elapsed "$stop_elapsed")）"
    log_restart "stop done graceful seconds=$stop_elapsed"
    return 0
}

start_service() {
    local start_started_at=$SECONDS
    local readiness_started_at=0
    local readiness_elapsed=0
    local start_elapsed=0
    local previous_running_pids=""
    echo "正在启动 GhostAP 服务..."
    ensure_standard_bin_path
    local start_log_mode="$LOG_MODE"
    if [ "$start_log_mode" != "append" ]; then
        : > "$LOG_FILE"
        start_log_mode="append"
    fi
    prepare_python_dependencies || return 1
    prepare_codex_acp_dependency
    log_restart "start begin cmd=$(service_command_label)"
    previous_running_pids=$(get_running_pids)
    if ! start_service_process "$start_log_mode"; then
        echo "❌ 启动失败：无法创建 GhostAP 服务进程"
        log_restart "start failed process launch"
        return 1
    fi
    PID="$STARTED_PID"
    if [ -n "$PID" ]; then
        echo "$PID" > "$PID_FILE"
    fi

    readiness_started_at=$SECONDS
    echo "正在初始化 GhostAP Python 服务并等待 readiness（上限 ${READINESS_TIMEOUT}s）..."
    if ! wait_for_service_readiness "$PID" "$previous_running_pids"; then
        readiness_elapsed=$((SECONDS - readiness_started_at))
        echo "❌ 启动失败：服务未在 ${READINESS_TIMEOUT}s 内通过 readiness 检查"
        log_restart "start failed readiness pid=$PID seconds=$readiness_elapsed"
        cleanup_failed_start "$PID"
        return 1
    fi
    if [ -z "$PID" ]; then
        PID=$(echo "$RUNNING_PIDS" | awk 'NR==1 {print $1}')
    fi
    echo "$PID" > "$PID_FILE"
    if ! publish_restart_generation "$PID"; then
        echo "❌ 服务 readiness 已通过，但无法确认安全重启 generation"
        log_restart "start failed generation publish pid=$PID"
        cleanup_failed_start "$PID"
        return 1
    fi
    readiness_elapsed=$((SECONDS - readiness_started_at))
    start_elapsed=$((SECONDS - start_started_at))
    echo "✅ GhostAP 服务已启动且 readiness 已通过（初始化 $(format_elapsed "$readiness_elapsed")，总计 $(format_elapsed "$start_elapsed")）"
    echo "   进程: $RUNNING_PIDS"
    echo "   启动命令: $(service_command_label)"
    echo "   日志: $LOG_FILE"
    log_restart "start ready pid=$PID running=$RUNNING_PIDS generation=${READY_GENERATION:-verified} dependency_seconds=$PYTHON_DEPENDENCY_SECONDS readiness_seconds=$readiness_elapsed total_seconds=$start_elapsed"
    return 0
}

show_status() {
    PIDS=$(get_running_pids)
    if [ -n "$PIDS" ]; then
        echo "✅ GhostAP 正在运行"
        echo "   进程列表:"
        for PID in $PIDS; do
            ps -p "$PID" -o pid=,command=
        done
    else
        echo "❌ GhostAP 未运行"
    fi
}

remote_restart() {
    echo "🔄 触发远程重启..."

    build_restart_python_command || return 1
    local expected_generation=""
    if ! expected_generation="$(snapshot_restart_generation)"; then
        echo "❌ 安全重启预检失败，未启动重启 worker"
        log_restart "remote worker preflight failed"
        return 1
    fi
    if [[ ! "$expected_generation" =~ ^[A-Za-z0-9_-]{20,64}$ ]]; then
        echo "❌ 安全重启预检返回了无效 generation"
        log_restart "remote worker preflight invalid generation"
        return 1
    fi
    local worker_command=(
        "${RESTART_PYTHON_COMMAND[@]}"
        -m src.utils.restart_gate worker
        --project-dir "$PROJECT_DIR"
        --expected-generation "$expected_generation"
        --restart-script "$PROJECT_DIR/restart.sh"
        --log-file "$LOG_FILE"
        --delay "$RESTART_GRACE_DELAY"
    )
    local worker_pid=""

    case "$(uname -s)" in
        Linux)
            if ! command -v setsid >/dev/null 2>&1; then
                echo "❌ 当前 Linux 缺少 setsid，拒绝启动不安全的远程重启"
                log_restart "remote worker rejected missing setsid"
                return 1
            fi
            setsid "${worker_command[@]}" </dev/null >/dev/null 2>&1 &
            worker_pid=$!
            ;;
        Darwin)
            if ! command -v launchctl >/dev/null 2>&1; then
                echo "❌ 当前 macOS 缺少 launchctl，拒绝启动不安全的远程重启"
                log_restart "remote worker rejected missing launchctl"
                return 1
            fi
            RESTART_REQUEST_SEQUENCE=$((RESTART_REQUEST_SEQUENCE + 1))
            local request_label
            request_label="${LAUNCHCTL_LABEL}.restart.$$.$RESTART_REQUEST_SEQUENCE.$RANDOM"
            worker_command=(
                "${RESTART_PYTHON_COMMAND[@]}"
                -m src.utils.restart_gate launch-wrapper
                --project-dir "$PROJECT_DIR"
                --expected-generation "$expected_generation"
                --restart-script "$PROJECT_DIR/restart.sh"
                --log-file "$LOG_FILE"
                --delay "$RESTART_GRACE_DELAY"
                --launchd-label "$request_label"
            )
            if ! launchctl submit -l "$request_label" -- \
                "${worker_command[@]}" >/dev/null 2>&1; then
                echo "❌ launchctl 无法启动安全重启 worker"
                log_restart "remote worker launch failed label=$request_label"
                return 1
            fi
            ;;
        *)
            echo "❌ 当前平台不支持安全远程重启"
            log_restart "remote worker rejected unsupported platform=$(uname -s)"
            return 1
            ;;
    esac
    if [ -n "$worker_pid" ]; then
        disown "$worker_pid" 2>/dev/null || true
    fi
    
    echo "✅ 远程重启已触发"
    echo "   服务将在当前任务安全结束后重新启动"
    echo "   查看日志: tail -f $LOG_FILE"
}

process_is_descendant_of() {
    local ancestor_pid="$1"
    local current_pid="$$"
    local parent_pid=""

    [[ "$ancestor_pid" =~ ^[0-9]+$ ]] || return 1
    while [[ "$current_pid" =~ ^[0-9]+$ ]] && [ "$current_pid" -gt 1 ]; do
        [ "$current_pid" = "$ancestor_pid" ] && return 0
        parent_pid=$(ps -p "$current_pid" -o ppid= 2>/dev/null | tr -d '[:space:]')
        [[ "$parent_pid" =~ ^[0-9]+$ ]] || return 1
        [ "$parent_pid" != "$current_pid" ] || return 1
        current_pid="$parent_pid"
    done
    return 1
}

restart_invoked_from_service_tree() {
    local service_pid=""

    for service_pid in $(get_running_pids); do
        if process_is_descendant_of "$service_pid"; then
            return 0
        fi
    done
    return 1
}

restart_service() {
    local stop_status=0

    if restart_invoked_from_service_tree; then
        echo "检测到 GhostAP 服务进程树内的同步重启请求，转交安全重启 worker..."
        log_restart "in-service restart delegated to remote worker"
        remote_restart
        return
    fi

    stop_service || stop_status=$?
    LOG_MODE="${GHOSTAP_LOG_MODE:-append}"
    if ! start_service; then
        return 1
    fi
    return "$stop_status"
}

bootstrap_environment() {
    ensure_uv_available || return 1
    prepare_python_dependencies || return 1

    if [ ! -f "$PROJECT_DIR/.env" ]; then
        if [ -f "$PROJECT_DIR/.env.example" ]; then
            cp "$PROJECT_DIR/.env.example" "$PROJECT_DIR/.env" || return 1
            chmod 600 "$PROJECT_DIR/.env" || return 1
            echo "✅ 已生成配置文件: $PROJECT_DIR/.env（权限 0600）"
        elif [ -x "$PROJECT_DIR/.venv/bin/ghostap" ]; then
            "$PROJECT_DIR/.venv/bin/ghostap" init --dir "$PROJECT_DIR" || return 1
        fi
    else
        echo "ℹ️  保留已有配置文件: $PROJECT_DIR/.env"
    fi

    echo ""
    echo "✅ GhostAP 运行环境准备完成"
    echo "下一步:"
    echo "  1. 编辑 $PROJECT_DIR/.env，填入 APP_ID 和 APP_SECRET"
    echo "  2. 运行 ./restart.sh start 启动服务（或运行 uv run ghostap --validate 校验配置）"
    echo "  3. 在飞书私聊 Bot 发送 /setadmin 绑定首位管理员"
    return 0
}

if [ "${GHOSTAP_RESTART_LIBRARY_ONLY:-0}" = "1" ]; then
    return 0 2>/dev/null || exit 0
fi

case "${1:-restart}" in
    start)
        start_service
        ;;
    stop)
        stop_service
        ;;
    restart)
        restart_service
        ;;
    remote-restart|rr)
        remote_restart
        ;;
    status)
        show_status
        ;;
    install|bootstrap)
        bootstrap_environment
        ;;
    *)
        echo "用法: $0 {start|stop|restart|remote-restart|status|install}"
        echo "  start          - 启动服务"
        echo "  stop           - 停止服务"
        echo "  restart        - 本地重启（停止后立即启动）"
        echo "  remote-restart - 远程重启（适用于通过机器人执行）"
        echo "  status         - 查看服务状态"
        echo "  install        - 初始化环境（安装 uv、同步依赖并初始化 .env，别名 bootstrap）"
        exit 1
        ;;
esac
