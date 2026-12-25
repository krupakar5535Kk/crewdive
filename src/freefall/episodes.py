"""Phase 1 redacted local episode flywheel for CrewDive.

Appends one compact metadata-only JSONL line per turn to
`~/.freefall/episodes/YYYY-MM-DD.jsonl` (directory `0o700`, file `0o600`).
Never stores raw spoken text, typed text, clipboard bytes, OCR text,
API keys, or personal paths/handles.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
from pathlib import Path
from typing import Any

DEFAULT_EPISODES_DIR = Path.home() / ".freefall" / "episodes"
_DATE_FILE_RX = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")
_SAFE_TOKEN_RX = re.compile(r"[^a-zA-Z0-9_.:-]+")


def _safe_token(value: str | None, default: str = "none", limit: int = 48) -> str:
    if not isinstance(value, str):
        return default
    cleaned = _SAFE_TOKEN_RX.sub("_", value.strip()).strip("_")
    if not cleaned:
        return default
    return cleaned[:limit]


def _safe_app(app: str | None) -> str:
    if not isinstance(app, str) or not app.strip():
        return "unknown"
    # Keep only the short display basename, never a filesystem path.
    name = app.strip().replace("\\", "/").rsplit("/", 1)[-1]
    if name.lower().endswith(".app"):
        name = name[:-4]
    return re.sub(r"[^a-zA-Z0-9 ._-]+", "", name).strip()[:48] or "unknown"


def _ensure_private_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass


def _append_private_line(path: Path, line: str) -> None:
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, (line + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    if os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def record_episode(
    *,
    turn_id: int,
    winner: str,
    route: str = "",
    app: str | None = None,
    intent_class: str = "none",
    t1_ms: int = 0,
    t2_ms: int = 0,
    t3_ms: int = 0,
    total_ms: int = 0,
    ax_ms: int = 0,
    ocr_ms: int = 0,
    gate_ms: int = 0,
    inject_ms: int = 0,
    focus_state: str = "none",
    type_mode: str = "none",
    verified: str = "none",
    ok: bool = True,
    error_code: str = "none",
    is_negative_feedback: bool = False,
    chars: int = 0,
    episodes_dir: Path | str | None = None,
    ts: str | None = None,
) -> bool:
    """Append one redacted turn record. Returns False cleanly on any I/O error."""
    if episodes_dir is None and (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("FREEFALL_DIAG") == "1"):
        return False
    try:
        base_dir = Path(episodes_dir) if episodes_dir is not None else DEFAULT_EPISODES_DIR
        _ensure_private_dir(base_dir)
        now = _dt.datetime.now(_dt.timezone.utc)
        stamp = ts or now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        day_file = base_dir / f"{now.strftime('%Y-%m-%d')}.jsonl"
        row: dict[str, Any] = {
            "ts": stamp,
            "turn_id": max(0, int(turn_id)),
            "app": _safe_app(app),
            "intent_class": _safe_token(intent_class),
            "winner": _safe_token(winner),
            "route": _safe_token(route or winner),
            "t1_ms": max(0, int(t1_ms)),
            "t2_ms": max(0, int(t2_ms)),
            "t3_ms": max(0, int(t3_ms)),
            "total_ms": max(0, int(total_ms)),
            "ax_ms": max(0, int(ax_ms)),
            "ocr_ms": max(0, int(ocr_ms)),
            "gate_ms": max(0, int(gate_ms)),
            "inject_ms": max(0, int(inject_ms)),
            "focus_state": _safe_token(focus_state),
            "type_mode": _safe_token(type_mode),
            "verified": _safe_token(verified),
            "ok": bool(ok),
            "error_code": _safe_token(error_code),
            "is_negative_feedback": bool(is_negative_feedback),
            "chars": max(0, int(chars)),
        }
        _append_private_line(day_file, json.dumps(row, separators=(",", ":"), sort_keys=False))
        return True
    except OSError:
        return False


def _iter_episode_files(path_or_dir: Path) -> list[Path]:
    if not path_or_dir.exists():
        return []
    if path_or_dir.is_file():
        return [path_or_dir]
    return sorted(p for p in path_or_dir.iterdir() if p.is_file() and _DATE_FILE_RX.match(p.name))


def _percentile(sorted_vals: list[int], q: float) -> int:
    if not sorted_vals:
        return 0
    idx = min(len(sorted_vals) - 1, max(0, round((len(sorted_vals) - 1) * q)))
    return int(sorted_vals[idx])


def summarize_episodes(path_or_dir: Path | str | None = None) -> dict[str, Any]:
    """Read local episode JSONL file(s) and return aggregate latency and routing stats."""
    base = Path(path_or_dir) if path_or_dir is not None else DEFAULT_EPISODES_DIR
    total = 0
    ok_count = 0
    tier1_count = 0
    totals_ms: list[int] = []
    try:
        files = _iter_episode_files(base)
        for fp in files:
            with fp.open("r", encoding="utf-8") as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    total += 1
                    if row.get("ok") is True:
                        ok_count += 1
                    winner = str(row.get("winner") or "")
                    if winner.startswith("tier1") or winner in (
                        "shortcut",
                        "menu",
                        "window",
                        "file",
                        "ax_click",
                        "ocr",
                    ):
                        tier1_count += 1
                    ms = row.get("total_ms")
                    if isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms >= 0:
                        totals_ms.append(int(ms))
    except OSError:
        return {
            "episodes_total": 0,
            "ok_rate": 0.0,
            "p50_ms": 0,
            "p95_ms": 0,
            "tier1_share": 0.0,
        }
    totals_ms.sort()
    return {
        "episodes_total": total,
        "ok_rate": round(ok_count / total, 3) if total else 0.0,
        "p50_ms": _percentile(totals_ms, 0.50),
        "p95_ms": _percentile(totals_ms, 0.95),
        "tier1_share": round(tier1_count / total, 3) if total else 0.0,
    }
