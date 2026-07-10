# ══════════════════════════════════════════════════════════════════════════════
# 🔁 DRAUPNIR LOOP v1.0 — 9일의 루프 · 프로세스 채점 (독립 모듈)
#    채피 설계 × 써니 구현 × 림빅 실행 · 2026.07
#
#    철학: 결과를 채점하지 않는다. 과정을 채점한다.
#          매일 화면 = 프로세스 점수만 (수익률 없음 — 구조적으로 불가능)
#          분기 화면 = 그때만 수익률을 본다
#
#    데이터: vavlog 테이블 (8칸 체크 + 규율지표 2개 · process_score는 DB 자동계산)
#    뷰:    loop_daily_process (pnl 컬럼 자체가 없음) / loop_quarterly
#
#    main.py 연결 (2줄):
#        from draupnir_loop import loop_router
#        app.include_router(loop_router)
# ══════════════════════════════════════════════════════════════════════════════
import os
import httpx
from fastapi import APIRouter, Request

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

loop_router = APIRouter(prefix="/loop", tags=["draupnir_loop"])

def _hd():
    return {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}

# 채점/규율 필드 화이트리스트 — 이 외 컬럼은 이 라우터로 절대 수정 불가
_MARK_FIELDS = {
    "step_engine", "step_mri", "step_chart", "step_supply",
    "step_chappy", "step_sunny", "step_limvic", "stop_preset",
    "stop_kept", "emotion_trade",
}

@loop_router.get("/daily")
async def loop_daily(n: int = 30):
    """매일 보는 화면 — 프로세스 점수만. 수익률은 뷰에 컬럼 자체가 없다."""
    if not (SUPABASE_URL and SUPABASE_KEY):
        return {"ok": False, "reason": "no_supabase_env"}
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            res = await c.get(f"{SUPABASE_URL}/rest/v1/loop_daily_process",
                              headers=_hd(), params={"limit": str(max(1, min(n, 100)))})
        rows = res.json()
        scored = [r for r in rows if r.get("process_score") is not None]
        avg = round(sum(r["process_score"] for r in scored) / len(scored), 2) if scored else None
        return {"ok": True, "count": len(rows), "avg_process": avg, "entries": rows,
                "note": "결과가 아니라 과정을 채점한다 — 수익률은 분기에만 봅니다."}
    except Exception as e:
        return {"ok": False, "reason": str(e)[:120]}

@loop_router.get("/quarter")
async def loop_quarter():
    """분기 화면 — 여기서만 수익률을 본다. 프로세스 평균과 나란히."""
    if not (SUPABASE_URL and SUPABASE_KEY):
        return {"ok": False, "reason": "no_supabase_env"}
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            res = await c.get(f"{SUPABASE_URL}/rest/v1/loop_quarterly", headers=_hd())
        return {"ok": True, "quarters": res.json(),
                "note": "프로세스 점수가 오르면 수익은 따라온다 — 순서를 바꾸지 않는다."}
    except Exception as e:
        return {"ok": False, "reason": str(e)[:120]}

@loop_router.get("/mark/{trade_id}")
async def loop_mark(trade_id: int, request: Request):
    """체크칸 기록 — 예: /loop/mark/17?step_mri=1&step_chart=1&stop_preset=1
    값: 1/true = 체크, 0/false = 해제. process_score는 DB가 자동 재계산."""
    if not (SUPABASE_URL and SUPABASE_KEY):
        return {"ok": False, "reason": "no_supabase_env"}
    patch = {}
    for k, v in request.query_params.items():
        if k in _MARK_FIELDS:
            patch[k] = str(v).lower() in ("1", "true", "y", "yes", "o")
    if not patch:
        return {"ok": False, "reason": "no_valid_fields",
                "fields": sorted(_MARK_FIELDS)}
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            res = await c.patch(
                f"{SUPABASE_URL}/rest/v1/vavlog",
                headers={**_hd(), "Content-Type": "application/json",
                         "Prefer": "return=representation"},
                params={"id": f"eq.{trade_id}",
                        "select": "id,name,process_score,stop_kept,emotion_trade"},
                json=patch,
            )
        rows = res.json()
        if not rows:
            return {"ok": False, "reason": "trade_not_found", "id": trade_id}
        return {"ok": True, "updated": patch, "row": rows[0]}
    except Exception as e:
        return {"ok": False, "reason": str(e)[:120]}
