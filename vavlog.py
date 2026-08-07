"""
📒 VAVLOG v1.1 — Wave Log (매매 복기 로그 + 🔁 9일의 루프 프로세스 채점)
==========================================
설계: 림빅(결정) × 채피(스펙) × 써니(구현) · 2026.06.15
원칙:
  - 삭제 = 기록. 보유에서 빼는 순간 복기 데이터로 남는다.
  - 실측 우선: 매도가·수량·세후손익은 사용자 입력(토스 실거래).
    세전손익·손익률·보유기간·Rule위반은 서버에서 계산(추측 금지).
  - 영구 저장: Supabase REST (service_role 키, Railway 환경변수). httpx 사용 — 추가 의존성 0.
  - 독립 모듈: 기존 엔진/함수 미수정. main_safe.py는 include_router 2줄만 추가.

연결 (main_safe.py 어디든 app 정의 이후에 2줄):
    from vavlog import router as vavlog_router
    app.include_router(vavlog_router)

환경변수 (Railway):
    SUPABASE_URL, SUPABASE_KEY (service_role)

엔드포인트:
    POST /vavlog          청산 기록 저장
    GET  /vavlog          매매일지 (최신순)
    GET  /vavlog/stats    복기 통계 (?month=YYYY-MM 선택)
"""
from __future__ import annotations
import os
from datetime import date
from typing import Optional

import httpx
from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/vavlog", tags=["vavlog"])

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


class VavlogEntry(BaseModel):
    code: str
    name: Optional[str] = None
    entry_date: Optional[str] = None     # 'YYYY-MM-DD' (담기 시점)
    exit_date:  Optional[str] = None     # 'YYYY-MM-DD' (청산 시점)
    buy_price:  Optional[float] = None
    sell_price: Optional[float] = None
    qty:        Optional[float] = None
    pnl_net:    Optional[float] = None    # 세후 실현손익 (토스 영수증 실측, 선택)
    exit_reason:   Optional[str] = None   # 목표가도달/손절/Judge경고/시스템종료/수동익절/기타
    entry_reason:  Optional[str] = None
    planned_stop:  Optional[float] = None # 진입 시 계획 STOP (스냅샷)
    entry_grade:   Optional[str] = None   # 진입 스냅샷
    entry_rr:      Optional[float] = None
    entry_score:   Optional[float] = None
    entry_verdict: Optional[str] = None
    emotion:       Optional[str] = None   # 자신감/중립/불안/조급 (선택)
    source: str = "hub"
    # ── 🔁 9일의 루프 v1.0 — 프로세스 채점 (2026.07 · 결과가 아니라 과정을 채점한다)
    step_engine:   Optional[bool] = None  # ①엔진 발굴
    step_mri:      Optional[bool] = None  # ②Judge MRI
    step_chart:    Optional[bool] = None  # ③차트 위치
    step_supply:   Optional[bool] = None  # ④수급/거래량
    step_chappy:   Optional[bool] = None  # ⑤채피 의견
    step_sunny:    Optional[bool] = None  # ⑥써니 데이터 확인
    step_limvic:   Optional[bool] = None  # ⑦림빅 최종판단
    stop_preset:   Optional[bool] = None  # ⑧손절선 사전 설정 — 미입력 시 planned_stop 실측으로 자동 도출
    stop_kept:     Optional[bool] = None  # 손절 준수 — 미입력 시 실측 교차검증으로 자동 도출
    emotion_trade: Optional[bool] = None  # 감정매매 여부 — 자기신고 (자동 도출 없음: 마음은 실측 불가)

    # ── 🛡️ DAY-TRADE CONSTITUTION v1.0 (2026.08 · Article 5/6) ──────────
    # DAY_TRADE 진입 시 planned_stop + invalidation_reason 없으면 DB CHECK 제약이 저장 자체를 막는다.
    strategy_type:       str = "SWING"        # "DAY_TRADE" / "SWING" / "POSITION"
    invalidation_reason: Optional[str] = None # Article 5-A: 가설 무효화 조건 (DAY_TRADE 필수)
    stop_triggered:      Optional[bool] = None # Article 5-C: 손절 조건이 실제로 발동했는가
    cash_by_close:       Optional[bool] = None # Article 5-D: 장 종료 전 전량 청산했는가
    overnight_violation: Optional[bool] = None # Article 5-D: DAY_TRADE인데 오버나이트 위반
    profit_taken:        Optional[bool] = None # Article 5-E: 선택 필드 — 성공 판정 필수조건 아님
    bull_thesis:         Optional[str] = None  # Article 5-F: GLADSHEIM BULL 논거 스냅샷
    bear_thesis:         Optional[str] = None  # Article 5-F: GLADSHEIM BEAR 논거 스냅샷
    trader_verdict:      Optional[str] = None  # Article 5-F: Trader 종합 판정 스냅샷
    glad_decision_time:  Optional[str] = None  # Article 5-F: GLADSHEIM 최종판정 시각 (ISO)
    entry_delay_sec:     Optional[int] = None  # glad_decision_time → 실제 진입까지 지연(초)
    mfe:                 Optional[float] = None # Max Favorable Excursion
    mae:                 Optional[float] = None # Max Adverse Excursion
    limbik_note:         Optional[str] = None  # 림빅 복기 메모
    lesson:              Optional[str] = None  # 이번 거래에서 얻은 교훈


