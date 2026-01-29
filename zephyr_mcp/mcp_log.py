import os
from pathlib import Path
from typing import Callable


def read_log_tail(log_path: Path, max_bytes: int, missing_message: str) -> str:
    if not log_path.exists():
        return missing_message

    if max_bytes <= 0:
        return "Log output is empty."
    try:
        size = log_path.stat().st_size
    except Exception:
        size = 0
    truncated = size > max_bytes
    try:
        with log_path.open("rb") as handle:
            if truncated:
                handle.seek(-max_bytes, os.SEEK_END)
            data = handle.read()
    except Exception:
        data = b""
    if not data:
        return "Log output is empty."

    text = data.decode("utf-8", errors="replace")
    if truncated:
        return (
            "Log output (truncated to last "
            f"{max_bytes} bytes):\n{text}"
        )
    return f"Log output:\n{text}"


def read_log_since(
    log_path: Path,
    state: dict,
    offset_key: str,
    save_state: Callable[[dict], None],
    max_bytes: int,
    missing_message: str,
) -> str:
    if not log_path.exists():
        return missing_message

    if max_bytes <= 0:
        return "Log output is empty."

    try:
        size = log_path.stat().st_size
    except Exception:
        size = 0

    try:
        offset = int(state.get(offset_key, 0) or 0)
    except Exception:
        offset = 0
    if offset < 0 or size < offset:
        offset = 0

    read_len = size - offset
    if read_len <= 0:
        state[offset_key] = size
        save_state(state)
        return "No new log output."

    truncated = False
    if read_len > max_bytes:
        offset = size - max_bytes
        read_len = max_bytes
        truncated = True

    try:
        with log_path.open("rb") as handle:
            handle.seek(offset, os.SEEK_SET)
            data = handle.read(read_len)
    except Exception:
        data = b""

    state[offset_key] = size
    save_state(state)

    if not data:
        return "No new log output."

    text = data.decode("utf-8", errors="replace")
    if truncated:
        return (
            "Log output since last read (truncated to last "
            f"{max_bytes} bytes):\n{text}"
        )
    return f"Log output since last read:\n{text}"
