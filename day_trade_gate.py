"""
🛡️ DAY TRADE GATE v1.0 — TRINITY DAY-TRADE CONSTITUTION Article 5 구현
==========================================================
설계: 림빅(결정) × 채피(스펙) × 써니(구현) · 2026.08

원칙 ("익절은 선택 · 손절 및 당일 현금화는 필수"):
  - Article 5-A: 손절가/무효화 조건 없는 DAY_TRADE는 ACT/BUY 확정 불가 (UI 사전 차단)
                 → 실제 저장 차단은 Supabase CHECK 제약(vavlog_day_trade_entry_gate)이 이미 담당.
                   이 라우터의 /precheck 는 "저장 전에 미리 알려주는" UX용 게이트.
  - Article 5-D: DAY_TRADE 포지션은 장 종료 전 position_qty=0 필요.
                 → KIS 실제 잔고와 대조해서 미청산 위반을 감지.

독립 모듈: 기존 엔진/함수 미수정. main_safe.py는 아래 4줄만 추가.

연결 (main_safe.py, app = FastAPI(...) 이후 아무 곳):
    from day_trade_gate import router as gate_router, set_kis_hooks
    app.include_router(gate_router)
    # 기존 AUTO 라우터의 KIS 함수를 그대로 재사용 (새 KIS 연동 없음)
    set_kis_hooks(get_token=_get_auto_token, fetch_holdings=_fetch_kis_holdings)

환경변수 (Railway, vavlog.py와 동일 — 이미 설정되어 있음):
    SUPABASE_URL, SUPABASE_KEY (service_role)

엔드포인트:
    POST /gate/day_trade/precheck   진입 전 Gate — 손절가/무효화 조건 검증 (저장 전 UX용)
    GET  /gate/day_trade/open       현재 미청산 DAY_TRADE 포지션 목록 (vavlog: exit_date is null)
    GET  /gate/day_trade/close_scan 장 종료 전 스캔 — KIS 실잔고 대조 → 위반 후보 반환 (기록은 안 함)
    POST /gate/day_trade/close_ack  스캔 결과를 vavlog에 cash_by_close/overnight_violation 기록
"""
from __future__ import annotations
import os
from typing import Optional, Callable, Awaitable

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter(prefix="/gate/day_trade", tags=["day_trade_gate"])

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
TABLE = "vavlog"


def _ready() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY)


def _headers() -> dict:
    return {
        "apikey": SUPABASE_KEY,
        "authorization": f"Bearer {SUPABASE_KEY}",
        "content-type": "application/json",
    }


# ── KIS 훅 — main_safe.py의 기존 함수를 주입받는다 (새 KIS 연동 없음) ──────
_get_token: Optional[Callable[[], Awaitable[str]]] = None
_fetch_holdings: Optional[Callable[[str], Awaitable[dict]]] = None


def set_kis_hooks(get_token: Callable[[], Awaitable[str]],
                   fetch_holdings: Callable[[str], Awaitable[dict]]) -> None:
    """main_safe.py에서 호출: 기존 _get_auto_token / _fetch_kis_holdings 를 그대로 전달."""
    global _get_token, _fetch_holdings
    _get_token = get_token
    _fetch_holdings = fetch_holdings


def _kis_ready() -> bool:
    return _get_token is not None and _fetch_holdings is not None


# ── Article 5-A: 진입 전 Gate (UX용 사전 검증) ─────────────────────────────
class PrecheckPayload(BaseModel):
    strategy_type: str                       # "DAY_TRADE" / "SWING" / "POSITION"
    planned_stop: Optional[float] = None
    invalidation_reason: Optional[str] = None


@router.post("/precheck")
async def day_trade_precheck(p: PrecheckPayload):
    """
    ACT/BUY 확정 버튼을 누르기 '전에' 프론트에서 호출.
    DAY_TRADE인데 손절가/무효화 조건이 비어 있으면 ok=False.
    (실제 DB 저장 차단은 Supabase CHECK 제약이 이미 하고 있음 — 이건 그 전에 UX로 먼저 막는 것)
    """
    if p.strategy_type != "DAY_TRADE":
        return {"ok": True, "gate": "N/A", "reason": "DAY_TRADE 아님 — Constitution Gate 미적용"}

    missing = []
    if p.planned_stop is None:
        missing.append("planned_stop(손절가)")
    if not p.invalidation_reason:
        missing.append("invalidation_reason(무효화 조건)")

    if missing:
        return {
            "ok": False,
            "gate": "BLOCKED",
            "article": "5-A",
            "reason": f"DAY_TRADE 진입 불가 — 누락: {', '.join(missing)}",
        }
    return {"ok": True, "gate": "PASS", "article": "5-A"}