def _enrich(e: VavlogEntry) -> dict:
    """세전손익·손익률·보유기간·Rule위반 = 서버 실측 계산. 세후는 사용자 입력 그대로."""
    row = e.dict()
    pnl_gross = pnl_pct = None
    if e.buy_price and e.sell_price and e.qty:
        pnl_gross = round((e.sell_price - e.buy_price) * e.qty)
        pnl_pct = round((e.sell_price - e.buy_price) / e.buy_price * 100, 2)
    row["pnl_gross"] = pnl_gross
    row["pnl_pct"] = pnl_pct

    if e.entry_date and e.exit_date:
        try:
            row["hold_days"] = (date.fromisoformat(e.exit_date)
                                - date.fromisoformat(e.entry_date)).days
        except Exception:
            pass

    # Rule 위반 교차검증(실측, 자기기록 왜곡 방지)
    rv = False
    # ① 계획 STOP 이하로 떨어져 청산했는데 사유가 '손절'이 아니면 의심
    if (e.planned_stop and e.sell_price
            and e.sell_price <= e.planned_stop and (e.exit_reason or "") != "손절"):
        rv = True
    # ② '수동익절'이라 했는데 실제론 손실 = 라벨과 결과 불일치
    if (e.exit_reason or "") == "수동익절" and pnl_gross is not None and pnl_gross < 0:
        rv = True
    row["rule_violation"] = rv

    # ── 🔁 9일의 루프 — 실측 우선 자동 도출 (자기기록 왜곡 방지, 기존 철학 그대로)
    # ⑧손절선 사전 설정: 체크박스가 아니라 planned_stop 존재 여부가 곧 증거
    if e.stop_preset is None:
        row["stop_preset"] = e.planned_stop is not None
    # 손절 준수: 계획 STOP과 실제 청산의 교차검증 (명시 입력 시 존중)
    if e.stop_kept is None and e.planned_stop and e.sell_price:
        if e.sell_price <= e.planned_stop:
            row["stop_kept"] = (e.exit_reason or "") == "손절"   # 이탈했는데 손절 아님 = 미준수
        else:
            row["stop_kept"] = True                              # STOP 위에서 청산 = 준수
    # ⚠️ process_score는 DB generated column — 절대 전송하지 않는다 (점수는 8칸의 합으로만 존재)
    row.pop("process_score", None)
    return row


