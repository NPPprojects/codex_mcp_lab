import json
import os
import shlex
import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
import fcntl

from mcp.server.fastmcp import FastMCP
import config_mcp as cfg
from mcp_log import read_log_since, read_log_tail

mcp = FastMCP("zephyr_mcp")

cfg.MCP_BASE_DIR.mkdir(parents=True, exist_ok=True)


@mcp.tool()
async def hello(name: str) -> str:
    """
    Return a friendly greeting.
    """
    return f"Hello, {name}! MCP is working."


def _is_pid_running(pid: int) -> bool:
    # On Linux, treat zombie processes as not running to avoid stale sessions.
    stat_path = Path(cfg.PROC_STAT_TEMPLATE.format(pid=pid))
    try:
        stat = stat_path.read_text(encoding="utf-8", errors="replace")
        end = stat.rfind(") ")
        if end != -1:
            state = stat[end + 2 :].split(" ", 1)[0]
            if state == "Z":
                return False
    except FileNotFoundError:
        return False
    except Exception:
        # Fall back to os.kill checks below.
        pass

    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@contextmanager
def _state_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic_write(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(contents, encoding="utf-8")
    tmp_path.replace(path)


def _load_state_unlocked(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _save_state_unlocked(path: Path, state: dict) -> None:
    _atomic_write(path, json.dumps(state))


def _load_state() -> dict | None:
    with _state_lock(cfg.STATE_LOCK_PATH):
        return _load_state_unlocked(cfg.STATE_PATH)


def _save_state(state: dict) -> None:
    with _state_lock(cfg.STATE_LOCK_PATH):
        _save_state_unlocked(cfg.STATE_PATH, state)


def _load_west_state() -> dict | None:
    with _state_lock(cfg.WEST_STATE_LOCK_PATH):
        return _load_state_unlocked(cfg.WEST_STATE_PATH)


def _save_west_state(state: dict) -> None:
    with _state_lock(cfg.WEST_STATE_LOCK_PATH):
        _save_state_unlocked(cfg.WEST_STATE_PATH, state)


def _with_state_lock(lock_path: Path, fn):
    with _state_lock(lock_path):
        return fn()


def _write_launch_script(
    alacritty_path: str,
    script_path: str,
    picocom_path: str,
) -> None:
    picocom_cmd = (
        f"{shlex.quote(picocom_path)} -b 115200 {shlex.quote(cfg.PICOCOM_DEVICE_PATH)}"
    )
    inner_cmd = (
        f"{shlex.quote(script_path)} -q -f {shlex.quote(str(cfg.LOG_PATH))} "
        f"-c {shlex.quote(picocom_cmd)}"
    )
    script = (
        "#!/bin/sh\n"
        f"{shlex.quote(alacritty_path)} -e bash -lc {shlex.quote(inner_cmd)} &\n"
        f"echo $! > {shlex.quote(str(cfg.PID_PATH))}\n"
    )
    cfg.LAUNCH_SCRIPT_PATH.write_text(script, encoding="utf-8")
    cfg.LAUNCH_SCRIPT_PATH.chmod(0o755)


def _write_run_script(path: Path, lines: list[str]) -> None:
    script = "#!/bin/sh\n" + "\n".join(lines) + "\n"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def _timestamp_suffix() -> str:
    now = time.time()
    return time.strftime("%Y%m%d-%H%M%S") + f"-{int(now * 1000) % 1000:03d}"


def _prepare_west_log(prefix: str) -> Path:
    cfg.WEST_LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = cfg.WEST_LOG_DIR / f"{prefix}-{_timestamp_suffix()}.log"
    log_path.write_text("", encoding="utf-8")
    latest_path = cfg.WEST_LOG_DIR / f"{prefix}-latest.log"
    try:
        latest_path.unlink(missing_ok=True)
        latest_path.symlink_to(log_path)
    except Exception:
        pass
    return log_path


def _write_west_launch_script(
    launch_path: Path,
    log_path: Path,
    pid_path: Path,
    run_script_path: Path,
    alacritty_path: str,
    script_path: str,
) -> None:
    script_cmd = (
        f"{shlex.quote(script_path)} -q -f {shlex.quote(str(log_path))} "
        f"-c {shlex.quote(f'{cfg.SHELL_PATH} {run_script_path}')}"
    )
    launch_script = (
        "#!/bin/sh\n"
        f"{shlex.quote(alacritty_path)} -e bash -lc {shlex.quote(script_cmd)} &\n"
        f"echo $! > {shlex.quote(str(pid_path))}\n"
    )
    launch_path.write_text(launch_script, encoding="utf-8")
    launch_path.chmod(0o755)


def _read_exit_code(path: Path) -> int | None:
    if not path.exists():
        return None
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _ensure_zephyr_paths() -> str | None:
    if not cfg.ZEPHYR_PROJECT_PATH.exists():
        return f"Zephyr project path not found: {cfg.ZEPHYR_PROJECT_PATH}"
    if not cfg.ZEPHYR_VENV_ACTIVATE.exists():
        return f"Zephyr venv activation script not found: {cfg.ZEPHYR_VENV_ACTIVATE}"
    if not cfg.ZEPHYR_WEST_BIN.exists():
        return f"west not found in venv: {cfg.ZEPHYR_WEST_BIN}"
    if not cfg.ZEPHYR_APP_PATH.exists():
        return f"Firmware app path not found: {cfg.ZEPHYR_APP_PATH}"
    return None


def _missing_binaries() -> list[str]:
    missing = []
    for name in cfg.REQUIRED_BINARIES:
        if shutil.which(name) is None:
            missing.append(name)
    return missing


def _hypr_env_paths() -> list[Path]:
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "~/.config")
    return [
        Path(xdg_config).expanduser() / "hypr/mcp-env",
        Path("~/HyprlandConfig/hypr/mcp-env").expanduser(),
    ]


def _read_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return {}
    values: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            tokens = shlex.split(line, posix=True)
        except Exception:
            tokens = []
        if not tokens:
            continue
        if tokens[0] == "export":
            tokens = tokens[1:]
        for token in tokens:
            if "=" not in token:
                continue
            key, value = token.split("=", 1)
            if key:
                values[key] = value
    return values


def _ensure_hyprland_env() -> None:
    required = ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "XDG_RUNTIME_DIR")
    for path in _hypr_env_paths():
        values = _read_env_file(path)
        if values:
            for key in required:
                if key in values:
                    os.environ[key] = values[key]
            return