# ── Article 5-D: 당일 현금화 Gate ──────────────────────────────────────────
async def _vavlog_open_day_trades() -> list:
    """vavlog에서 아직 안 닫힌(exit_date is null) DAY_TRADE 행만 조회."""
    if not _ready():
        return []
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(
            f"{SUPABASE_URL}/rest/v1/{TABLE}",
            headers=_headers(),
            params={
                "select": "id,code,name,entry_date,planned_stop,invalidation_reason",
                "strategy_type": "eq.DAY_TRADE",
                "exit_date": "is.null",
            },
        )
        r.raise_for_status()
        return r.json()


@router.get("/open")
async def day_trade_open_positions():
    """현재 미청산 DAY_TRADE 목록 — 장 종료 전 체크리스트로 쓰기 좋음."""
    if not _ready():
        return {"ok": False, "reason": "Supabase 미설정", "rows": []}
    try:
        rows = await _vavlog_open_day_trades()
        return {"ok": True, "count": len(rows), "rows": rows}
    except Exception as ex:
        return {"ok": False, "reason": f"{type(ex).__name__}: {ex}", "rows": []}


@router.get("/close_scan")
async def day_trade_close_scan():
    """
    장 종료 전 스캔: vavlog상 미청산 DAY_TRADE 종목들의 KIS 실제 보유수량을 대조.
    - KIS 잔고가 없거나 KIS_AUTO_ACCOUNT 미설정이면 '수동 체크 필요'로 명시 반환.
    - 여기서는 기록하지 않음(읽기 전용) — 확정은 /close_ack 로.
    """
    if not _ready():
        return {"ok": False, "reason": "Supabase 미설정"}

    try:
        open_rows = await _vavlog_open_day_trades()
    except Exception as ex:
        return {"ok": False, "reason": f"vavlog 조회 실패: {type(ex).__name__}: {ex}"}

    if not open_rows:
        return {"ok": True, "mode": "auto" if _kis_ready() else "manual",
                "violations": [], "clear": [], "note": "미청산 DAY_TRADE 없음"}

    if not _kis_ready():
        # KIS 훅 미연결 — 수동 체크 폴백 (요청하신 대로: 새 연동 만들지 않고 이렇게 처리)
        return {
            "ok": True,
            "mode": "manual",
            "note": "KIS 훅 미연결 — main_safe.py에서 set_kis_hooks() 호출 필요. 지금은 목록만 반환하니 수동으로 대조하세요.",
            "open_positions": open_rows,
        }

    try:
        token = await _get_token()
        holdings = await _fetch_holdings(token)  # {"005930": 100, ...}
    except Exception as ex:
        return {"ok": False, "reason": f"KIS 잔고조회 실패: {type(ex).__name__}: {ex}",
                "mode": "manual", "open_positions": open_rows}

    violations, clear = [], []
    for row in open_rows:
        code = row.get("code")
        qty = holdings.get(code, 0)
        if qty > 0:
            violations.append({**row, "kis_qty": qty})
        else:
            clear.append({**row, "kis_qty": 0})

    return {
        "ok": True,
        "mode": "auto",
        "violations": violations,   # KIS에 아직 남아있음 = Article 5-D 위반 후보
        "clear": clear,             # KIS 잔고 0 = 정상 청산
    }


class CloseAck(BaseModel):
    id: int                 # vavlog row id
    cash_by_close: bool
    overnight_violation: bool = False


@router.post("/close_ack")
async def day_trade_close_ack(a: CloseAck):
    """close_scan 결과를 확정 기록 — vavlog 해당 행에 cash_by_close/overnight_violation PATCH."""
    if not _ready():
        raise HTTPException(status_code=500, detail="Supabase 미설정")
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.patch(
                f"{SUPABASE_URL}/rest/v1/{TABLE}",
                headers={**_headers(), "prefer": "return=representation"},
                params={"id": f"eq.{a.id}"},
                json={
                    "cash_by_close": a.cash_by_close,
                    "overnight_violation": a.overnight_violation,
                },
            )
            r.raise_for_status()
            saved = r.json()
        return {"ok": True, "saved": saved[0] if saved else None}
    except Exception as ex:
        return {"ok": False, "reason": f"{type(ex).__name__}: {ex}"}
