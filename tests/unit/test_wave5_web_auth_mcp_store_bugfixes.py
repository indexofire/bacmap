"""Wave 5 Batch 5B regression tests: Web Auth, RBAC, MCP transport & Identity-Store."""

from __future__ import annotations

import io
import sqlite3
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bacmap.interfaces.mcp import confirm as mcp_confirm
from bacmap.interfaces.mcp.http import build_http_app
from bacmap.interfaces.mcp.profiles import resolve_profile
from bacmap.interfaces.mcp.server import build_server
from bacmap.interfaces.stats_summary import gather_stats
from bacmap.interfaces.web.app import create_app
from bacmap.interfaces.web.auth import LoginThrottle, verify_session
from bacmap.interfaces.web.sample_sheets import (
    build_template_xlsx,
    parse_sample_sheet_bytes,
)
from bacmap.store.catalog import owner_for_isolate, sample_owner
from bacmap.store.knowledge import KnowledgeStore
from bacmap.store.personal import create_personal
from bacmap.store.users import Role, UserService
from bacmap.tasks.engine.task_engine import DbosTaskEngine
from bacmap.tasks.events import EventLog, EventType
from bacmap.tools.spec import DataClass

# ---------------------------------------------------------------------------
# W5-S2-1 (P1): LoginThrottle FIFO eviction brute-force lockout bypass
# ---------------------------------------------------------------------------


def test_w5_s2_1_login_throttle_never_evicts_actively_blocked_keys() -> None:
    throttle = LoginThrottle(window_s=300.0, max_failures=3, max_keys=4)
    for _ in range(3):
        assert throttle.try_begin("admin|1.2.3.4") is True
    assert throttle.try_begin("admin|1.2.3.4") is False  # locked

    # Flooding dummy usernames must NEVER evict the actively locked key
    for i in range(10):
        throttle.try_begin(f"dummy{i}|1.2.3.4")
    assert throttle.try_begin("admin|1.2.3.4") is False

    # Even if all max_keys entries are locked, fail closed instead of evicting
    throttle2 = LoginThrottle(window_s=300.0, max_failures=2, max_keys=2)
    for key in ("u1|1.1.1.1", "u2|1.1.1.1"):
        assert throttle2.try_begin(key) is True
        assert throttle2.try_begin(key) is True
        assert throttle2.try_begin(key) is False
    assert throttle2.try_begin("u3|1.1.1.1") is False
    assert throttle2.try_begin("u1|1.1.1.1") is False


# ---------------------------------------------------------------------------
# W5-S2-2 (P1): Personal access-key rotation must revoke sessions/tokens &
# honor custom username
# ---------------------------------------------------------------------------


def test_w5_s2_2_personal_rotation_revokes_sessions_tokens_and_supports_custom_username(
    tmp_path: Path,
) -> None:
    create_personal(tmp_path)
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        owner = users.get_by_username("owner")
        assert owner is not None
        sess = users.create_session(owner.user_id)
        api_tok = users.create_api_token(owner.user_id, "cli")

    create_personal(tmp_path, rotate=True)
    with UserService(db) as users:
        assert users.resolve_session(sess) is None
        assert users.resolve_api_token(api_tok) is None

    # Custom username must create matching admin account in users table
    home2 = tmp_path / "custom"
    create_personal(home2, username="alice")
    with UserService(home2 / "data" / "bacmap.sqlite") as users:
        alice = users.get_by_username("alice")
        assert alice is not None
        assert alice.role is Role.ADMIN


# ---------------------------------------------------------------------------
# W5-S2-3 (P1): SQLite read-only URIs with `#` and `?` in $BACMAP_HOME
# ---------------------------------------------------------------------------


