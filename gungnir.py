# ══════════════════════════════════════════════════════════════════════════════
# 🔱 GUNGNIR v0.2 — One Stock Memory Engine · 9 Rings + Today Focus (독립 모듈)
#    채피(GPT) 설계 × 써니(Claude) 구현 × 림빅 최종결정 · 2026.07.03
#
#    철학:  "시장을 예측하지 않는다. 시장을 관찰한다."
#           드라우프니르 = 발견 / 궁미르 = 오늘 고른 한 종목 현미경 / 판단 = 림빅
#
#    원칙 (judge_history.py와 동일):
#    1. 본체 무중단 — 이 모듈이 죽어도 main은 정상 (try/except 격리)
#    2. 가짜 데이터 금지 — 조회 실패 시 알람 스킵, 로그만
#    3. 알람은 상태 전환 시 1회만 (반복 금지 — 쿨다운 내장)
#    4. 매매 지시 없음 — 모든 알람 말미 "판단은 림빅이 합니다."
#    5. KIS_MODE=real 전제 (mock이면 관찰 안 함)
#
#    v0.1 알람 4종 (전부 기존 데이터로 즉시 작동):
#      ① VOL_SURGE   거래량 20일 평균 대비 2.0배/3.0배 돌파 (각 1일 1회)
#      ② MA20_CROSS  현재가의 20일선 돌파/이탈 (전환 순간 1회)
#      ③ SUPPLY_FLIP 외인+기관 순매수↔순매도 전환 (전환 순간 1회)
#      ④ ANOMALY     거래량 없이 상승 (+2% 이상 & 거래량비 0.8 미만 · 1일 1회)
#    v0.2 예정: 눌림 38.2% · 5분봉 고점 갱신 · 장중 상태 Volume/Supabase 영속화
#
#    장중 상태(오늘의 알람 목록)는 메모리 보관 — 재배포 시 증발 허용(v0.1).
#    단, 장 마감 요약은 Supabase gungnir_daily에 영구 저장.
# ══════════════════════════════════════════════════════════════════════════════
"""
Supabase 테이블 DDL (한 번만 실행 — SQL Editor):

create table if not exists gungnir_daily (
    id          bigint generated always as identity primary key,
    snap_date   date        not null,
    code        text        not null,
    name        text,
    alarm_count int,
    alarms      jsonb,
    memo        text,
    created_at  timestamptz default now(),
    unique (snap_date, code)
);
create index if not exists idx_gungnir_daily_code on gungnir_daily (code, snap_date);

필요 환경변수: SUPABASE_URL / SUPABASE_KEY (judge_history와 동일 — 이미 설정됨)

main.py 연결 (배포본에 이 블록만 추가):

    # 파일 상단 import 근처
    from gungnir import register_gungnir, gungnir_loop, gungnir_router
    app.include_router(gungnir_router)

    # start_scheduler() 안, sentinel_loop 밑에
    register_gungnir(
        fetch_price=fetch_price,
        fetch_daily_rows=_wave_fetch_daily_rows,
        get_token=get_token,
        supply_flow=supply_flow,
        send_telegram=send_telegram,
        tg_token=TG_IGNITION_TOKEN,
        tg_chat_id=TG_IGNITION_CHAT_ID,
        kst=KST,
        kis_mode=KIS_MODE,
    )
    asyncio.create_task(gungnir_loop())
"""

import os
import json
import asyncio
import httpx
from datetime import datetime
from fastapi import APIRouter

# ── 환경변수 ────────────────────────────────────────────────────────────────
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
GUNGNIR_INTERVAL_SEC = int(os.environ.get("GUNGNIR_INTERVAL_SEC", "120"))  # 관찰 주기

gungnir_router = APIRouter(prefix="/gungnir", tags=["gungnir"])

# ── 의존성 (main.py에서 주입 — judge_history/wave_alert와 동일 패턴) ─────────
_dep = {}

def register_gungnir(*, fetch_price, fetch_daily_rows, get_token, supply_flow,
                     send_telegram, tg_token, tg_chat_id, kst, kis_mode):
    _dep.update(
        fetch_price=fetch_price, fetch_daily_rows=fetch_daily_rows,
        get_token=get_token, supply_flow=supply_flow,
        send_telegram=send_telegram, tg_token=tg_token, tg_chat_id=tg_chat_id,
        kst=kst, kis_mode=kis_mode,
    )
    print("[GUNGNIR] 🔱 의존성 주입 완료")

