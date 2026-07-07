"""Phase 2b smoke — Telegram bot job commands (per-user proxy → manager).

Chạy:
    python test/check_telegram_bot_phase2.py

Isolated: stub web package + managers + db + db.mongo (không cần fastapi/pymongo/
curl_cffi). Verify:
  1. Compile-check telegram_bot.py.
  2. _enqueue_job route đúng manager + truyền proxy_override = proxy của user +
     source="telegram:<uid>" (đây là bản chất "proxy của user chỉ cho job user").
  3. signup đọc mail_mode.current từ Settings + truyền proxy_override.
  4. _format_result: success/error + qr_path cho upi/ideal.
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


# ── Fakes ────────────────────────────────────────────────────────────────
class _FakeJobObj:
    def __init__(self, jid):
        self.id = jid


class _FakeMgr:
    """Fake manager — ghi lại add_jobs call + trả 1 job; get_job trả job dict."""

    def __init__(self, name):
        self.name = name
        self.calls: list[tuple] = []
        self._job: dict = {"status": "queued"}

    def add_jobs(self, combos, **kw):
        self.calls.append((combos, kw))
        return [_FakeJobObj(f"{self.name}-job1")]

    def get_job(self, jid):
        return self._job


class _FakeUserRepo:
    def __init__(self):
        self.store = {}

    async def get_proxy(self, uid):
        return self.store.get(int(uid))

    async def get_or_create(self, uid, username=None):
        return {"_id": uid}


_REPO = _FakeUserRepo()
_MGRS = {k: _FakeMgr(k) for k in ("reg", "session", "link", "upi", "ideal")}


class _SettingsStub:
    def list(self):
        return {
            "mail_mode.current": "icloud_v3",
            "mail_mode.worker_config": None,
            "reg_mode.current": "browser",
            "reg.default_password": None,
        }


def _load_isolated_bot():
    web_dir = ROOT / "web"
    web_pkg = types.ModuleType("web")
    web_pkg.__path__ = [str(web_dir)]
    sys.modules["web"] = web_pkg

    spec_pf = importlib.util.spec_from_file_location(
        "web.proxy_format", web_dir / "proxy_format.py"
    )
    pf = importlib.util.module_from_spec(spec_pf)
    sys.modules["web.proxy_format"] = pf
    spec_pf.loader.exec_module(pf)

    # Stub db + db.mongo.
    db_pkg = types.ModuleType("db")
    db_pkg.__path__ = [str(ROOT / "db")]
    db_pkg.get_engine = lambda: object()
    db_pkg.get_settings_repo = lambda engine: _SettingsStub()
    sys.modules["db"] = db_pkg
    fake_mongo = types.ModuleType("db.mongo")
    fake_mongo.get_telegram_user_repo = lambda: _REPO
    sys.modules["db.mongo"] = fake_mongo

    # Stub web.manager + web.ideal_manager với get_*_manager trả fake.
    m = types.ModuleType("web.manager")
    m.get_manager = lambda: _MGRS["reg"]
    m.get_session_manager = lambda: _MGRS["session"]
    m.get_link_manager = lambda: _MGRS["link"]
    m.get_upi_manager = lambda: _MGRS["upi"]
    sys.modules["web.manager"] = m
    im = types.ModuleType("web.ideal_manager")
    im.get_ideal_manager = lambda: _MGRS["ideal"]
    sys.modules["web.ideal_manager"] = im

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


def _bot():
    tb = _tb()
    b = tb.TelegramBot()
    b.apply_settings({"telegram.bot_token": "123:ABC", "telegram.bot_enabled": True})
    return b


# ── Tests ────────────────────────────────────────────────────────────────
def _compile_tb():
    path = ROOT / "web" / "telegram_bot.py"
    compile(path.read_text(encoding="utf-8"), str(path), "exec")


def _enqueue_session_passes_proxy():
    b = _bot()
    _MGRS["session"].calls.clear()
    jid, err = asyncio.run(b._enqueue_job("session", "a@b.com|pw|sec", 111, "1.2.3.4:8080"))
    assert err is None and jid == "session-job1", (jid, err)
    combos, kw = _MGRS["session"].calls[-1]
    assert combos == ["a@b.com|pw|sec"]
    assert kw.get("proxy_override") == "1.2.3.4:8080"
    assert kw.get("source") == "telegram:111"


def _enqueue_signup_reads_mailmode_and_proxy():
    b = _bot()
    _MGRS["reg"].calls.clear()
    jid, err = asyncio.run(b._enqueue_job("signup", "user@icloud.com", 222, "9.9.9.9:3128:u:p"))
    assert err is None and jid == "reg-job1", (jid, err)
    combos, kw = _MGRS["reg"].calls[-1]
    assert kw.get("mail_mode") == "icloud_v3"
    assert kw.get("reg_mode") == "browser"
    assert kw.get("proxy_override") == "9.9.9.9:3128:u:p"
    assert kw.get("source") == "telegram:222"


def _enqueue_upi_and_ideal_route():
    b = _bot()
    for kind in ("upi", "ideal", "link"):
        _MGRS[kind].calls.clear()
        jid, err = asyncio.run(b._enqueue_job(kind, "a@b.com|pw|sec", 333, "5.5.5.5:1080"))
        assert err is None and jid == f"{kind}-job1", (kind, jid, err)
        _, kw = _MGRS[kind].calls[-1]
        assert kw.get("proxy_override") == "5.5.5.5:1080"


def _cmd_job_uses_user_stored_proxy():
    """/session của user có proxy trong Mongo → job dùng đúng proxy đó."""
    b = _bot()
    sent = []

    async def _rec(chat_id, text, **kw):
        sent.append(text)

    b._send = _rec  # type: ignore[assignment]
    _REPO.store[444] = "7.7.7.7:8080:usr:pwd"
    _MGRS["session"].calls.clear()

    async def _run():
        await b._cmd_job(444, 444, "session", ["a@b.com|pw|sec"])
        # Hủy watcher spawned (tránh pending task khi loop đóng).
        for w in list(b._watchers):
            w.cancel()

    asyncio.run(_run())
    _, kw = _MGRS["session"].calls[-1]
    assert kw.get("proxy_override") == "7.7.7.7:8080:usr:pwd"
    assert any("started" in s for s in sent)


def _format_result_variants():
    tb = _tb()
    F = tb.TelegramBot._format_result
    # session success
    txt, qr = F("session", {"status": "success", "email": "a@b.com", "plan_type": "plus"})
    assert qr is None and "Session ready" in txt and "plus" in txt
    # error
    txt, qr = F("signup", {"status": "error", "email": "a@b.com", "error": "boom"})
    assert qr is None and "failed" in txt and "boom" in txt
    # upi success with qr
    txt, qr = F("upi", {"status": "success", "email": "a@b.com", "qr_path": "/tmp/x.png", "payment_link": "http://pay"})
    assert qr == "/tmp/x.png" and "QR" in txt and "http://pay" in txt
    # link success
    txt, qr = F("link", {"status": "success", "email": "a@b.com", "payment_link": "http://l"})
    assert qr is None and "http://l" in txt


def _button_bot():
    """Bot với _send + _call stub (không network) cho test button flow."""
    b = _bot()
    sent = []

    async def _rec(chat_id, text, **kw):
        sent.append((text, kw.get("reply_markup")))

    async def _call_noop(method, params=None, **kw):
        return {}

    b._send = _rec  # type: ignore[assignment]
    b._call = _call_noop  # type: ignore[assignment]
    b._sent = sent  # type: ignore[attr-defined]
    return b


def _menu_markup_has_all_buttons():
    b = _bot()
    mk = b._main_menu_markup()
    datas = {btn.get("callback_data") for row in mk["inline_keyboard"] for btn in row}
    for need in ("act:signup", "act:session", "act:link", "act:upi", "act:ideal", "proxy_show", "help"):
        assert need in datas, f"menu thiếu button {need}"


def _callback_act_sets_awaiting_and_prompts():
    b = _button_bot()
    cq = {"id": "cb1", "from": {"id": 555}, "message": {"chat": {"id": 555}}, "data": "act:upi"}
    asyncio.run(b._handle_callback(cq))
    assert b._awaiting.get(555) == "job:upi", b._awaiting
    assert any("UPI" in t or "upi" in t.lower() for t, _ in b._sent)  # type: ignore[attr-defined]


def _awaiting_job_message_starts_job():
    b = _button_bot()
    _REPO.store[556] = "8.8.8.8:8080"
    _MGRS["upi"].calls.clear()
    b._awaiting[556] = "job:upi"
    msg = {"chat": {"type": "private", "id": 556}, "from": {"id": 556}, "text": "a@b.com|pw|sec"}

    async def _run():
        await b._handle_message(msg)
        for w in list(b._watchers):
            w.cancel()

    asyncio.run(_run())
    assert 556 not in b._awaiting  # đã tiêu thụ pending
    combos, kw = _MGRS["upi"].calls[-1]
    assert combos == ["a@b.com|pw|sec"]
    assert kw.get("proxy_override") == "8.8.8.8:8080"


def _callback_menu_opens_menu():
    b = _button_bot()
    cq = {"id": "cb2", "from": {"id": 777}, "message": {"chat": {"id": 777}}, "data": "menu"}
    asyncio.run(b._handle_callback(cq))
    assert any("Menu" in t for t, _ in b._sent), b._sent  # type: ignore[attr-defined]


def _no_pending_message_opens_menu():
    b = _button_bot()
    msg = {"chat": {"type": "private", "id": 888}, "from": {"id": 888}, "text": "hi"}
    asyncio.run(b._handle_message(msg))
    assert any("Menu" in t for t, _ in b._sent), b._sent  # type: ignore[attr-defined]


def main() -> int:
    print("=== Phase 2b: Telegram bot job commands + button UI ===", flush=True)
    _check("compile telegram_bot.py", _compile_tb)
    _check("load isolated bot", lambda: _tb())
    _check("enqueue session passes per-user proxy", _enqueue_session_passes_proxy)
    _check("enqueue signup reads mail_mode + proxy", _enqueue_signup_reads_mailmode_and_proxy)
    _check("enqueue upi/ideal/link route + proxy", _enqueue_upi_and_ideal_route)
    _check("/session uses user's stored proxy", _cmd_job_uses_user_stored_proxy)
    _check("_format_result variants", _format_result_variants)
    # ── Button-driven UI ──
    _check("main menu has all action buttons", _menu_markup_has_all_buttons)
    _check("callback act:<kind> sets awaiting + prompts", _callback_act_sets_awaiting_and_prompts)
    _check("awaiting-job message starts job w/ user proxy", _awaiting_job_message_starts_job)
    _check("callback menu opens menu", _callback_menu_opens_menu)
    _check("no-pending message opens menu", _no_pending_message_opens_menu)
    print(f"\n=== {PASSED} passed, {FAILED} failed ===", flush=True)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