def test_w5_s2_3_sqlite_ro_uris_handle_hash_and_question_mark_in_home(
    tmp_path: Path,
) -> None:
    home = tmp_path / "bacmap#test?1"
    (home / "data").mkdir(parents=True)
    db = home / "data" / "bacmap.sqlite"
    with sqlite3.connect(db) as con:
        con.execute(
            "CREATE TABLE isolates (isolate_id TEXT PRIMARY KEY, specimen_id TEXT, owner_user_id TEXT)"
        )
        con.execute(
            "CREATE TABLE specimens (specimen_id TEXT PRIMARY KEY, owner_user_id TEXT)"
        )
        con.execute("CREATE TABLE lab_results (id INTEGER PRIMARY KEY, strain_id TEXT)")
        con.execute("INSERT INTO isolates VALUES ('S1', NULL, 'alice')")

    assert sample_owner(home, "S1") == "alice"
    assert owner_for_isolate(home, "S1") == "alice"
    stats = gather_stats(home)
    assert stats["strains"]["registered"] == 1
    assert not (tmp_path / "bacmap").exists()


# ---------------------------------------------------------------------------
# W5-S2-4 (P1): verify_session must not crash with TypeError on non-ASCII cookie
# ---------------------------------------------------------------------------


def test_w5_s2_4_verify_session_handles_non_ascii_signature_without_crashing() -> None:
    assert verify_session("test-secret", "abc.9999999999.\xe9") is False


# ---------------------------------------------------------------------------
# W5-S2-5 (P1): mcp/profiles.py _ai_max_ceiling must fail closed on invalid/bad TOML
# ---------------------------------------------------------------------------


def test_w5_s2_5_mcp_profiles_ai_max_ceiling_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        '[mcp]\nallow_local_trusted = true\n[llm.data_policy]\nai_max_data_class = ["D1"]\n',
        encoding="utf-8",
    )
    spec = resolve_profile("local-trusted", tmp_path, "stdio")
    assert spec.max_data_class == DataClass.D1

    # Corrupt TOML inside _ai_max_ceiling must also fail closed to D1
    from bacmap.interfaces.mcp.profiles import _ai_max_ceiling

    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text("[llm.data_policy\n<<<BROKEN>>>\n", encoding="utf-8")
    assert _ai_max_ceiling(bad_cfg) == DataClass.D1


# ---------------------------------------------------------------------------
# W5-S2-6 (P1): MCP confirmation dialog disables zenity Pango markup & kdialog opts
# ---------------------------------------------------------------------------


def test_w5_s2_6_mcp_dialog_command_prevents_markup_and_option_injection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mcp_confirm.shutil,
        "which",
        lambda name: "/usr/bin/zenity" if name == "zenity" else None,
    )
    zcmd = mcp_confirm._dialog_command("计划\n<span size='1'>hidden</span>")
    assert zcmd is not None
    assert "--no-markup" in zcmd

    monkeypatch.setattr(
        mcp_confirm.shutil,
        "which",
        lambda name: "/usr/bin/kdialog" if name == "kdialog" else None,
    )
    kcmd = mcp_confirm._dialog_command("--evil-flag")
    assert kcmd is not None
    assert "--" in kcmd
    assert kcmd.index("--") < kcmd.index("--evil-flag")


# ---------------------------------------------------------------------------
# W5-S2-7 (P1): MCP HTTP IPv6 loopback [::1]:port Host header & host validation
# ---------------------------------------------------------------------------


def test_w5_s2_7_mcp_http_ipv6_loopback_brackets_and_host_validation(
    tmp_path: Path,
) -> None:
    server = build_server(DbosTaskEngine(tmp_path))
    # Non-loopback host passed directly to build_http_app must be rejected
    with pytest.raises(ValueError, match="non-loopback"):
        build_http_app(server, token="secret-tok", host="0.0.0.0", port=8765)  # noqa: S104 — testing rejection of wildcard bind

    # IPv6 loopback must accept Host: [::1]:8765 (not 421 Invalid Host header)
    app = build_http_app(server, token="secret-tok", host="::1", port=8765)
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get(
        "/mcp",
        headers={"Host": "[::1]:8765", "Authorization": "Bearer secret-tok"},
    )
    assert resp.status_code != 421


# ---------------------------------------------------------------------------
# W5-S2-8 (P1): Login must not emit AUTH_LOGIN or 500 when create_session fails
# ---------------------------------------------------------------------------