# ── 상태 ─────────────────────────────────────────────────────────────────────
_g = {
    "enabled": True,
    "focus_code": None,      # 오늘의 궁미르 종목
    "focus_name": "",
    "focus_date": None,      # 지정한 날짜 (당일만 유효 — 다음날 재지정)
    "alarms": [],            # 오늘 발생한 알람 [{time,type,msg}]
    "memo": "",              # 림빅 한 줄 메모 (EOD 저장에 포함)
    "checks_today": 0,
    "eod_sent_date": None,   # 장마감 요약 중복 방지
    "last_error": None,
    # 전환 감지 베이스라인 (첫 관측은 기록만, 알람 없음)
    "ma20_side": None,       # "above" / "below"
    "supply_sign": None,     # +1 / -1
    "vol2_date": None, "vol3_date": None, "anomaly_date": None,
}

def _today():
    return datetime.now(_dep["kst"]).strftime("%Y-%m-%d")

def _now_hm():
    return datetime.now(_dep["kst"]).strftime("%H:%M")

def _market_open() -> bool:
    now = datetime.now(_dep["kst"])
    mins = now.hour * 60 + now.minute
    return now.weekday() < 5 and 540 <= mins <= 930   # 평일 09:00~15:30

def _focus_active() -> bool:
    return bool(_g["focus_code"]) and _g["focus_date"] == _today()

# ── 텔레그램 ─────────────────────────────────────────────────────────────────
async def _resolve_name(code: str) -> str:
    """v0.1.1: KIS가 종목명(hts_kor_isnm)을 빈 값으로 줄 때
    judge_history(큐레이트 이름)에서 조회 — NAVER/하이닉스 빈이름 현상 대응."""
    if not (SUPABASE_URL and SUPABASE_KEY):
        return ""
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            res = await c.get(
                f"{SUPABASE_URL}/rest/v1/judge_history",
                headers={"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"},
                params={"code": f"eq.{code}", "select": "name",
                        "order": "snap_date.desc", "limit": "1"},
            )
        rows = res.json()
        nm = (rows[0].get("name") or "").strip() if rows else ""
        return "" if nm == code else nm
    except Exception:
        return ""

async def _ensure_name(code: str, kis_name: str = ""):
    """이름 확정: KIS → judge_history → 코드 순. 확정되면 더 조회 안 함."""
    if _g["focus_name"] and _g["focus_name"] != code:
        return
    if kis_name and kis_name != code:
        _g["focus_name"] = kis_name
        return
    nm = await _resolve_name(code)
    _g["focus_name"] = nm or code

async def _send(msg: str):
    if not (_dep.get("tg_token") and _dep.get("tg_chat_id")):
        print("[GUNGNIR] ⚠️ 텔레그램 환경변수 없음 — 발송 생략")
        return
    try:
        await _dep["send_telegram"](_dep["tg_token"], _dep["tg_chat_id"], msg)
    except Exception as e:
        print(f"[GUNGNIR] ⚠️ 텔레그램 발송 실패(무중단): {e}")

async def _alarm(atype: str, msg: str, price_line: str):
    """알람 기록 + 발송. 매매 지시 없음 — 관찰 사실만."""
    entry = {"time": _now_hm(), "type": atype, "msg": msg}
    _g["alarms"].append(entry)
    text = (
        f"🔱 <b>GUNGNIR</b> — {_g['focus_name']}({_g['focus_code']})\n"
        f"{entry['time']}  {msg}\n"
        f"{price_line}\n"
        f"─\n판단은 림빅이 합니다."
    )
    await _send(text)
    print(f"[GUNGNIR] 🔔 {atype} — {msg}")