@router.post("")
async def vavlog_save(e: VavlogEntry):
    """청산 기록 저장 (삭제=기록). 반환: 계산된 세전손익·손익률·Rule위반."""
    if not _ready():
        return {"ok": False, "reason": "Supabase 미설정 (SUPABASE_URL/KEY)"}
    row = _enrich(e)
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(
                f"{SUPABASE_URL}/rest/v1/{TABLE}",
                headers={**_headers(), "prefer": "return=representation"},
                json=row,
            )
            r.raise_for_status()
            saved = r.json()
        saved_row = saved[0] if isinstance(saved, list) and saved else saved
        return {
            "ok": True,
            "saved": saved_row,
            "pnl_gross": row["pnl_gross"],
            "pnl_pct": row["pnl_pct"],
            "rule_violation": row["rule_violation"],
            "process_score": (saved_row or {}).get("process_score"),   # 🔁 이번 매매 과정 점수 /8 (DB 자동계산)
        }
    except Exception as ex:
        return {"ok": False, "reason": f"{type(ex).__name__}: {ex}"}


@router.get("")
async def vavlog_list(limit: int = 200):
    """매매일지 — 최신순 전체."""
    if not _ready():
        return {"ok": False, "reason": "Supabase 미설정", "rows": []}
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(
                f"{SUPABASE_URL}/rest/v1/{TABLE}",
                headers=_headers(),
                params={
                    "select": "*",
                    "order": "exit_date.desc,created_at.desc",
                    "limit": str(limit),
                },
            )
            r.raise_for_status()
            return {"ok": True, "rows": r.json()}
    except Exception as ex:
        return {"ok": False, "reason": f"{type(ex).__name__}: {ex}", "rows": []}


@router.get("/stats")
async def vavlog_stats(month: Optional[str] = None):
    """복기 통계 — 승률·평균익절/손절·실측손익비·Rule준수율·최고/최악.
    month='YYYY-MM' 주면 그 달만, 없으면 전체."""
    if not _ready():
        return {"ok": False, "reason": "Supabase 미설정"}
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(
                f"{SUPABASE_URL}/rest/v1/{TABLE}",
                headers=_headers(),
                params={"select": "*", "order": "exit_date.desc"},
            )
            r.raise_for_status()
            rows = r.json()
    except Exception as ex:
        return {"ok": False, "reason": f"{type(ex).__name__}: {ex}"}

    if month:
        rows = [x for x in rows if (x.get("exit_date") or "").startswith(month)]
    closed = [x for x in rows if x.get("pnl_gross") is not None]
    n = len(closed)
    if not n:
        return {"ok": True, "n": 0, "month": month}

    wins = [x for x in closed if x["pnl_gross"] > 0]
    losses = [x for x in closed if x["pnl_gross"] < 0]

    def _avg(xs, k):
        v = [x[k] for x in xs if x.get(k) is not None]
        return round(sum(v) / len(v), 2) if v else None

    avg_win, avg_loss = _avg(wins, "pnl_pct"), _avg(losses, "pnl_pct")
    best = max(closed, key=lambda x: x["pnl_gross"])
    worst = min(closed, key=lambda x: x["pnl_gross"])
    rule_ok = sum(1 for x in closed if not x.get("rule_violation"))
    proc = [x["process_score"] for x in closed if x.get("process_score") is not None]

    return {
        "ok": True,
        "month": month,
        "n": n,
        "avg_process": round(sum(proc) / len(proc), 2) if proc else None,   # 🔁 과정 점수 /8
        "winrate": round(len(wins) / n * 100, 1),
        "realized_pnl": sum(x["pnl_gross"] for x in closed),
        "avg_win_pct": avg_win,
        "avg_loss_pct": avg_loss,
        "rr_realized": round(abs(avg_win / avg_loss), 2) if (avg_win and avg_loss) else None,
        "rule_adherence": round(rule_ok / n * 100, 1),   # Rule 준수율(%)
        "best":  {"name": best.get("name"),  "pnl": best["pnl_gross"]},
        "worst": {"name": worst.get("name"), "pnl": worst["pnl_gross"]},
    }