def test_w5_s2_8_login_create_session_failure_returns_401_and_skips_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BACMAP_WEB_AUTH", "personal")
    key, _ = create_personal(tmp_path)
    db = tmp_path / "data" / "bacmap.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("UPDATE users SET disabled = 1 WHERE username = 'owner'")

    engine = DbosTaskEngine(tmp_path)
    app = create_app(engine)
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/api/v1/auth/login", json={"token": key})
    assert resp.status_code == 401
    events = EventLog(Path(engine.db)).list(after=0, limit=50)
    assert not any(ev.type is EventType.AUTH_LOGIN for ev in events)


# ---------------------------------------------------------------------------
# W5-S2-9 (P2): create_api_token rejects negative & overflowing expires_days
# ---------------------------------------------------------------------------


def test_w5_s2_9_create_api_token_rejects_negative_and_overflow_expires_days(
    tmp_path: Path,
) -> None:
    with UserService(tmp_path / "data" / "bacmap.sqlite") as users:
        u = users.create("bob", "password123", Role.USER)
        with pytest.raises(ValueError, match="expires_days"):
            users.create_api_token(u.user_id, "neg", expires_days=-5)
        with pytest.raises(ValueError, match="expires_days"):
            users.create_api_token(u.user_id, "huge", expires_days=10_000_000)


# ---------------------------------------------------------------------------
# W5-S2-10 (P2): XLSX sample-sheet upload handles 0-sheet & broken XML as ValueError
# ---------------------------------------------------------------------------


def test_w5_s2_10_sample_sheet_handles_empty_workbook_and_broken_xml(
    tmp_path: Path,
) -> None:
    base_xlsx = build_template_xlsx()

    # 1. 0 worksheets (<sheets/>)
    buf1 = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(base_xlsx), "r") as zin, zipfile.ZipFile(
        buf1, "w", zipfile.ZIP_DEFLATED
    ) as zout:
        for item in zin.infolist():
            raw = zin.read(item.filename)
            if item.filename == "xl/workbook.xml":
                import re

                raw = re.sub(rb"<sheets>.*?</sheets>", b"<sheets/>", raw, flags=re.DOTALL)
            zout.writestr(item, raw)
    with pytest.raises(ValueError):
        parse_sample_sheet_bytes(buf1.getvalue(), tmp_path)

    # 2. Malformed XML in sheet1.xml (lazy streaming parse error)
    buf2 = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(base_xlsx), "r") as zin, zipfile.ZipFile(
        buf2, "w", zipfile.ZIP_DEFLATED
    ) as zout:
        for item in zin.infolist():
            raw = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                raw = raw[:-30] + b"<broken"
            zout.writestr(item, raw)
    with pytest.raises(ValueError):
        parse_sample_sheet_bytes(buf2.getvalue(), tmp_path)


# ---------------------------------------------------------------------------
# W5-S2-11 (P2): gather_stats counts knowledge_entries (not nonexistent entries)
# ---------------------------------------------------------------------------


def test_w5_s2_11_gather_stats_counts_knowledge_entries(tmp_path: Path) -> None:
    ks = KnowledgeStore(tmp_path / "data" / "knowledge.sqlite")
    ks.import_candidate({"title": "Paper", "identifier": "PMID:12345678"}, "alice")
    stats = gather_stats(tmp_path)
    assert stats["knowledge"]["entries"] == 1


# ---------------------------------------------------------------------------
# W5-S2-12 (P2): /api/v1/events/stream handles non-ASCII isdigit() Last-Event-ID
# ---------------------------------------------------------------------------


def test_w5_s2_12_events_stream_handles_superscript_digit_last_event_id(
    tmp_path: Path,
) -> None:
    import asyncio

    engine = DbosTaskEngine(tmp_path)
    app = create_app(engine)

    async def _call() -> int:
        status_code = 0
        body_sent = False

        async def receive() -> dict[str, Any]:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.sleep(3600)
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/v1/events/stream",
            "raw_path": b"/api/v1/events/stream",
            "query_string": b"timeout=0",
            "headers": [
                (b"host", b"testserver"),
                (b"last-event-id", b"\xb2"),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        await app(scope, receive, send)
        return status_code

    assert asyncio.run(_call()) == 200
