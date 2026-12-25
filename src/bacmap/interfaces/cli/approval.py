"""Typed approval snapshots and signatures shared by CLI and TUI (ADR-07).

A human approval must bind to the exact object being approved.  The helpers
here load a canonical task snapshot (task row + persisted params + gate result
when available), hash it, and render a human-readable summary (task type,
sample/run details, gate verdict).  Signatures embed the task id, object hash,
approver and UTC timestamp rather than being an arbitrary bare username.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli.terminal import sanitize_terminal_text


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        loaded = json.loads(raw)
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _load_task_row(home: Path, task_id: str) -> dict[str, Any] | None:
    db = home / "tasks.sqlite"
    if not db.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT task_id, task_type, state, submitted_by, current_step, message,"
                " params_json FROM tasks WHERE task_id = ?",
                (str(task_id),),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return dict(row) if row is not None else None


def _workflow_result(engine: Any, task_id: str) -> dict[str, Any] | None:
    getter = getattr(engine, "workflow_result", None)
    if not callable(getter):
        return None
    try:
        from bacmap.tasks.spec import TaskId

        result = getter(TaskId(str(task_id)))
    except Exception:
        return None
    return result if isinstance(result, dict) else None


def load_task_snapshot(
    engine: Any,
    task_id: str,
    *,
    fallback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Load the canonical approval object snapshot for ``task_id``.

    Reads the persisted task row (including params) when available, using the
    engine's ``get_task``/provided fallback only for lightweight test doubles
    without a database.
    """
    base: dict[str, Any] = dict(fallback or {})
    home_raw = getattr(engine, "home", None)
    row: dict[str, Any] | None = None
    if home_raw is not None:
        try:
            row = _load_task_row(Path(home_raw), str(task_id))
        except (OSError, TypeError, ValueError):
            row = None
    if row is None:
        getter = getattr(engine, "get_task", None)
        if callable(getter):
            try:
                fetched = getter(task_id)
            except Exception:
                fetched = None
            if isinstance(fetched, dict):
                row = fetched
    if row is not None:
        base.update(row)

    params = _parse_json_dict(base.get("params_json"))
    if not params and isinstance(base.get("params"), dict):
        params = dict(base["params"])

    gate_result = _workflow_result(engine, str(task_id))
    snapshot: dict[str, Any] = {
        "task_id": str(base.get("task_id") or task_id),
        "task_type": str(base.get("task_type") or base.get("type") or ""),
        "state": str(base.get("state") or ""),
        "current_step": str(base.get("current_step") or base.get("step") or ""),
        "submitted_by": str(base.get("submitted_by") or ""),
        "message": str(base.get("message") or ""),
        "params": params,
    }
    if gate_result is not None:
        snapshot["gate_result"] = gate_result
    return snapshot


