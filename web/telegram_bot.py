"""Telegram interactive bot — long-poll (getUpdates) chạy trong FastAPI app.

Khác ``telegram_notifier.py`` (CHỈ gửi outbound QR) — module này là bot 2 chiều:
user nhắn lệnh, bot phản hồi. Phase 1 phủ:

  - **Channel force-join gating**: user phải là member của ``telegram.gate_channel_id``
    mới dùng được bot (check qua ``getChatMember``). Admin (``telegram.admin_user_ids``)
    bypass. Gate không cấu hình → mở (không chặn).
  - **Per-user proxy**: ``/proxy set|show|clear`` — mỗi user set proxy RIÊNG, lưu ở
    MongoDB (``TelegramUserRepository``). Proxy này CHỈ áp cho job của user đó
    (Phase 2 wiring). Admin set proxy chung cho tất cả ở admin panel (proxy.pool).

Reuse ``telegram.bot_token`` (chung 1 bot với notifier — 1 token vừa getUpdates
vừa sendMessage, không xung đột vì chỉ bot loop này poll).

Transport: curl_cffi ``AsyncSession`` (đồng nhất repo, không thêm dependency TG
framework). Long-poll ``getUpdates(timeout=30)``, HTTP timeout 45s > long-poll.

Phase 2 sẽ mở rộng ``_handle_command`` với ``/signup /session /link /upi /ideal``
(enqueue job vào manager với proxy_override = per-user proxy).
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from .proxy_format import mask_proxy, materialize_proxy

_log = logging.getLogger(__name__)

_API_BASE = "https://api.telegram.org/bot{token}/{method}"

# TTL cache kết quả membership check (giây) — tránh gọi getChatMember mỗi tin.
_MEMBER_CACHE_TTL = 120.0

# Long-poll: server giữ request tới 30s khi không có update → HTTP timeout phải
# lớn hơn để không tự hủy giữa long-poll.
_LONGPOLL_SECONDS = 30
_HTTP_TIMEOUT = 45

# Job commands user chạy được qua bot (mỗi cái map 1 manager).
_JOB_KINDS = frozenset({"signup", "session", "link", "upi", "ideal"})

# Trần thời gian watcher poll kết quả job (giây) — vượt thì báo "vẫn chạy".
_JOB_MAX_WAIT = {"signup": 420, "session": 200, "link": 260, "upi": 380, "ideal": 380}

_JOB_PROMPT = {
    "signup": (
        "🆕 <b>Signup</b>\n\nSend the account combo now.\n"
        "<i>Format follows the admin's current mail mode (same as the web Reg tab).</i>"
    ),
    "session": "🔑 <b>Get Session</b>\n\nSend now: <code>email|password|secret</code>",
    "link": "🔗 <b>Get Link</b>\n\nSend now: <code>email|password|secret</code>",
    "upi": "💳 <b>UPI QR</b>\n\nSend now: <code>email|password|secret</code>",
    "ideal": "💳 <b>iDEAL QR</b>\n\nSend now: <code>email|password|secret</code>",
}

_JOB_TERMINAL = ("success", "error", "cancelled")


class TelegramBotError(Exception):
    """Bot API trả ok=false hoặc HTTP lỗi."""


def _parse_admin_ids(raw: str | None) -> set[int]:
    """CSV/space-separated telegram user_id → set[int]. Bỏ token rác."""
    if not raw:
        return set()
    out: set[int] = set()
    for tok in raw.replace(",", " ").split():
        tok = tok.strip()
        if not tok:
            continue
        try:
            out.add(int(tok))
        except ValueError:
            continue
    return out


class TelegramBot:
    """Interactive long-poll bot. Singleton qua ``get_telegram_bot()``."""

    def __init__(self) -> None:
        self._bot_token: str | None = None
        self._enabled: bool = False
        self._gate_channel_id: str | None = None
        self._gate_channel_url: str | None = None
        self._admin_ids: set[int] = set()

        self._task: asyncio.Task | None = None
        self._stop: bool = False
        self._offset: int | None = None

        # user_id → (allowed, expires_at monotonic)
        self._member_cache: dict[int, tuple[bool, float]] = {}
        # user_id → pending action ("proxy") khi bot đang chờ input tiếp theo.
        self._awaiting: dict[int, str] = {}
        # Watcher task đang poll kết quả job để gửi về chat (cancel lúc stop()).
        self._watchers: set[asyncio.Task] = set()

    # ── Config ──────────────────────────────────────────────────────────
    def apply_settings(self, settings: dict[str, Any]) -> None:
        """Hydrate config từ Settings Store dict (startup + write-through)."""
        if "telegram.bot_token" in settings:
            tok = settings["telegram.bot_token"]
            self._bot_token = tok.strip() if isinstance(tok, str) and tok.strip() else None
        if "telegram.bot_enabled" in settings:
            self._enabled = bool(settings["telegram.bot_enabled"])
        if "telegram.gate_channel_id" in settings:
            v = settings["telegram.gate_channel_id"]
            self._gate_channel_id = v.strip() if isinstance(v, str) and v.strip() else None
        if "telegram.gate_channel_url" in settings:
            v = settings["telegram.gate_channel_url"]
            self._gate_channel_url = v.strip() if isinstance(v, str) and v.strip() else None
        if "telegram.admin_user_ids" in settings:
            self._admin_ids = _parse_admin_ids(settings["telegram.admin_user_ids"])

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def configured(self) -> bool:
        return bool(self._bot_token)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "configured": self.configured,
            "running": self.running,
            "gate_channel_id": self._gate_channel_id or "",
            "gate_channel_url": self._gate_channel_url or "",
            "gating_active": bool(self._gate_channel_id),
            "admin_count": len(self._admin_ids),
        }

    # ── Bot API ─────────────────────────────────────────────────────────
    async def _call(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: int = _HTTP_TIMEOUT
    ) -> Any:
        """Gọi 1 method Bot API (JSON body). Raise ``TelegramBotError`` nếu fail."""
        if not self._bot_token:
            raise TelegramBotError(f"{method}: bot_token chưa cấu hình")
        from curl_cffi.requests import AsyncSession

        url = _API_BASE.format(token=self._bot_token, method=method)
        async with AsyncSession() as sess:
            resp = await sess.post(url, json=params or {}, timeout=timeout)
        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise TelegramBotError(f"{method} HTTP {resp.status_code}: non-JSON") from exc
        if not isinstance(data, dict) or not data.get("ok"):
            desc = data.get("description") if isinstance(data, dict) else None
            raise TelegramBotError(f"{method} failed: HTTP {resp.status_code} {desc or data}")
        return data.get("result")

    async def _send(
        self,
        chat_id: int | str,
        text: str,
        *,
        reply_markup: dict | None = None,
        disable_preview: bool = True,
    ) -> None:
        """sendMessage (HTML). Best-effort — nuốt lỗi + log để không vỡ loop."""
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": disable_preview,
        }
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        try:
            await self._call("sendMessage", params)
        except TelegramBotError as exc:
            _log.warning("telegram_bot send failed to %s: %s", chat_id, exc)

    async def _answer_callback(self, callback_id: str, text: str | None = None) -> None:
        params: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            params["text"] = text
        try:
            await self._call("answerCallbackQuery", params)
        except TelegramBotError as exc:
            _log.debug("answerCallbackQuery failed: %s", exc)

    # ── Access control (channel gating) ─────────────────────────────────
    def _is_admin(self, user_id: int) -> bool:
        return user_id in self._admin_ids

    async def _check_access(self, user_id: int, *, force: bool = False) -> bool:
        """True nếu user được phép dùng bot.

        - Admin → luôn True.
        - Gate channel chưa cấu hình → True (mở, không chặn).
        - Có gate → getChatMember, allow nếu status ∈ {creator, administrator, member}.
          Fail-closed: check lỗi (bot không phải admin channel / id sai / user
          không resolve được) → False.
        Kết quả cache ``_MEMBER_CACHE_TTL`` giây (trừ admin/open path).
        """
        if self._is_admin(user_id):
            return True
        if not self._gate_channel_id:
            return True

        now = time.monotonic()
        if not force:
            cached = self._member_cache.get(user_id)
            if cached and cached[1] > now:
                return cached[0]

        allowed = False
        try:
            member = await self._call(
                "getChatMember",
                {"chat_id": self._gate_channel_id, "user_id": user_id},
                timeout=15,
            )
            status = (member or {}).get("status")
            allowed = status in ("creator", "administrator", "member")
        except TelegramBotError as exc:
            # "user not found" = chưa join. Config lỗi (chat not found / bot chưa
            # là admin) cũng rơi vào đây → fail-closed + log để admin biết.
            _log.info("getChatMember(%s) → deny: %s", user_id, exc)
            allowed = False

        self._member_cache[user_id] = (allowed, now + _MEMBER_CACHE_TTL)
        return allowed

    def _join_prompt_markup(self) -> dict | None:
        rows: list[list[dict]] = []
        if self._gate_channel_url:
            rows.append([{"text": "📢 Join channel", "url": self._gate_channel_url}])
        rows.append([{"text": "✅ I've joined — recheck", "callback_data": "recheck"}])
        return {"inline_keyboard": rows}

    # ── Menus (button-driven UI) ────────────────────────────────────────
    def _main_menu_markup(self) -> dict:
        """Menu chính — mọi thao tác qua button, user không cần gõ lệnh."""
        return {
            "inline_keyboard": [
                [{"text": "🆕 Signup", "callback_data": "act:signup"}],
                [{"text": "🔑 Get Session", "callback_data": "act:session"},
                 {"text": "🔗 Get Link", "callback_data": "act:link"}],
                [{"text": "💳 UPI QR", "callback_data": "act:upi"},
                 {"text": "💳 iDEAL QR", "callback_data": "act:ideal"}],
                [{"text": "🌐 My proxy", "callback_data": "proxy_show"}],
                [{"text": "ℹ️ Help", "callback_data": "help"}],
            ]
        }

    def _back_markup(self) -> dict:
        return {"inline_keyboard": [[{"text": "⬅️ Menu", "callback_data": "menu"}]]}

    async def _send_menu(self, chat_id: int | str, user_id: int) -> None:
        await self._send(chat_id, _MENU_TEXT, reply_markup=self._main_menu_markup())

    async def _deny_and_prompt(self, chat_id: int | str) -> None:
        await self._send(
            chat_id,
            "🔒 <b>Access locked</b>\n\n"
            "You must join our channel to use this bot.\n"
            "Join, then tap <b>“I've joined — recheck”</b> below.",
            reply_markup=self._join_prompt_markup(),
        )

    # ── Update dispatch ─────────────────────────────────────────────────
    async def _handle_update(self, update: dict[str, Any]) -> None:
        if "message" in update:
            await self._handle_message(update["message"])
        elif "callback_query" in update:
            await self._handle_callback(update["callback_query"])

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return  # bot chỉ hoạt động trong DM
        frm = msg.get("from") or {}
        user_id = frm.get("id")
        if not isinstance(user_id, int):
            return
        chat_id = chat.get("id", user_id)
        username = frm.get("username")
        text = (msg.get("text") or "").strip()

        # Registry upsert (best-effort — Mongo down không chặn /id, /start prompt).
        await self._touch_user(user_id, username)

        if text.startswith("/"):
            self._awaiting.pop(user_id, None)
            await self._handle_command(user_id, chat_id, text)
            return

        # Không phải command — xử lý theo pending action (button flow: user bấm
        # nút → bot chờ input → message kế tiếp là input).
        pending = self._awaiting.get(user_id)
        if pending == "proxy":
            self._awaiting.pop(user_id, None)
            if not await self._require_access(user_id, chat_id):
                return
            await self._do_set_proxy(user_id, chat_id, text)
            await self._send_menu(chat_id, user_id)
            return
        if pending and pending.startswith("job:"):
            kind = pending.split(":", 1)[1]
            self._awaiting.pop(user_id, None)
            if not await self._require_access(user_id, chat_id):
                return
            if kind in _JOB_KINDS:
                await self._start_job(user_id, chat_id, kind, text)
            return

        # Không có pending — mở menu chính (button-driven).
        if await self._check_access(user_id):
            await self._send_menu(chat_id, user_id)
        else:
            await self._deny_and_prompt(chat_id)

    async def _handle_callback(self, cq: dict[str, Any]) -> None:
        callback_id = cq.get("id")
        frm = cq.get("from") or {}
        user_id = frm.get("id")
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id", user_id)
        data = cq.get("data") or ""
        if callback_id:
            await self._answer_callback(callback_id)
        if not isinstance(user_id, int):
            return

        if data == "recheck":
            allowed = await self._check_access(user_id, force=True)
            if allowed:
                await self._send_welcome(chat_id, user_id)
            else:
                await self._send(
                    chat_id,
                    "❌ Still not detected as a member. Make sure you joined the channel, then try again.",
                    reply_markup=self._join_prompt_markup(),
                )
            return
        if data == "menu":
            if not await self._require_access(user_id, chat_id):
                return
            await self._send_menu(chat_id, user_id)
            return
        if data == "help":
            if not await self._require_access(user_id, chat_id):
                return
            await self._send(chat_id, _HELP_TEXT, reply_markup=self._back_markup())
            return
        if data.startswith("act:"):
            kind = data.split(":", 1)[1]
            if kind not in _JOB_KINDS:
                return
            if not await self._require_access(user_id, chat_id):
                return
            self._awaiting[user_id] = f"job:{kind}"
            await self._send(chat_id, _JOB_PROMPT.get(kind, "Send the combo now:"), reply_markup=self._back_markup())
            return
        if data == "proxy_set":
            if not await self._require_access(user_id, chat_id):
                return
            self._awaiting[user_id] = "proxy"
            await self._send(chat_id, _PROXY_ASK_TEXT, reply_markup=self._back_markup())
            return
        if data == "proxy_show":
            if not await self._require_access(user_id, chat_id):
                return
            await self._show_proxy(user_id, chat_id)
            return
        if data == "proxy_clear":
            if not await self._require_access(user_id, chat_id):
                return
            await self._do_clear_proxy(user_id, chat_id)
            await self._send_menu(chat_id, user_id)
            return

    # ── Commands ────────────────────────────────────────────────────────
    async def _handle_command(self, user_id: int, chat_id: int | str, text: str) -> None:
        parts = text.split()
        cmd = parts[0].lower().lstrip("/")
        # Bỏ suffix @botname (khi user gõ /start@MyBot).
        cmd = cmd.split("@", 1)[0]
        args = parts[1:]

        if cmd == "id":
            await self._send(
                chat_id,
                f"🆔 Your Telegram user id: <code>{user_id}</code>\n"
                "Give this to the admin to be whitelisted.",
            )
            return

        if cmd == "start":
            if not await self._check_access(user_id):
                await self._deny_and_prompt(chat_id)
                return
            await self._send_welcome(chat_id, user_id)
            return

        if cmd == "help":
            if not await self._require_access(user_id, chat_id):
                return
            await self._send(chat_id, _HELP_TEXT)
            return

        if cmd == "proxy":
            if not await self._require_access(user_id, chat_id):
                return
            await self._cmd_proxy(user_id, chat_id, args)
            return

        if cmd in _JOB_KINDS:
            if not await self._require_access(user_id, chat_id):
                return
            await self._cmd_job(user_id, chat_id, cmd, args)
            return

        # Unknown command — mở menu chính (button-driven UI).
        if await self._check_access(user_id):
            await self._send_menu(chat_id, user_id)
        else:
            await self._deny_and_prompt(chat_id)

    async def _cmd_proxy(self, user_id: int, chat_id: int | str, args: list[str]) -> None:
        sub = args[0].lower() if args else "show"
        if sub == "set":
            if len(args) < 2:
                self._awaiting[user_id] = "proxy"
                await self._send(chat_id, _PROXY_ASK_TEXT)
                return
            await self._do_set_proxy(user_id, chat_id, " ".join(args[1:]))
            return
        if sub == "clear":
            await self._do_clear_proxy(user_id, chat_id)
            return
        # show (default)
        await self._show_proxy(user_id, chat_id)

    # ── Proxy actions ───────────────────────────────────────────────────
    async def _do_set_proxy(self, user_id: int, chat_id: int | str, raw: str) -> None:
        line = (raw or "").strip()
        if not line:
            await self._send(chat_id, "❌ Empty proxy. Send a line like <code>host:port:user:pass</code>.")
            return
        # Validate format (materialize raise ValueError nếu sai) — lưu RAW line.
        try:
            materialize_proxy(line)
        except ValueError as exc:
            await self._send(
                chat_id,
                "❌ Invalid proxy format.\n"
                "Accepted: <code>host:port</code>, <code>host:port:user:pass</code>, "
                "or <code>scheme://user:pass@host:port</code> ({SID} template OK).\n"
                f"Detail: {exc}",
            )
            return
        try:
            from db.mongo import get_telegram_user_repo

            await get_telegram_user_repo().set_proxy(user_id, line)
        except Exception as exc:  # noqa: BLE001 — Mongo lỗi báo rõ, không crash loop
            _log.warning("set_proxy(%s) mongo failed: %s", user_id, exc)
            await self._send(chat_id, "⚠️ Could not save your proxy (database error). Try again later.")
            return
        await self._send(
            chat_id,
            f"✅ Proxy saved: <code>{mask_proxy(line)}</code>\n"
            "It will be used only for <b>your</b> jobs.",
        )

    async def _do_clear_proxy(self, user_id: int, chat_id: int | str) -> None:
        try:
            from db.mongo import get_telegram_user_repo

            await get_telegram_user_repo().clear_proxy(user_id)
        except Exception as exc:  # noqa: BLE001
            _log.warning("clear_proxy(%s) mongo failed: %s", user_id, exc)
            await self._send(chat_id, "⚠️ Could not clear your proxy (database error).")
            return
        await self._send(
            chat_id,
            "🧹 Your proxy is cleared. Your jobs will use the admin's global proxy (if any).",
        )

    async def _show_proxy(self, user_id: int, chat_id: int | str) -> None:
        proxy: str | None = None
        try:
            from db.mongo import get_telegram_user_repo

            proxy = await get_telegram_user_repo().get_proxy(user_id)
        except Exception as exc:  # noqa: BLE001
            _log.warning("get_proxy(%s) mongo failed: %s", user_id, exc)
            await self._send(chat_id, "⚠️ Could not read your proxy (database error).")
            return
        current = f"<code>{mask_proxy(proxy)}</code>" if proxy else "<i>none — using admin global proxy</i>"
        markup = {
            "inline_keyboard": [
                [{"text": "➕ Set / change proxy", "callback_data": "proxy_set"}],
                [{"text": "🧹 Clear proxy", "callback_data": "proxy_clear"}],
                [{"text": "⬅️ Menu", "callback_data": "menu"}],
            ]
        }
        await self._send(
            chat_id,
            f"🌐 <b>Your proxy</b>: {current}\n\n"
            "Set your own proxy so your jobs run through your IP.",
            reply_markup=markup,
        )

    # ── Job commands (signup / session / link / upi / ideal) ────────────
    def _read_settings(self) -> dict[str, Any]:
        """Đọc snapshot Settings Store (best-effort). {} nếu lỗi."""
        try:
            from db import get_engine, get_settings_repo

            return get_settings_repo(get_engine()).list()
        except Exception as exc:  # noqa: BLE001
            _log.warning("telegram_bot read settings failed: %s", exc)
            return {}

    async def _cmd_job(self, user_id: int, chat_id: int | str, kind: str, args: list[str]) -> None:
        """Command entry (/signup ...). Không có combo → chuyển sang button flow
        (chờ input). Có combo → chạy luôn."""
        combo = " ".join(args).strip()
        if not combo:
            self._awaiting[user_id] = f"job:{kind}"
            await self._send(chat_id, _JOB_PROMPT.get(kind, "Send the combo now:"), reply_markup=self._back_markup())
            return
        await self._start_job(user_id, chat_id, kind, combo)

    async def _start_job(self, user_id: int, chat_id: int | str, kind: str, combo: str) -> None:
        """Enqueue job với per-user proxy + spawn watcher gửi kết quả về chat."""
        combo = (combo or "").strip()
        if not combo:
            await self._send(chat_id, _JOB_PROMPT.get(kind, "Send a combo."), reply_markup=self._back_markup())
            return

        # Per-user proxy (Mongo) — None → job dùng admin global proxy (pool).
        proxy: str | None = None
        try:
            from db.mongo import get_telegram_user_repo

            proxy = await get_telegram_user_repo().get_proxy(user_id)
        except Exception as exc:  # noqa: BLE001 — Mongo lỗi → fallback global, không chặn job
            _log.warning("telegram_bot get_proxy(%s) failed: %s", user_id, exc)

        job_id, err = await self._enqueue_job(kind, combo, user_id, proxy)
        if err or not job_id:
            await self._send(
                chat_id,
                f"❌ Could not start {kind}: {err or 'unknown error'}",
                reply_markup=self._back_markup(),
            )
            return
        proxy_note = f"proxy <code>{mask_proxy(proxy)}</code>" if proxy else "admin global proxy"
        await self._send(
            chat_id,
            f"🚀 <b>{kind}</b> started (job <code>{job_id}</code>) · {proxy_note}.\n"
            "I'll post the result here when it finishes.",
            reply_markup=self._back_markup(),
        )
        task = asyncio.create_task(self._watch_job(kind, job_id, chat_id))
        self._watchers.add(task)
        task.add_done_callback(self._watchers.discard)

    async def _enqueue_job(
        self, kind: str, combo: str, user_id: int, proxy: str | None
    ) -> tuple[str | None, str | None]:
        """Enqueue job vào manager tương ứng với proxy_override = proxy của user.

        Trả (job_id, None) khi OK, (None, error) khi fail. Chạy sync add_jobs
        (enqueue) trong event loop — an toàn (không block đáng kể).
        """
        src = f"telegram:{user_id}"
        try:
            if kind == "signup":
                s = self._read_settings()
                mail_mode = s.get("mail_mode.current") or "icloud_v3"
                worker_config = s.get("mail_mode.worker_config") or None
                reg_mode = s.get("reg_mode.current") or "browser"
                default_password = s.get("reg.default_password") or None
                from .manager import get_manager

                out = get_manager().add_jobs(
                    [combo],
                    default_password=default_password,
                    mail_mode=mail_mode,
                    worker_config=worker_config,
                    reg_mode=reg_mode,
                    proxy_override=proxy,
                    source=src,
                )
            elif kind == "session":
                from .manager import get_session_manager

                out = get_session_manager().add_jobs([combo], proxy_override=proxy, source=src)
            elif kind == "link":
                from .manager import get_link_manager

                out = get_link_manager().add_jobs([combo], mode="combo", proxy_override=proxy, source=src)
            elif kind == "upi":
                from .manager import get_upi_manager

                out = get_upi_manager().add_jobs([combo], proxy_override=proxy, source=src)
            elif kind == "ideal":
                from .ideal_manager import get_ideal_manager

                out = get_ideal_manager().add_jobs([combo], proxy_override=proxy, source=src)
            else:
                return (None, f"unknown job kind {kind!r}")
        except Exception as exc:  # noqa: BLE001 — báo lỗi rõ cho user (parse/spec/DB)
            _log.warning("telegram_bot enqueue %s failed: %s", kind, exc)
            return (None, str(exc))
        if not out:
            return (None, "no job created (duplicate email or empty combo?)")
        return (out[0].id, None)

    def _get_job(self, kind: str, job_id: str) -> dict | None:
        try:
            if kind == "signup":
                from .manager import get_manager

                return get_manager().get_job(job_id)
            if kind == "session":
                from .manager import get_session_manager

                return get_session_manager().get_job(job_id)
            if kind == "link":
                from .manager import get_link_manager

                return get_link_manager().get_job(job_id)
            if kind == "upi":
                from .manager import get_upi_manager

                return get_upi_manager().get_job(job_id)
            if kind == "ideal":
                from .ideal_manager import get_ideal_manager

                return get_ideal_manager().get_job(job_id)
        except Exception as exc:  # noqa: BLE001
            _log.warning("telegram_bot get_job(%s,%s) failed: %s", kind, job_id, exc)
        return None

    @staticmethod
    def _format_result(kind: str, job: dict) -> tuple[str, str | None]:
        """→ (text, qr_path|None). qr_path chỉ set cho upi/ideal success có QR."""
        status = job.get("status")
        email = job.get("email", "")
        if status != "success":
            return (f"❌ <b>{kind}</b> failed for {email or '?'}: {job.get('error') or 'unknown error'}", None)
        if kind == "signup":
            return (f"✅ <b>Signup done</b>: {email} (tokens saved on the server)", None)
        if kind == "session":
            plan = job.get("plan_type") or "?"
            return (f"✅ <b>Session ready</b>: {email} · plan <b>{plan}</b>", None)
        if kind == "link":
            link = job.get("payment_link") or "(no link returned)"
            return (f"✅ <b>Payment link</b> for {email}:\n{link}", None)
        if kind in ("upi", "ideal"):
            cap = f"✅ <b>{kind.upper()} QR</b> for {email}"
            link = job.get("payment_link")
            if link:
                cap += f"\n💳 {link}"
            return (cap, job.get("qr_path"))
        return (f"✅ <b>{kind}</b> done: {email}", None)

    async def _watch_job(self, kind: str, job_id: str, chat_id: int | str) -> None:
        """Poll job tới trạng thái terminal → gửi kết quả (kèm QR cho upi/ideal)."""
        max_wait = _JOB_MAX_WAIT.get(kind, 300)
        poll = 3.0
        waited = 0.0
        try:
            while waited < max_wait:
                await asyncio.sleep(poll)
                waited += poll
                job = self._get_job(kind, job_id)
                if job is None:
                    return  # job đã bị remove khỏi manager
                if job.get("status") in _JOB_TERMINAL:
                    text, qr = self._format_result(kind, job)
                    if qr and Path(qr).exists():
                        await self._send_photo(chat_id, qr, text)
                        await self._send(chat_id, "Done. ⬅️ Back to menu?", reply_markup=self._back_markup())
                    else:
                        await self._send(chat_id, text, reply_markup=self._back_markup())
                    return
            await self._send(
                chat_id,
                f"⏳ <b>{kind}</b> (job <code>{job_id}</code>) still running after "
                f"{int(max_wait)}s — check the web UI for the result.",
                reply_markup=self._back_markup(),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _log.warning("telegram_bot watch_job(%s,%s) error: %s", kind, job_id, exc)

    async def _send_photo(self, chat_id: int | str, path: str, caption: str) -> None:
        """sendPhoto multipart (curl_cffi). Fallback text nếu fail."""
        p = Path(path)
        try:
            from curl_cffi import CurlMime
            from curl_cffi.requests import AsyncSession

            content = p.read_bytes()
            mp = CurlMime()
            mp.addpart(name="chat_id", data=str(chat_id).encode("utf-8"))
            mp.addpart(name="caption", data=caption.encode("utf-8"))
            mp.addpart(name="parse_mode", data=b"HTML")
            mp.addpart(name="photo", content_type="image/png", filename=p.name, data=content)
            url = _API_BASE.format(token=self._bot_token, method="sendPhoto")
            async with AsyncSession() as sess:
                try:
                    await sess.post(url, multipart=mp, timeout=60)
                finally:
                    mp.close()
        except Exception as exc:  # noqa: BLE001
            _log.warning("telegram_bot send_photo failed: %s", exc)
            await self._send(chat_id, caption)

    # ── Welcome / registry ──────────────────────────────────────────────
    async def _send_welcome(self, chat_id: int | str, user_id: int) -> None:
        await self._send(chat_id, _WELCOME_TEXT, reply_markup=self._main_menu_markup())

    async def _touch_user(self, user_id: int, username: str | None) -> None:
        try:
            from db.mongo import get_telegram_user_repo

            await get_telegram_user_repo().get_or_create(user_id, username)
        except Exception as exc:  # noqa: BLE001 — registry best-effort
            _log.debug("touch_user(%s) mongo failed: %s", user_id, exc)

    async def _require_access(self, user_id: int, chat_id: int | str) -> bool:
        """Check access; nếu bị chặn thì gửi join-prompt + trả False."""
        if await self._check_access(user_id):
            return True
        await self._deny_and_prompt(chat_id)
        return False

    # ── Lifecycle ───────────────────────────────────────────────────────
    def start(self) -> None:
        """Spawn long-poll task nếu enabled + có token. Idempotent."""
        if self.running:
            return
        if not self._enabled:
            _log.info("telegram_bot: disabled — not starting")
            return
        if not self._bot_token:
            _log.info("telegram_bot: no bot_token — not starting")
            return
        self._stop = False
        self._task = asyncio.create_task(self._run_loop(), name="telegram-bot-poll")
        _log.info("telegram_bot: long-poll task started")

    async def stop(self) -> None:
        """Dừng long-poll task + hủy watcher đang chờ kết quả job (graceful)."""
        self._stop = True
        # Hủy watcher job (không await kết quả job dở — bot tắt).
        for w in list(self._watchers):
            if not w.done():
                w.cancel()
        self._watchers.clear()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        _log.info("telegram_bot: stopped")

    async def restart(self) -> None:
        await self.stop()
        self.start()

    async def _run_loop(self) -> None:
        # Xoá webhook (nếu có) để getUpdates hoạt động — best-effort.
        try:
            await self._call("deleteWebhook", {"drop_pending_updates": False}, timeout=15)
        except TelegramBotError as exc:
            _log.debug("deleteWebhook: %s", exc)
        # Index Mongo — best-effort.
        try:
            from db.mongo import get_telegram_user_repo

            await get_telegram_user_repo().ensure_indexes()
        except Exception as exc:  # noqa: BLE001
            _log.debug("telegram_bot ensure_indexes: %s", exc)

        backoff = 1.0
        while not self._stop:
            try:
                updates = await self._call(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": _LONGPOLL_SECONDS,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout=_HTTP_TIMEOUT,
                )
                backoff = 1.0
                for up in updates or []:
                    uid = up.get("update_id")
                    if isinstance(uid, int):
                        self._offset = uid + 1
                    try:
                        await self._handle_update(up)
                    except Exception as exc:  # noqa: BLE001 — 1 update lỗi không dừng loop
                        _log.warning("telegram_bot handle_update error: %s", exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — network/409/API → backoff
                _log.warning("telegram_bot poll error: %s (retry in %.0fs)", exc, min(backoff, 30))
                try:
                    await asyncio.sleep(min(backoff, 30))
                except asyncio.CancelledError:
                    raise
                backoff *= 2


# ── Static texts ──────────────────────────────────────────────────────────
_WELCOME_TEXT = (
    "👋 <b>Welcome!</b>\n\n"
    "Everything works with the buttons below — no commands to remember.\n"
    "Tip: set <b>🌐 My proxy</b> first so your jobs run through <b>your</b> IP."
)

_MENU_TEXT = "📋 <b>Menu</b> — pick an action:"

_HELP_TEXT = (
    "<b>How it works</b> — just tap the buttons.\n\n"
    "🌐 <b>My proxy</b> — set your own proxy (only affects <b>your</b> jobs). "
    "Clear it to fall back to the admin's global proxy.\n\n"
    "⚙️ <b>Tasks</b> — tap one, then send the requested value; the result "
    "(link / QR / status) is posted right back here:\n"
    "• 🆕 Signup — register a ChatGPT account (+2FA)\n"
    "• 🔑 Get Session — session token from a combo\n"
    "• 🔗 Get Link — payment link\n"
    "• 💳 UPI QR — India Plus checkout QR\n"
    "• 💳 iDEAL QR — NL Plus checkout QR"
)

_PROXY_ASK_TEXT = (
    "Send me your proxy now, one line:\n"
    "<code>host:port</code> · <code>host:port:user:pass</code> · "
    "<code>scheme://user:pass@host:port</code>\n"
    "(<code>{SID}</code> template supported for sticky-session rotation)"
)


# ── Singleton ───────────────────────────────────────────────────────────
_bot_singleton: TelegramBot | None = None


def get_telegram_bot() -> TelegramBot:
    """Trả ``TelegramBot`` singleton (lazy-init)."""
    global _bot_singleton  # noqa: PLW0603
    if _bot_singleton is None:
        _bot_singleton = TelegramBot()
    return _bot_singleton


__all__ = ["TelegramBot", "TelegramBotError", "get_telegram_bot"]
