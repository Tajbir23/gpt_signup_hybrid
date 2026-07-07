"""MongoDB layer — CHỈ cho Telegram bot per-user data.

Jobs / session_results / settings VẪN nằm ở SQLite (``db/engine.py`` +
``db/repositories.py``). Module này chỉ quản lý:

  - 1 ``AsyncMongoClient`` singleton (pymongo async — motor đã deprecated).
  - ``TelegramUserRepository`` cho collection ``telegram_users`` (per-user
    proxy + registry + admin flag + lang).

Connection đọc env (giống pattern ``GSH_DB_PATH`` ở ``db/__init__.py``):
  - ``MONGODB_URI``  (default ``mongodb://localhost:27017``)
  - ``MONGODB_DB``   (default ``gpt_signup_hybrid``)

Lazy-connect: KHÔNG ping lúc import để web server vẫn start được kể cả khi
Mongo tạm thời chưa sẵn sàng (bot sẽ báo lỗi rõ khi thao tác thật). Fail-fast:
import pymongo thiếu → raise ngay với hướng dẫn cài.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

try:
    from pymongo import AsyncMongoClient
    from pymongo.errors import PyMongoError
except ImportError as exc:  # pragma: no cover — hướng dẫn cài rõ ràng
    raise ImportError(
        "pymongo>=4.9 chưa được cài — chạy `pip install 'pymongo[srv]>=4.9'` "
        "(bắt buộc cho Telegram bot MongoDB layer)."
    ) from exc


_DEFAULT_URI = "mongodb://localhost:27017"
_DEFAULT_DB = "gpt_signup_hybrid"

# Timeout chọn server ngắn (5s) — Mongo down thì thao tác fail nhanh, không treo
# bot loop. Bot caller phải wrap try/except PyMongoError.
_SERVER_SELECTION_TIMEOUT_MS = 5000

_client: "AsyncMongoClient | None" = None
_db: Any = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def get_mongo_uri() -> str:
    """URI từ env ``MONGODB_URI`` (rỗng/unset → default localhost)."""
    return (os.environ.get("MONGODB_URI") or "").strip() or _DEFAULT_URI


def get_mongo_db_name() -> str:
    """DB name từ env ``MONGODB_DB`` (rỗng/unset → default)."""
    return (os.environ.get("MONGODB_DB") or "").strip() or _DEFAULT_DB


def get_mongo_client() -> "AsyncMongoClient":
    """Trả ``AsyncMongoClient`` singleton (lazy-init, không kết nối ngay).

    Object client tạo được mà không cần event loop; kết nối thật xảy ra ở lần
    ``await`` đầu tiên (bind vào running loop lúc đó).
    """
    global _client  # noqa: PLW0603
    if _client is None:
        _client = AsyncMongoClient(
            get_mongo_uri(),
            serverSelectionTimeoutMS=_SERVER_SELECTION_TIMEOUT_MS,
            tz_aware=True,
        )
    return _client


def get_mongo_db() -> Any:
    """Trả handle database (``get_mongo_client()[MONGODB_DB]``)."""
    global _db  # noqa: PLW0603
    if _db is None:
        _db = get_mongo_client()[get_mongo_db_name()]
    return _db


async def ping_mongo() -> None:
    """Ping server — raise ``PyMongoError`` nếu không kết nối được.

    Dùng cho health-check / endpoint test. KHÔNG gọi lúc startup (để web boot
    được dù Mongo tạm chưa sẵn sàng).
    """
    await get_mongo_client().admin.command("ping")


async def close_mongo() -> None:
    """Đóng client (gọi lúc shutdown). Idempotent."""
    global _client, _db  # noqa: PLW0603
    if _client is not None:
        try:
            await _client.close()
        except Exception:  # noqa: BLE001 — shutdown best-effort
            pass
    _client = None
    _db = None


class TelegramUserRepository:
    """CRUD cho collection ``telegram_users`` (per-user proxy + registry).

    Document shape (``_id`` = telegram ``user_id`` — unique tự nhiên, khỏi cần
    index riêng)::

        {
          _id:        int,            # telegram user_id
          username:   str | None,
          proxy:      str | None,     # raw proxy line/template CHỈ cho user này
          is_admin:   bool,
          lang:       str,            # default "en"
          first_seen: datetime (UTC),
          last_seen:  datetime (UTC),
        }

    ``proxy`` lưu **raw line/template** (giống ProxyPool) — consumer PHẢI
    ``materialize_proxy`` trước khi feed curl_cffi/browser.
    """

    _COLL = "telegram_users"

    def __init__(self, db: Any = None) -> None:
        self._db = db if db is not None else get_mongo_db()

    @property
    def _coll(self) -> Any:
        return self._db[self._COLL]

    async def ensure_indexes(self) -> None:
        """Tạo index phụ (best-effort). ``_id`` đã unique sẵn."""
        await self._coll.create_index("is_admin")
        await self._coll.create_index("last_seen")

    async def get(self, user_id: int) -> dict | None:
        return await self._coll.find_one({"_id": int(user_id)})

    async def get_or_create(self, user_id: int, username: str | None = None) -> dict:
        """Upsert: cập nhật ``last_seen`` (+ username nếu có), set default lần đầu."""
        now = _utcnow()
        set_fields: dict[str, Any] = {"last_seen": now}
        if username:
            set_fields["username"] = username
        await self._coll.update_one(
            {"_id": int(user_id)},
            {
                "$set": set_fields,
                "$setOnInsert": {
                    "proxy": None,
                    "is_admin": False,
                    "lang": "en",
                    "first_seen": now,
                },
            },
            upsert=True,
        )
        doc = await self._coll.find_one({"_id": int(user_id)})
        assert doc is not None  # vừa upsert → chắc chắn tồn tại
        return doc

    async def set_proxy(self, user_id: int, proxy: str | None) -> None:
        """Set/clear per-user proxy (raw line/template). ``None`` = clear."""
        await self._coll.update_one(
            {"_id": int(user_id)},
            {"$set": {"proxy": proxy, "last_seen": _utcnow()}},
            upsert=True,
        )

    async def get_proxy(self, user_id: int) -> str | None:
        doc = await self._coll.find_one({"_id": int(user_id)}, {"proxy": 1})
        return (doc or {}).get("proxy")

    async def clear_proxy(self, user_id: int) -> None:
        await self.set_proxy(user_id, None)

    async def set_admin(self, user_id: int, is_admin: bool) -> None:
        await self._coll.update_one(
            {"_id": int(user_id)},
            {"$set": {"is_admin": bool(is_admin)}},
            upsert=True,
        )

    async def is_admin(self, user_id: int) -> bool:
        doc = await self._coll.find_one({"_id": int(user_id)}, {"is_admin": 1})
        return bool((doc or {}).get("is_admin"))

    async def set_lang(self, user_id: int, lang: str) -> None:
        await self._coll.update_one(
            {"_id": int(user_id)},
            {"$set": {"lang": lang}},
            upsert=True,
        )

    async def list_users(self, limit: int = 500) -> list[dict]:
        cursor = self._coll.find().sort("last_seen", -1).limit(int(limit))
        return [doc async for doc in cursor]

    async def count(self) -> int:
        return await self._coll.count_documents({})


# ── Singleton ────────────────────────────────────────────────────────────
_repo_singleton: "TelegramUserRepository | None" = None


def get_telegram_user_repo() -> TelegramUserRepository:
    """Trả ``TelegramUserRepository`` singleton (lazy-init)."""
    global _repo_singleton  # noqa: PLW0603
    if _repo_singleton is None:
        _repo_singleton = TelegramUserRepository()
    return _repo_singleton


__all__ = [
    "AsyncMongoClient",
    "PyMongoError",
    "TelegramUserRepository",
    "close_mongo",
    "get_mongo_client",
    "get_mongo_db",
    "get_mongo_db_name",
    "get_mongo_uri",
    "get_telegram_user_repo",
    "ping_mongo",
]
