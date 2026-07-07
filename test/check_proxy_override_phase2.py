"""Phase 2a smoke — per-user proxy override mechanism (Telegram bot).

Chạy:
    python test/check_proxy_override_phase2.py

Env này KHÔNG cài fastapi/curl_cffi/camoufox nên KHÔNG import được manager.py
(top-level import nặng). Verify gồm:
  1. Compile-check manager.py + ideal_manager.py (bắt lỗi cú pháp edit).
  2. proxy_format.materialize_proxy contract (nền tảng override).
  3. Source-assertion: override hook + dataclass field + add_jobs param có mặt
     ở đúng chỗ cho cả 4 flow (reg/upi/ideal/link).
"""
from __future__ import annotations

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


def _src(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


# ── 1. Compile-check ─────────────────────────────────────────────────────
def _compile(rel: str):
    path = ROOT / rel
    compile(path.read_text(encoding="utf-8"), str(path), "exec")


# ── 2. proxy_format contract (nền override) ─────────────────────────────
def _load_proxy_format():
    web_dir = ROOT / "web"
    web_pkg = types.ModuleType("web")
    web_pkg.__path__ = [str(web_dir)]
    sys.modules["web"] = web_pkg
    spec = importlib.util.spec_from_file_location(
        "web.proxy_format", web_dir / "proxy_format.py"
    )
    pf = importlib.util.module_from_spec(spec)
    sys.modules["web.proxy_format"] = pf
    spec.loader.exec_module(pf)
    return pf


def _materialize_contract():
    pf = _load_proxy_format()
    # host:port → http://host:port
    assert pf.materialize_proxy("1.2.3.4:8080") == "http://1.2.3.4:8080"
    # host:port:user:pass → creds encoded
    assert pf.materialize_proxy("1.2.3.4:8080:u:p") == "http://u:p@1.2.3.4:8080"
    # {SID} template → thay bằng cùng 1 sid (không còn placeholder)
    out = pf.materialize_proxy("h:1:user-{SID}:pass")
    assert "{SID}" not in out and "{sid}" not in out and out.startswith("http://user-")
    # format rác → ValueError (override sẽ fallback, không crash)
    try:
        pf.materialize_proxy("garbage")
        raise AssertionError("expected ValueError for 'garbage'")
    except ValueError:
        pass


# ── 3. Source-assertion: override wiring hiện diện ──────────────────────
def _manager_helpers_present():
    src = _src("web/manager.py")
    assert "def _job_proxy_override(job)" in src
    assert "def _resolve_override_proxy(job, log)" in src


def _reg_and_link_use_override():
    src = _src("web/manager.py")
    # reg._resolve_proxy_for_job + link._begin_job_proxy đều gọi helper.
    assert src.count("_resolve_override_proxy(job, log)") >= 2, (
        "override phải được gọi ở cả reg._resolve_proxy_for_job và link._begin_job_proxy"
    )


def _upi_worker_uses_override():
    src = _src("web/manager.py")
    assert "_override = _job_proxy_override(job)" in src
    assert "raw_pool = [_override]" in src
    assert "raw_pool = [_ov]" in src  # cycle re-login path


def _ideal_worker_uses_override():
    src = _src("web/ideal_manager.py")
    assert 'getattr(job, "proxy_override", None)' in src
    assert "raw_pool = [_override]" in src
    assert "raw_pool = [_ov]" in src


def _dataclass_fields_present():
    m = _src("web/manager.py")
    # Job/SessionJob/LinkJob/UpiJob — 4 dataclass có field.
    assert m.count("proxy_override: str | None = None") >= 4, (
        f"cần >=4 dataclass có proxy_override, thấy {m.count('proxy_override: str | None = None')}"
    )
    i = _src("web/ideal_manager.py")
    assert "proxy_override: str | None = None" in i  # IdealJob


def _add_jobs_accept_param():
    m = _src("web/manager.py")
    # reg/session/link/upi add_jobs (+ _parse_combo) nhận proxy_override.
    assert m.count("proxy_override: str | None = None, source: str = \"web\"") >= 4, (
        f"cần >=4 add_jobs/param nhận proxy_override+source, thấy "
        f"{m.count('proxy_override: str | None = None, source: str = ' + chr(34) + 'web' + chr(34))}"
    )
    i = _src("web/ideal_manager.py")
    assert 'proxy_override: str | None = None, source: str = "web"' in i


def _add_jobs_set_on_job():
    m = _src("web/manager.py")
    # Sau khi construct job → gán field (reg/session/link/upi).
    assert m.count("job.proxy_override = proxy_override") >= 4
    i = _src("web/ideal_manager.py")
    assert "job.proxy_override = proxy_override" in i


def main() -> int:
    print("=== Phase 2a: per-user proxy override ===", flush=True)
    for rel in ("web/manager.py", "web/ideal_manager.py"):
        _check(f"compile {rel}", lambda rel=rel: _compile(rel))
    _check("proxy_format materialize contract", _materialize_contract)
    _check("manager override helpers present", _manager_helpers_present)
    _check("reg + link use override", _reg_and_link_use_override)
    _check("upi worker uses override", _upi_worker_uses_override)
    _check("ideal worker uses override", _ideal_worker_uses_override)
    _check("dataclass fields present", _dataclass_fields_present)
    _check("add_jobs accept proxy_override param", _add_jobs_accept_param)
    _check("add_jobs set field on job", _add_jobs_set_on_job)
    print(f"\n=== {PASSED} passed, {FAILED} failed ===", flush=True)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