def _hyprland_env_hint() -> str:
    _ensure_hyprland_env()
    hints = []
    for key in ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "XDG_RUNTIME_DIR"):
        if not os.environ.get(key):
            hints.append(f"{key} not set")
    if not hints:
        return ""
    locations = ", ".join(str(path) for path in _hypr_env_paths())
    return "Environment hints: " + ", ".join(hints) + f". Checked: {locations}."


def _missing_west_binaries() -> list[str]:
    missing = []
    for name in ("hyprctl", "alacritty", "script"):
        if shutil.which(name) is None:
            missing.append(name)
    return missing


def _refresh_picocom_state(state: dict) -> dict:
    pid = state.get("pid")
    if pid and _is_pid_running(pid):
        state["status"] = "running"
    elif pid:
        state["status"] = "stopped"
        state["pid"] = None
    return state


def _refresh_west_build_state(state: dict) -> dict:
    exit_code = _read_exit_code(cfg.WEST_BUILD_EXIT_PATH)
    if exit_code is not None:
        state["last_build_exit_code"] = exit_code
        state["build_status"] = "succeeded" if exit_code == 0 else "failed"
        try:
            state["build_completed_at"] = int(cfg.WEST_BUILD_EXIT_PATH.stat().st_mtime)
        except Exception:
            pass
    else:
        pid = state.get("build_pid")
        if pid and _is_pid_running(pid):
            state["build_status"] = "running"
        elif state.get("build_status") in ("running", "starting"):
            state["build_status"] = "unknown"
    return state