def task_object_hash(snapshot: dict[str, Any]) -> str:
    """Stable SHA-256 over the canonical approval snapshot."""
    canonical = json.dumps(
        snapshot, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def make_approval_signature(
    *,
    task_id: str,
    object_hash: str,
    approver: str,
    timestamp: datetime | str | None = None,
    note: str = "",
) -> str:
    """Structured signature binding task id, object hash, approver and timestamp."""
    if timestamp is None:
        at = datetime.now(UTC)
    elif isinstance(timestamp, datetime):
        at = timestamp
    else:
        stamp = str(timestamp)
        return _signature_text(task_id, object_hash, approver, stamp, note)
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    stamp = at.astimezone(UTC).isoformat()
    return _signature_text(task_id, object_hash, approver, stamp, note)


def _clean_sig_field(value: str) -> str:
    return sanitize_terminal_text(value, multiline=False).replace(";", ",").strip()


def _signature_text(
    task_id: str, object_hash: str, approver: str, stamp: str, note: str
) -> str:
    text = (
        f"bacmap-approval/v1;task_id={_clean_sig_field(task_id)};"
        f"object_sha256={_clean_sig_field(object_hash)};"
        f"approver={_clean_sig_field(approver)};at={_clean_sig_field(stamp)}"
    )
    clean_note = _clean_sig_field(note)
    if clean_note:
        text += f";note={clean_note}"
    return text


def _find_verdict(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("verdict", "gate_verdict"):
            raw = value.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        for nested in value.values():
            found = _find_verdict(nested)
            if found:
                return found
    return ""


def _collect_gate_entries(value: Any) -> list[str]:
    entries: list[str] = []
    if not isinstance(value, dict):
        return entries
    gates = value.get("gates")
    if isinstance(gates, dict):
        for name, gate in gates.items():
            verdict = _find_verdict(gate)
            if not verdict and isinstance(gate, str):
                verdict = gate
            entries.append(f"{name}={verdict or '?'}")
    gate = value.get("gate")
    if isinstance(gate, dict):
        verdict = _find_verdict(gate)
        entries.append(f"gate={verdict or '?'}")
    elif isinstance(gate, str) and gate.strip():
        entries.append(f"gate={gate.strip()}")
    if not entries:
        verdict = _find_verdict(value)
        if verdict:
            entries.append(verdict)
    return entries


def describe_task_snapshot(snapshot: dict[str, Any]) -> dict[str, str]:
    """Human-readable approval summary fields derived from a snapshot."""
    raw_params = snapshot.get("params")
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
    raw_scope = params.get("scope")
    scope: dict[str, Any] = raw_scope if isinstance(raw_scope, dict) else {}
    samples_raw = params.get("samples") or scope.get("strains")
    if isinstance(samples_raw, list):
        samples = ", ".join(str(item) for item in samples_raw)
    else:
        samples = str(samples_raw or "")
    if not samples:
        for key in ("fasta_dir", "fastq_dir"):
            if params.get(key):
                samples = f"{key}={params[key]}"
                break
    run_raw = params.get("run_ids") or params.get("run_id") or params.get("base_run_id")
    if isinstance(run_raw, list):
        run = ", ".join(str(item) for item in run_raw)
    else:
        run = str(run_raw or "")
    gate_result = snapshot.get("gate_result")
    message = str(snapshot.get("message") or "")
    gate_entries: list[str] = []
    for source in (gate_result, _parse_json_dict(message)):
        if isinstance(source, dict):
            for entry in _collect_gate_entries(source):
                if entry not in gate_entries:
                    gate_entries.append(entry)
        if not run and isinstance(source, dict):
            maybe_run = source.get("run_id") or source.get("run_ids")
            if isinstance(maybe_run, list):
                run = ", ".join(str(item) for item in maybe_run)
            elif maybe_run:
                run = str(maybe_run)
    detail = sanitize_terminal_text(message[:300], multiline=False)
    if not gate_entries and detail:
        gate_entries.append(detail[:120])
    return {
        "task_id": sanitize_terminal_text(snapshot.get("task_id") or "", multiline=False),
        "task_type": sanitize_terminal_text(
            snapshot.get("task_type") or "-", multiline=False
        ),
        "state": sanitize_terminal_text(snapshot.get("state") or "-", multiline=False),
        "current_step": sanitize_terminal_text(
            snapshot.get("current_step") or "-", multiline=False
        ),
        "samples": sanitize_terminal_text(samples or "-", multiline=False),
        "run": sanitize_terminal_text(run or "-", multiline=False),
        "gate_verdict": sanitize_terminal_text(
            "; ".join(gate_entries) or "-", multiline=False
        ),
        "gate_detail": detail,
        "object_sha256": task_object_hash(snapshot),
    }


def approval_summary_lines(snapshot: dict[str, Any], *, signature: str = "") -> list[str]:
    """Plain-text (unsanitized for markup) summary lines for CLI/TUI display."""
    info = describe_task_snapshot(snapshot)
    lines = [
        f"task_id={info['task_id']}  type={info['task_type']}  state={info['state']}"
        f"  step={info['current_step']}",
        f"samples={info['samples']}  run={info['run']}",
        f"gate verdict={info['gate_verdict']}",
    ]
    if info["gate_detail"]:
        lines.append(f"gate detail: {info['gate_detail']}")
    lines.append(f"object_sha256={info['object_sha256']}")
    if signature:
        lines.append(f"signature={signature}")
    return lines


__all__ = [
    "approval_summary_lines",
    "describe_task_snapshot",
    "load_task_snapshot",
    "make_approval_signature",
    "task_object_hash",
]
