"""Phase 1 smoke — Telegram interactive bot (per-user proxy + channel gating).

Chạy:
    python test/check_telegram_bot_phase1.py

KHÔNG cần cài fastapi / curl_cffi / pymongo: test load ``web/telegram_bot.py``
ISOLATED (stub ``web`` package + ``db.mongo``), chỉ dựa stdlib + ``web/proxy_format.py``.
Bao gồm:
  1. Compile-check mọi file Python vừa đổi (bắt lỗi cú pháp sớm).
  2. Source-check 4 settings key mới (allowlist + validator) trong db/repositories.py.
  3. Logic: _parse_admin_ids, channel gating (_check_access), proxy set/show/clear.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PASSED = 0
FAILED = 0


def _check(label: str, fn) -> None:
    global PASSED, FAILED
    try:
        fn()
        print(f"[PASS] {label}", flush=True)
        PASSED += 1
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] {label} :: {type(exc).__name__}: {exc}", flush=True)
        FAILED += 1


# ── 1. Compile-check changed Python files ────────────────────────────────
_CHANGED_PY = [
    "db/mongo.py",
    "db/repositories.py",
    "web/telegram_bot.py",
    "web/server.py",
]


def _compile_file(rel: str):
    path = ROOT / rel
    src = path.read_text(encoding="utf-8")
    compile(src, str(path), "exec")  # syntax only — không import


# ── 2. Source-check settings keys ────────────────────────────────────────
def _repositories_has_keys():
    src = (ROOT / "db" / "repositories.py").read_text(encoding="utf-8")
    for key in (
        "telegram.bot_enabled",
        "telegram.gate_channel_id",
        "telegram.gate_channel_url",
        "telegram.admin_user_ids",
    ):
        assert src.count(f'"{key}"') >= 2, (
            f"{key} phải xuất hiện trong cả _EXACT_KEYS lẫn validator (count<2)"
        )


# ── Isolated loader cho web/telegram_bot.py ──────────────────────────────
class _FakeRepo:
    """Fake TelegramUserRepository (async, in-memory) — thay Mongo."""

    def __init__(self) -> None:
        self.store: dict[int, dict] = {}

    async def get_or_create(self, uid, username=None):
        self.store.setdefault(int(uid), {"_id": int(uid), "proxy": None})
        return self.store[int(uid)]

    async def ensure_indexes(self):
        return None

    async def set_proxy(self, uid, proxy):
        self.store.setdefault(int(uid), {"_id": int(uid)})["proxy"] = proxy

    async def get_proxy(self, uid):
        return self.store.get(int(uid), {}).get("proxy")

    async def clear_proxy(self, uid):
        await self.set_proxy(uid, None)


_FAKE_REPO = _FakeRepo()


def _load_isolated_bot():
    web_dir = ROOT / "web"
    # Stub package `web` (không chạy web/__init__ → tránh import server nặng).
    web_pkg = types.ModuleType("web")
    web_pkg.__path__ = [str(web_dir)]
    sys.modules["web"] = web_pkg

    # Load thật web/proxy_format.py (pure stdlib) dưới tên web.proxy_format.
    spec_pf = importlib.util.spec_from_file_location(
        "web.proxy_format", web_dir / "proxy_format.py"
    )
    pf = importlib.util.module_from_spec(spec_pf)
    sys.modules["web.proxy_format"] = pf
    spec_pf.loader.exec_module(pf)

    # Stub db + fake db.mongo (tránh phụ thuộc pymongo).
    db_pkg = types.ModuleType("db")
    db_pkg.__path__ = [str(ROOT / "db")]
    sys.modules["db"] = db_pkg
    fake_mongo = types.ModuleType("db.mongo")
    fake_mongo.get_telegram_user_repo = lambda: _FAKE_REPO
    sys.modules["db.mongo"] = fake_mongo

    spec_tb = importlib.util.spec_from_file_location(
        "web.telegram_bot", web_dir / "telegram_bot.py"
    )
    tb = importlib.util.module_from_spec(spec_tb)
    sys.modules["web.telegram_bot"] = tb
    spec_tb.loader.exec_module(tb)
    return tb


_TB = None


def _tb():
    global _TB
    if _TB is None:
        _TB = _load_isolated_bot()
    return _TB


def _make_bot(**settings):
    tb = _tb()
    bot = tb.TelegramBot()
    base = {"telegram.bot_token": "123:ABC", "telegram.bot_enabled": True}
    base.update(settings)
    bot.apply_settings(base)
    # Recorder cho _send.
    sent: list[tuple] = []

    async def _rec(chat_id, text, **kw):
        sent.append((chat_id, text))

    bot._send = _rec  # type: ignore[assignment]
    bot._sent = sent  # type: ignore[attr-defined]
    return bot


# ── 3a. _parse_admin_ids ─────────────────────────────────────────────────
def _parse_admin_ids():
    tb = _tb()
    assert tb._parse_admin_ids("123, 456 789") == {123, 456, 789}
    assert tb._parse_admin_ids("") == set()
    assert tb._parse_admin_ids(None) == set()
    assert tb._parse_admin_ids("12, x, 34") == {12, 34}  # bỏ token rác


# ── 3b. Gating: _check_access ────────────────────────────────────────────
def _gating_member_allowed():
    bot = _make_bot(**{
        "telegram.gate_channel_id": "@chan",
        "telegram.admin_user_ids": "999",
    })

    async def _call_member(method, params=None, **kw):
        return {"status": "member"}

    bot._call = _call_member  # type: ignore[assignment]
    assert asyncio.run(bot._check_access(111)) is True


def _gating_non_member_denied():
    bot = _make_bot(**{"telegram.gate_channel_id": "@chan"})

    async def _call_left(method, params=None, **kw):
        return {"status": "left"}

    bot._call = _call_left  # type: ignore[assignment]
    assert asyncio.run(bot._check_access(222)) is False


def _gating_admin_bypass():
    bot = _make_bot(**{
        "telegram.gate_channel_id": "@chan",
        "telegram.admin_user_ids": "333",
    })

    async def _boom(method, params=None, **kw):
        raise AssertionError("admin không được gọi getChatMember")

    bot._call = _boom  # type: ignore[assignment]
    assert asyncio.run(bot._check_access(333)) is True


def _gating_open_when_unconfigured():
    bot = _make_bot()  # không set gate_channel_id
    assert asyncio.run(bot._check_access(444)) is True


def _gating_failclosed_on_error():
    bot = _make_bot(**{"telegram.gate_channel_id": "@chan"})
    tb = _tb()

    async def _err(method, params=None, **kw):
        raise tb.TelegramBotError("chat not found")

    bot._call = _err  # type: ignore[assignment]
    assert asyncio.run(bot._check_access(555)) is False  # fail-closed


# ── 3c. Proxy set / show / clear ─────────────────────────────────────────
def _proxy_set_valid():
    bot = _make_bot()
    asyncio.run(bot._do_set_proxy(111, 111, "1.2.3.4:8080:user:pass"))
    assert _FAKE_REPO.store[111]["proxy"] == "1.2.3.4:8080:user:pass"
    joined = " ".join(t for _, t in bot._sent)  # type: ignore[attr-defined]
    assert "saved" in joined.lower()
    # Masked — không lộ user:pass raw.
    assert "user:pass" not in joined


def _proxy_set_invalid_rejected():
    bot = _make_bot()
    before = _FAKE_REPO.store.get(777, {}).get("proxy")
    asyncio.run(bot._do_set_proxy(777, 777, "not-a-proxy"))  # no host:port
    after = _FAKE_REPO.store.get(777, {}).get("proxy")
    assert after == before  # không lưu proxy sai format
    joined = " ".join(t for _, t in bot._sent).lower()  # type: ignore[attr-defined]
    assert "invalid" in joined


def _proxy_show_and_clear():
    bot = _make_bot()
    asyncio.run(bot._do_set_proxy(888, 888, "9.9.9.9:3128"))
    asyncio.run(bot._show_proxy(888, 888))
    joined = " ".join(t for _, t in bot._sent)  # type: ignore[attr-defined]
    assert "9.9.9.9:3128" in joined  # no-auth proxy hiển thị nguyên
    asyncio.run(bot._do_clear_proxy(888, 888))
    assert _FAKE_REPO.store[888]["proxy"] is None


def main() -> int:
    print("=== Phase 1: Telegram bot smoke ===", flush=True)
    for rel in _CHANGED_PY:
        _check(f"compile {rel}", lambda rel=rel: _compile_file(rel))
    _check("settings keys in repositories.py", _repositories_has_keys)
    _check("load web/telegram_bot.py isolated", lambda: _tb())
    _check("_parse_admin_ids", _parse_admin_ids)
    _check("gating: member allowed", _gating_member_allowed)
    _check("gating: non-member denied", _gating_non_member_denied)
    _check("gating: admin bypass", _gating_admin_bypass)
    _check("gating: open when unconfigured", _gating_open_when_unconfigured)
    _check("gating: fail-closed on API error", _gating_failclosed_on_error)
    _check("proxy set (valid, masked)", _proxy_set_valid)
    _check("proxy set (invalid rejected)", _proxy_set_invalid_rejected)
    _check("proxy show + clear", _proxy_show_and_clear)
    print(f"\n=== {PASSED} passed, {FAILED} failed ===", flush=True)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