# ── v0.2: Supabase 영속화 헬퍼 (Focus 상태 + 9 Rings) ────────────────────────
def _sb_headers():
    return {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal"}

async def _state_save(key: str, value):
    """런타임 상태 영속화 — 재배포/재시작 시 Focus 증발 방지 (v0.1 한계 해소)."""
    if not (SUPABASE_URL and SUPABASE_KEY):
        return
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            await c.post(f"{SUPABASE_URL}/rest/v1/gungnir_state",
                         headers=_sb_headers(), params={"on_conflict": "key"},
                         json=[{"key": key, "value": value,
                                "updated_at": datetime.now(_dep["kst"]).isoformat()}])
    except Exception as e:
        print(f"[GUNGNIR] ⚠️ state_save 실패(무중단): {e}")

async def _state_load(key: str):
    if not (SUPABASE_URL and SUPABASE_KEY):
        return None
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            res = await c.get(f"{SUPABASE_URL}/rest/v1/gungnir_state",
                              headers=_sb_headers(),
                              params={"key": f"eq.{key}", "select": "value"})
        rows = res.json()
        return rows[0]["value"] if rows else None
    except Exception:
        return None

async def _rings_fetch():
    """9 Rings 목록 조회 (Supabase = SSOT)."""
    if not (SUPABASE_URL and SUPABASE_KEY):
        return []
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            res = await c.get(f"{SUPABASE_URL}/rest/v1/gungnir_rings",
                              headers=_sb_headers(),
                              params={"select": "slot,code,name,active", "order": "slot.asc"})
        return res.json() if isinstance(res.json(), list) else []
    except Exception as e:
        print(f"[GUNGNIR] ⚠️ rings_fetch 실패: {e}")
        return []


# ── 관찰 1회전 ───────────────────────────────────────────────────────────────
async def _check_once():
    code = _g["focus_code"]
    token = await _dep["get_token"]()

    # 1) 현재가 (KRX+NXT 통합시세)
    p = await _dep["fetch_price"](code, token)
    price = p["price"]
    chg = p["change_pct"]
    await _ensure_name(code, p.get("name") or "")
    price_line = f"현재가 {price:,}원 ({chg:+.1f}%)"

    # 2) 일봉 — MA20 · 전일까지 20일 평균 거래량 (당일 부분거래량 오염 방지)
    await asyncio.sleep(0.35)
    rows = await _dep["fetch_daily_rows"](code, token)
    if not rows or len(rows) < 21:
        return
    closes = [int(str(r.get("stck_clpr", 0)).replace(",", "") or 0) for r in rows]
    vols = [int(str(r.get("acml_vol", 0)).replace(",", "") or 0) for r in rows]
    ma20 = sum(closes[:20]) / 20
    avg_vol20_prev = (sum(vols[1:21]) / 20) or 1
    vol_ratio = p["volume"] / avg_vol20_prev

    # 3) 수급 (외인+기관 순매수대금 — 장중 잠정)
    await asyncio.sleep(0.35)
    sup = await _dep["supply_flow"](code)
    net = sup.get("net_pbmn") if sup.get("ok") else None

    today = _today()
    _g["checks_today"] += 1

    # ① VOL_SURGE — 2.0배/3.0배 각 1일 1회
    if vol_ratio >= 3.0 and _g["vol3_date"] != today:
        _g["vol3_date"] = today
        _g["vol2_date"] = today   # 3배면 2배 알람은 생략
        await _alarm("VOL_SURGE", f"거래량 급증 — 20일 평균 대비 {vol_ratio:.1f}배", price_line)
    elif vol_ratio >= 2.0 and _g["vol2_date"] != today:
        _g["vol2_date"] = today
        await _alarm("VOL_SURGE", f"거래량 증가 — 20일 평균 대비 {vol_ratio:.1f}배", price_line)

    # ② MA20_CROSS — 전환 순간 1회 (첫 관측은 베이스라인만)
    side = "above" if price >= ma20 else "below"
    if _g["ma20_side"] is None:
        _g["ma20_side"] = side
    elif side != _g["ma20_side"]:
        _g["ma20_side"] = side
        word = "20일선 재돌파" if side == "above" else "20일선 이탈"
        await _alarm("MA20_CROSS", f"{word} (20일선 {ma20:,.0f}원)", price_line)

    # ③ SUPPLY_FLIP — 순매수↔순매도 전환 (첫 관측은 베이스라인만)
    if net is not None:
        sign = 1 if net >= 0 else -1
        if _g["supply_sign"] is None:
            _g["supply_sign"] = sign
        elif sign != _g["supply_sign"]:
            _g["supply_sign"] = sign
            word = "외인·기관 순매수 전환" if sign > 0 else "외인·기관 순매도 전환"
            await _alarm("SUPPLY_FLIP", f"{word} (잠정 순매수 {net:+,.0f}백만원)", price_line)

    # ④ ANOMALY — 거래량 없이 상승 (1일 1회)
    if chg >= 2.0 and vol_ratio < 0.8 and _g["anomaly_date"] != today:
        _g["anomaly_date"] = today
        await _alarm("ANOMALY", f"이상징후 — 거래량 없이 상승 (거래량비 {vol_ratio:.2f}배)", price_line)

# ── 장 마감 요약 + Supabase 영구 저장 ────────────────────────────────────────
async def _supabase_upsert_daily():
    if not (SUPABASE_URL and SUPABASE_KEY):
        return {"ok": False, "reason": "no_supabase_env"}
    row = {
        "snap_date": _today(), "code": _g["focus_code"], "name": _g["focus_name"],
        "alarm_count": len(_g["alarms"]), "alarms": _g["alarms"], "memo": _g["memo"],
    }
    url = f"{SUPABASE_URL}/rest/v1/gungnir_daily"
    headers = {
        "apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            res = await c.post(url, headers=headers,
                               params={"on_conflict": "snap_date,code"}, json=[row])
        return {"ok": res.status_code in (200, 201, 204), "status": res.status_code}
    except Exception as e:
        return {"ok": False, "reason": str(e)[:120]}

async def _eod_summary():
    lines = [f"🔱 <b>GUNGNIR DAILY</b> — {_g['focus_name']}({_g['focus_code']})",
             f"관찰 {_g['checks_today']}회 · 알람 {len(_g['alarms'])}건"]
    for a in _g["alarms"][:12]:
        lines.append(f"  {a['time']}  {a['msg']}")
    if not _g["alarms"]:
        lines.append("  특이 변화 없음 — 평소와 같은 하루")
    lines.append("─\n메모: /gungnir/memo?text=... 로 오늘의 한 줄을 남겨주세요.")
    await _send("\n".join(lines))
    up = await _supabase_upsert_daily()
    print(f"[GUNGNIR] 📦 EOD 저장 — {up}")

# ── 메인 루프 ────────────────────────────────────────────────────────────────
async def gungnir_loop():
    print(f"[GUNGNIR] 🔱 v0.2 기동 — 9 Rings + Today Focus · 평일 09:00~15:30 KST · {GUNGNIR_INTERVAL_SEC}초")
    await asyncio.sleep(25)   # 서버 완전 기동 대기 (scan 10s·wave 15s·sentinel 20s 뒤)
    # v0.2: 재시작 시 오늘의 Focus 복원 — 장중 재배포에도 관찰 연속성 유지
    try:
        st = await _state_load("focus")
        if st and st.get("date") == _today() and st.get("code"):
            _g.update(focus_code=st["code"], focus_name=st.get("name", ""), focus_date=st["date"])
            print(f"[GUNGNIR] ♻️ Focus 복원 — {_g['focus_name']}({_g['focus_code']})")
    except Exception as e:
        print(f"[GUNGNIR] ⚠️ Focus 복원 실패(무중단): {e}")
    while True:
        try:
            if not _g["enabled"] or not _dep:
                await asyncio.sleep(30); continue
            if _dep.get("kis_mode") != "real":
                await asyncio.sleep(300); continue

            now = datetime.now(_dep["kst"])
            mins = now.hour * 60 + now.minute
            today = _today()

            if _focus_active() and _market_open():
                await _check_once()
                await asyncio.sleep(GUNGNIR_INTERVAL_SEC)
            elif (_focus_active() and now.weekday() < 5
                  and 931 <= mins <= 950 and _g["eod_sent_date"] != today):
                # 장 마감 직후(15:31~15:50) 1회 — 요약 + 저장
                _g["eod_sent_date"] = today
                await _eod_summary()
                await asyncio.sleep(60)
            else:
                await asyncio.sleep(60)
        except Exception as e:
            _g["last_error"] = str(e)[:120]
            print(f"[GUNGNIR] ⚠️ 루프 예외(무중단): {e}")
            await asyncio.sleep(30)

# ── API (폰에서 URL 탭으로 조작 가능하도록 전부 GET 지원) ─────────────────────
@gungnir_router.get("/status")
async def gungnir_status():
    return {
        "enabled": _g["enabled"],
        "focus": {"code": _g["focus_code"], "name": _g["focus_name"],
                  "date": _g["focus_date"], "active_today": _focus_active()},
        "alarms_today": len(_g["alarms"]),
        "checks_today": _g["checks_today"],
        "interval_sec": GUNGNIR_INTERVAL_SEC,
        "supabase_configured": bool(SUPABASE_URL and SUPABASE_KEY),
        "last_error": _g["last_error"],
        "note": "궁미르는 예측하지 않는다. 관찰한다. — 판단은 림빅이 합니다.",
    }

@gungnir_router.get("/focus/{code}")
async def gungnir_focus(code: str):
    """오늘의 궁미르 지정 — ODIN 🔱 Focus 버튼 / 폰 URL 탭."""
    code = (code or "").strip()
    if not (len(code) == 6 and code.isdigit()):
        return {"ok": False, "reason": "invalid_code"}
    # 오늘 상태 리셋 (종목 교체 시 베이스라인 재수립)
    _g.update(focus_code=code, focus_name="", focus_date=_today(),
              alarms=[], memo="", checks_today=0,
              ma20_side=None, supply_sign=None,
              vol2_date=None, vol3_date=None, anomaly_date=None)
    # 종목명 확정: KIS → judge_history 큐레이트 이름 → 코드 (v0.1.1)
    try:
        token = await _dep["get_token"]()
        p = await _dep["fetch_price"](code, token)
        await _ensure_name(code, p.get("name") or "")
    except Exception:
        await _ensure_name(code)
    await _state_save("focus", {"code": code, "name": _g["focus_name"], "date": _g["focus_date"]})
    await _send(f"🔱 <b>TODAY'S GUNGNIR</b>\n{_g['focus_name'] or code}({code}) 관찰을 시작합니다.\n─\n판단은 림빅이 합니다.")
    return {"ok": True, "focus": _g["focus_code"], "name": _g["focus_name"], "date": _g["focus_date"]}

@gungnir_router.get("/clear")
async def gungnir_clear():
    _g.update(focus_code=None, focus_name="", focus_date=None)
    await _state_save("focus", None)
    return {"ok": True, "msg": "관찰 해제"}

@gungnir_router.get("/today")
async def gungnir_today():
    return {"date": _g["focus_date"], "code": _g["focus_code"], "name": _g["focus_name"],
            "checks": _g["checks_today"], "alarms": _g["alarms"], "memo": _g["memo"]}

@gungnir_router.get("/memo")
async def gungnir_memo(text: str = ""):
    """림빅 한 줄 메모 — EOD 저장에 포함. 예: /gungnir/memo?text=HBM계약 기대감"""
    _g["memo"] = (text or "")[:200]
    # 이미 EOD가 지나갔으면 Supabase 행 갱신
    if _g["eod_sent_date"] == _today() and _g["focus_code"]:
        await _supabase_upsert_daily()
    return {"ok": True, "memo": _g["memo"]}

@gungnir_router.get("/toggle")
async def gungnir_toggle():
    _g["enabled"] = not _g["enabled"]
    return {"ok": True, "enabled": _g["enabled"]}

# ══ v0.2 — 9 RINGS · 림빅이 임명한 평생 관찰 종목 (Supabase 영속) ══════════════
# 드라우프니르의 반지: 아흐레마다 8개가 떨어져 9개가 된다 — 발견은 드라우프니르,
# 평생 관찰은 9 Rings, 오늘의 현미경은 Focus. 판단은 림빅.
_rings_status_cache = {"ts": 0.0, "data": None}
RINGS_STATUS_TTL = 300   # 5분 캐시 — KIS 부하 방지 (9종목 × 2콜)

@gungnir_router.get("/rings")
async def gungnir_rings():
    """9 Rings 목록 — Supabase가 SSOT."""
    rings = await _rings_fetch()
    return {"count": len(rings), "rings": rings,
            "empty_slots": [s for s in range(1, 10) if s not in {r["slot"] for r in rings}]}

@gungnir_router.get("/rings/add/{code}")
async def gungnir_rings_add(code: str, slot: int = 0):
    """반지 임명 — slot 미지정 시 빈 슬롯 중 가장 낮은 번호. 예: /gungnir/rings/add/000660?slot=1"""
    code = (code or "").strip()
    if not (len(code) == 6 and code.isdigit()):
        return {"ok": False, "reason": "invalid_code"}
    rings = await _rings_fetch()
    used = {r["slot"] for r in rings}
    if slot and not (1 <= slot <= 9):
        return {"ok": False, "reason": "slot_1_to_9"}
    if not slot:
        free = [s for s in range(1, 10) if s not in used]
        if not free:
            return {"ok": False, "reason": "rings_full_9", "hint": "remove 후 add 하세요"}
        slot = free[0]
    # 이름 확정: KIS → judge_history → 코드
    name = ""
    try:
        token = await _dep["get_token"]()
        p = await _dep["fetch_price"](code, token)
        name = p.get("name") or ""
    except Exception:
        pass
    if not name or name == code:
        name = await _resolve_name(code) or code
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            # 같은 코드가 다른 슬롯에 있으면 이동 (unique 충돌 방지)
            await c.delete(f"{SUPABASE_URL}/rest/v1/gungnir_rings",
                           headers=_sb_headers(), params={"code": f"eq.{code}"})
            res = await c.post(f"{SUPABASE_URL}/rest/v1/gungnir_rings",
                               headers=_sb_headers(), params={"on_conflict": "slot"},
                               json=[{"slot": slot, "code": code, "name": name, "active": True,
                                      "updated_at": datetime.now(_dep["kst"]).isoformat()}])
        ok = res.status_code in (200, 201, 204)
    except Exception as e:
        return {"ok": False, "reason": str(e)[:120]}
    _rings_status_cache["ts"] = 0.0   # 캐시 무효화
    return {"ok": ok, "slot": slot, "code": code, "name": name}

@gungnir_router.get("/rings/remove/{code}")
async def gungnir_rings_remove(code: str):
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            await c.delete(f"{SUPABASE_URL}/rest/v1/gungnir_rings",
                           headers=_sb_headers(), params={"code": f"eq.{code}"})
    except Exception as e:
        return {"ok": False, "reason": str(e)[:120]}
    _rings_status_cache["ts"] = 0.0
    return {"ok": True, "removed": code}

@gungnir_router.get("/rings/status")
async def gungnir_rings_status():
    """9 Rings 상태 색상 — 예측 아닌 산수. 5분 캐시.
    🔴 상승 추세(전일比 상승 & 5일선 위) · 🔵 하락/조정(하락 & 5일선 아래)
    🟡 횡보/전환 · ⚪ 데이터 준비 중"""
    import time as _t
    if _rings_status_cache["data"] and (_t.time() - _rings_status_cache["ts"]) < RINGS_STATUS_TTL:
        return _rings_status_cache["data"]
    rings = await _rings_fetch()
    out = []
    try:
        token = await _dep["get_token"]()
    except Exception:
        token = None
    for r in rings:
        item = {"slot": r["slot"], "code": r["code"], "name": r.get("name") or r["code"],
                "state": "⚪", "label": "준비 중", "price": None, "chg": None}
        if token:
            try:
                p = await _dep["fetch_price"](r["code"], token)
                await asyncio.sleep(0.3)
                rows = await _dep["fetch_daily_rows"](r["code"], token)
                await asyncio.sleep(0.3)
                closes = [int(str(x.get("stck_clpr", 0)).replace(",", "") or 0) for x in (rows or [])]
                if len(closes) >= 5:
                    ma5 = sum(closes[:5]) / 5
                    price, chg = p["price"], p["change_pct"]
                    if chg > 0 and price > ma5:
                        item.update(state="🔴", label="상승 추세")
                    elif chg < 0 and price < ma5:
                        item.update(state="🔵", label="하락/조정")
                    else:
                        item.update(state="🟡", label="횡보/전환")
                    item.update(price=price, chg=chg)
            except Exception:
                pass   # ⚪ 유지 — 가짜 데이터 금지
        out.append(item)
    data = {"asof": datetime.now(_dep["kst"]).strftime("%H:%M"), "rings": out,
            "focus": _g["focus_code"], "cache_sec": RINGS_STATUS_TTL}
    _rings_status_cache.update(ts=_t.time(), data=data)
    return data