def _refresh_west_flash_state(state: dict) -> dict:
    exit_code = _read_exit_code(cfg.WEST_FLASH_EXIT_PATH)
    if exit_code is not None:
        state["last_flash_exit_code"] = exit_code
        state["flash_status"] = "succeeded" if exit_code == 0 else "failed"
        try:
            state["flash_completed_at"] = int(cfg.WEST_FLASH_EXIT_PATH.stat().st_mtime)
        except Exception:
            pass
    else:
        pid = state.get("flash_pid")
        if pid and _is_pid_running(pid):
            state["flash_status"] = "running"
        elif state.get("flash_status") in ("running", "starting"):
            state["flash_status"] = "unknown"
    return state


@mcp.tool()
async def open_picocom_in_alacritty() -> str:
    """
    Open a new Alacritty instance running picocom at 115200 on /dev/ttyUSB0.
    """
    _ensure_hyprland_env()
    state = _load_state()
    if state:
        state = _refresh_picocom_state(state)
        _save_state(state)
    if state and "pid" in state and state["pid"] and _is_pid_running(state["pid"]):
        return (
            f"Picocom appears to already be running in Alacritty (pid {state['pid']})."
        )

    missing = _missing_binaries()
    if missing:
        return "Missing required binaries on PATH: " + ", ".join(missing) + "."

    cfg.LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Ensure the log file exists and starts fresh for this session.
    cfg.LOG_PATH.write_text("", encoding="utf-8")
    _write_launch_script(
        shutil.which("alacritty") or "alacritty",
        shutil.which("script") or "script",
        shutil.which("picocom") or "picocom",
    )
    try:
        cfg.PID_PATH.unlink(missing_ok=True)
    except Exception:
        pass
    try:
        result = subprocess.run(
            ["hyprctl", "dispatch", "exec", str(cfg.LAUNCH_SCRIPT_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception as exc:
        hint = _hyprland_env_hint()
        return f"Failed to launch Alacritty/picocom via Hyprland: {exc}. {hint}".strip()
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        hint = _hyprland_env_hint()
        msg = "Failed to launch Alacritty/picocom via Hyprland"
        if detail:
            msg += f": {detail}"
        if hint:
            msg += f" {hint}"
        return msg

    pid = None
    for _ in range(10):
        if cfg.PID_PATH.exists():
            try:
                pid = int(cfg.PID_PATH.read_text(encoding="utf-8").strip())
            except Exception:
                pid = None
            break
        time.sleep(0.05)

    _save_state(
        {
            "pid": pid,
            "log_path": str(cfg.LOG_PATH),
            "started_at": int(time.time()),
            "log_offset": 0,
            "status": "running" if pid and _is_pid_running(pid) else "unknown",
        }
    )
    if pid and _is_pid_running(pid):
        return f"Started Alacritty picocom session (pid {pid})."
    hint = _hyprland_env_hint()
    return "Launched but no running picocom PID detected. " + hint


@mcp.tool()
async def get_picocom_log(max_bytes: int = cfg.DEFAULT_LOG_MAX_BYTES) -> str:
    """
    Return the log output from the last picocom session, up to max_bytes.
    """
    state = _load_state()
    if state:
        state = _refresh_picocom_state(state)
        _save_state(state)
    log_path = (
        Path(state["log_path"]) if state and "log_path" in state else cfg.LOG_PATH
    )

    return read_log_tail(log_path, max_bytes, "No picocom log file found.")


@mcp.tool()
async def get_picocom_log_since_last_read(
    max_bytes: int = cfg.DEFAULT_LOG_MAX_BYTES,
) -> str:
    """
    Return log output since last call to this function, up to max_bytes.
    """

    def _read_and_update():
        state = _load_state_unlocked(cfg.STATE_PATH) or {}
        if state:
            state = _refresh_picocom_state(state)
        log_path = Path(state["log_path"]) if "log_path" in state else cfg.LOG_PATH
        return read_log_since(
            log_path,
            state,
            "log_offset",
            lambda updated: _save_state_unlocked(cfg.STATE_PATH, updated),
            max_bytes,
            "No picocom log file found.",
        )

    return _with_state_lock(cfg.STATE_LOCK_PATH, _read_and_update)


@mcp.tool()
async def west_build_jf_firmware() -> str:
    """
    Launch west build in a new Alacritty terminal.
    """
    _ensure_hyprland_env()
    state = _load_west_state() or {}
    state = _refresh_west_build_state(state)
    _save_west_state(state)
    exit_code = _read_exit_code(cfg.WEST_BUILD_EXIT_PATH)
    if (
        state.get("build_pid")
        and _is_pid_running(state["build_pid"])
        and exit_code is None
    ):
        return f"west build already running (pid {state['build_pid']})."

    missing = _missing_west_binaries()
    if missing:
        return "Missing required binaries on PATH: " + ", ".join(missing) + "."

    path_error = _ensure_zephyr_paths()
    if path_error:
        return path_error

    log_path = _prepare_west_log("west-build")
    try:
        cfg.WEST_BUILD_EXIT_PATH.unlink(missing_ok=True)
    except Exception:
        pass
    try:
        cfg.WEST_BUILD_PID_PATH.unlink(missing_ok=True)
    except Exception:
        pass

    west_cmd = (
        f"{shlex.quote(str(cfg.ZEPHYR_WEST_BIN))} build --pristine --sysbuild "
        f"-b {shlex.quote(cfg.WEST_BOARD)} {shlex.quote(str(cfg.ZEPHYR_APP_PATH))} "
        f"-DEXTRA_CONF_FILE={shlex.quote(cfg.WEST_EXTRA_CONF)}"
    )
    build_lines = [
        f". {shlex.quote(str(cfg.ZEPHYR_VENV_ACTIVATE))}",
        f"cd {shlex.quote(str(cfg.ZEPHYR_PROJECT_PATH))} || exit 1",
        west_cmd,
        "code=$?",
        f"echo $code > {shlex.quote(str(cfg.WEST_BUILD_EXIT_PATH))}",
        'printf "\\nwest build exited with code %s\\n" "$code"',
    ]
    if cfg.WEST_BUILD_TERMINAL_PERSIST:
        build_lines.extend(
            [
                'printf "Press Enter to close..."',
                "read -r _",
            ]
        )
    build_lines.append("exit $code")
    _write_run_script(cfg.WEST_BUILD_RUN_SCRIPT_PATH, build_lines)
    _write_west_launch_script(
        cfg.WEST_BUILD_LAUNCH_SCRIPT_PATH,
        log_path,
        cfg.WEST_BUILD_PID_PATH,
        cfg.WEST_BUILD_RUN_SCRIPT_PATH,
        shutil.which("alacritty") or "alacritty",
        shutil.which("script") or "script",
    )
    try:
        result = subprocess.run(
            ["hyprctl", "dispatch", "exec", str(cfg.WEST_BUILD_LAUNCH_SCRIPT_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception as exc:
        hint = _hyprland_env_hint()
        return f"Failed to launch west build via Hyprland: {exc}. {hint}".strip()
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        hint = _hyprland_env_hint()
        msg = "Failed to launch west build via Hyprland"
        if detail:
            msg += f": {detail}"
        if hint:
            msg += f" {hint}"
        return msg

    pid = None
    for _ in range(10):
        if cfg.WEST_BUILD_PID_PATH.exists():
            try:
                pid = int(cfg.WEST_BUILD_PID_PATH.read_text(encoding="utf-8").strip())
            except Exception:
                pid = None
            break
        time.sleep(0.05)

    _save_west_state(
        {
            "build_pid": pid,
            "build_log_path": str(log_path),
            "build_exit_path": str(cfg.WEST_BUILD_EXIT_PATH),
            "build_started_at": int(time.time()),
            "build_completed_at": None,
            "build_log_offset": 0,
            "last_build_exit_code": None,
            "build_status": "running"
            if pid and _is_pid_running(pid)
            else "launch_failed",
        }
    )
    if pid and _is_pid_running(pid):
        return f"Started west build session (pid {pid})."
    hint = _hyprland_env_hint()
    return "Launched but no running west build PID detected. " + hint


@mcp.tool()
async def get_west_build_log(max_bytes: int = cfg.DEFAULT_LOG_MAX_BYTES) -> str:
    """
    Return the log output from the last west build session, up to max_bytes.
    """
    state = _load_west_state() or {}
    state = _refresh_west_build_state(state)
    _save_west_state(state)
    log_path = (
        Path(state["build_log_path"])
        if "build_log_path" in state
        else cfg.WEST_BUILD_LATEST_PATH
    )

    return read_log_tail(log_path, max_bytes, "No west build log file found.")


@mcp.tool()
async def get_west_build_log_since_last_read(
    max_bytes: int = cfg.DEFAULT_LOG_MAX_BYTES,
) -> str:
    """
    Return west build log output since last call to this function, up to max_bytes.
    """

    def _read_and_update():
        state = _load_state_unlocked(cfg.WEST_STATE_PATH) or {}
        if state:
            state = _refresh_west_build_state(state)
        log_path = (
            Path(state["build_log_path"])
            if "build_log_path" in state
            else cfg.WEST_BUILD_LATEST_PATH
        )
        return read_log_since(
            log_path,
            state,
            "build_log_offset",
            lambda updated: _save_state_unlocked(cfg.WEST_STATE_PATH, updated),
            max_bytes,
            "No west build log file found.",
        )

    return _with_state_lock(cfg.WEST_STATE_LOCK_PATH, _read_and_update)


@mcp.tool()
async def west_flash_last_build() -> str:
    """
    Launch west flash in a new Alacritty terminal if the last build succeeded.
    """
    _ensure_hyprland_env()
    state = _load_west_state() or {}
    state = _refresh_west_build_state(state)
    state = _refresh_west_flash_state(state)
    _save_west_state(state)
    exit_code = state.get("last_build_exit_code")
    if exit_code is None:
        exit_code = _read_exit_code(cfg.WEST_BUILD_EXIT_PATH)
    if exit_code is None:
        return "No completed west build status found. Run west build first."
    if exit_code != 0:
        return f"Last west build failed (exit code {exit_code}). Not flashing."

    if state.get("flash_pid") and _is_pid_running(state["flash_pid"]):
        return f"west flash already running (pid {state['flash_pid']})."

    missing = _missing_west_binaries()
    if missing:
        return "Missing required binaries on PATH: " + ", ".join(missing) + "."

    path_error = _ensure_zephyr_paths()
    if path_error:
        return path_error

    log_path = _prepare_west_log("west-flash")
    try:
        cfg.WEST_FLASH_EXIT_PATH.unlink(missing_ok=True)
    except Exception:
        pass
    try:
        cfg.WEST_FLASH_PID_PATH.unlink(missing_ok=True)
    except Exception:
        pass

    flash_lines = [
        f". {shlex.quote(str(cfg.ZEPHYR_VENV_ACTIVATE))}",
        f"cd {shlex.quote(str(cfg.ZEPHYR_PROJECT_PATH))} || exit 1",
        f"{shlex.quote(str(cfg.ZEPHYR_WEST_BIN))} flash",
        "code=$?",
        f"echo $code > {shlex.quote(str(cfg.WEST_FLASH_EXIT_PATH))}",
        'printf "\\nwest flash exited with code %s\\n" "$code"',
    ]
    if cfg.WEST_FLASH_TERMINAL_PERSIST:
        flash_lines.extend(
            [
                'printf "Press Enter to close..."',
                "read -r _",
            ]
        )
    flash_lines.append("exit $code")
    _write_run_script(cfg.WEST_FLASH_RUN_SCRIPT_PATH, flash_lines)
    _write_west_launch_script(
        cfg.WEST_FLASH_LAUNCH_SCRIPT_PATH,
        log_path,
        cfg.WEST_FLASH_PID_PATH,
        cfg.WEST_FLASH_RUN_SCRIPT_PATH,
        shutil.which("alacritty") or "alacritty",
        shutil.which("script") or "script",
    )
    try:
        result = subprocess.run(
            ["hyprctl", "dispatch", "exec", str(cfg.WEST_FLASH_LAUNCH_SCRIPT_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception as exc:
        hint = _hyprland_env_hint()
        return f"Failed to launch west flash via Hyprland: {exc}. {hint}".strip()
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        hint = _hyprland_env_hint()
        msg = "Failed to launch west flash via Hyprland"
        if detail:
            msg += f": {detail}"
        if hint:
            msg += f" {hint}"
        return msg

    pid = None
    for _ in range(10):
        if cfg.WEST_FLASH_PID_PATH.exists():
            try:
                pid = int(cfg.WEST_FLASH_PID_PATH.read_text(encoding="utf-8").strip())
            except Exception:
                pid = None
            break
        time.sleep(0.05)

    state.update(
        {
            "flash_pid": pid,
            "flash_log_path": str(log_path),
            "flash_exit_path": str(cfg.WEST_FLASH_EXIT_PATH),
            "flash_started_at": int(time.time()),
            "flash_completed_at": None,
            "flash_log_offset": 0,
            "last_build_exit_code": exit_code,
            "flash_status": "running"
            if pid and _is_pid_running(pid)
            else "launch_failed",
            "last_flash_exit_code": None,
        }
    )
    _save_west_state(state)
    if pid and _is_pid_running(pid):
        return f"Started west flash session (pid {pid})."
    hint = _hyprland_env_hint()
    return "Launched but no running west flash PID detected. " + hint


@mcp.tool()
async def get_west_flash_log(max_bytes: int = cfg.DEFAULT_LOG_MAX_BYTES) -> str:
    """
    Return the log output from the last west flash session, up to max_bytes.
    """
    state = _load_west_state() or {}
    state = _refresh_west_flash_state(state)
    _save_west_state(state)
    log_path = (
        Path(state["flash_log_path"])
        if "flash_log_path" in state
        else cfg.WEST_FLASH_LATEST_PATH
    )

    return read_log_tail(log_path, max_bytes, "No west flash log file found.")


@mcp.tool()
async def get_west_flash_log_since_last_read(
    max_bytes: int = cfg.DEFAULT_LOG_MAX_BYTES,
) -> str:
    """
    Return west flash log output since last call to this function, up to max_bytes.
    """

    def _read_and_update():
        state = _load_state_unlocked(cfg.WEST_STATE_PATH) or {}
        if state:
            state = _refresh_west_flash_state(state)
        log_path = (
            Path(state["flash_log_path"])
            if "flash_log_path" in state
            else cfg.WEST_FLASH_LATEST_PATH
        )
        return read_log_since(
            log_path,
            state,
            "flash_log_offset",
            lambda updated: _save_state_unlocked(cfg.WEST_STATE_PATH, updated),
            max_bytes,
            "No west flash log file found.",
        )

    return _with_state_lock(cfg.WEST_STATE_LOCK_PATH, _read_and_update)


@mcp.tool()
async def get_status() -> str:
    """
    Return a status snapshot for picocom, west build, and west flash.
    """

    def _refresh_picocom():
        state = _load_state_unlocked(cfg.STATE_PATH) or {}
        if state:
            state = _refresh_picocom_state(state)
            _save_state_unlocked(cfg.STATE_PATH, state)
        return state

    def _refresh_west():
        state = _load_state_unlocked(cfg.WEST_STATE_PATH) or {}
        if state:
            state = _refresh_west_build_state(state)
            state = _refresh_west_flash_state(state)
            _save_state_unlocked(cfg.WEST_STATE_PATH, state)
        return state

    picocom_state = _with_state_lock(cfg.STATE_LOCK_PATH, _refresh_picocom) or {}
    west_state = _with_state_lock(cfg.WEST_STATE_LOCK_PATH, _refresh_west) or {}

    snapshot = {
        "picocom": {
            "status": picocom_state.get("status", "unknown"),
            "pid": picocom_state.get("pid"),
            "started_at": picocom_state.get("started_at"),
            "log_path": picocom_state.get("log_path"),
        },
        "west_build": {
            "status": west_state.get("build_status", "unknown"),
            "pid": west_state.get("build_pid"),
            "started_at": west_state.get("build_started_at"),
            "completed_at": west_state.get("build_completed_at"),
            "exit_code": west_state.get("last_build_exit_code"),
            "log_path": west_state.get("build_log_path"),
        },
        "west_flash": {
            "status": west_state.get("flash_status", "unknown"),
            "pid": west_state.get("flash_pid"),
            "started_at": west_state.get("flash_started_at"),
            "completed_at": west_state.get("flash_completed_at"),
            "exit_code": west_state.get("last_flash_exit_code"),
            "log_path": west_state.get("flash_log_path"),
        },
    }
    return "Status snapshot:\n" + json.dumps(snapshot, indent=2)


if __name__ == "__main__":
    mcp.run()
