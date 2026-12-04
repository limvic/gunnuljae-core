"""Private scheduled worker for the original Trinity Auto Brief.

No listener and no order routes. The market API is used for read-only quotes.
"""
import asyncio
from datetime import datetime
import math
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

KST = ZoneInfo("Asia/Seoul")
QUAD = (
    ("267260", "HD현대일렉트릭"),
    ("000660", "SK하이닉스"),
    ("042700", "한미반도체"),
    ("007660", "이수페타시스"),
)
API_HOST = "fastapi-production-f631.up.railway.app"


class BriefingError(Exception):
    """Log-safe status only; never include HTTP URLs, chat IDs, or response bodies."""


def due(now):
    local = now.astimezone(KST)
    if local.weekday() < 5:
        if local.hour == 8 and local.minute < 30:
            return "morning"
        if local.hour == 15 and local.minute >= 40:
            return "quad"
    return None


def headline(now, title):
    return f"{title}\n📅 {now.astimezone(KST):%Y-%m-%d %H:%M} KST\n\n⚡ 오늘의 Quad-Core\n"


def morning(now):
    names = "\n".join(f"• {label} ({code})" for code, label in QUAD)
    return (headline(now, "🌄 Trinity Morning Brief") + names
            + "\n\n🔍 관심 후보\n• 삼성전자 (005930)\n• 주성엔지니어링 (036930)")


def api_base(raw):
    actual = urlsplit(raw.strip().rstrip("/"))
    if actual.scheme != "https" or actual.netloc != API_HOST or actual.path or actual.query or actual.fragment:
        raise BriefingError("unexpected market API origin")
    return f"https://{API_HOST}"


async def close_report(client, base, now):
    try:
        health = await client.get(f"{base}/health", timeout=35)
        health.raise_for_status()
        mode = health.json()
        if not isinstance(mode, dict) or mode.get("status") != "ok" or mode.get("mode") not in ("real", "live"):
            raise BriefingError("market API does not report live data")
    except (httpx.HTTPError, ValueError):
        raise BriefingError("market API health unavailable") from None

    async def quote(code, label):
        try:
            response = await client.get(f"{base}/stock/{code}", timeout=25)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or data.get("status") != "ok" or data.get("code") != code:
                raise ValueError
            price, pct = data.get("price"), data.get("change_pct")
            if type(price) is not int or price <= 0 or type(pct) not in (int, float) or not math.isfinite(pct):
                raise ValueError
            return f"• {label}: {pct:+.1f}% ({price:,}원)", True
        except (httpx.HTTPError, ValueError):
            return f"• {label}: 시세 확인 불가", False

    # Warm-up above is separate; cap concurrent quote calls.
    results = []
    for left, right in (QUAD[:2], QUAD[2:]):
        results.extend(await asyncio.gather(quote(*left), quote(*right)))
    if not any(ok for _, ok in results):
        raise BriefingError("no usable Quad-Core quotes")
    title = "📊 Quad-Core 장마감 리포트"
    note = "\n\nKIS 조회 시점 기준. 확정 종가와 다를 수 있어요."
    return headline(now, title) + "\n".join(line for line, _ in results) + note


def open_log(directory):
    db = sqlite3.connect(directory / "delivery.sqlite3", timeout=5)
    db.execute("""CREATE TABLE IF NOT EXISTS delivery (
        day TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL,
        PRIMARY KEY (day, kind)
    )""")
    return db


def existing(db, day, kind):
    row = db.execute("SELECT state FROM delivery WHERE day=? AND kind=?", (day, kind)).fetchone()
    return row[0] if row else None


async def deliver(client, db, day, kind, token, chat, message):
    # Commit the claim before contacting Telegram. A crash or timeout leaves an
    # uncertain claim and cannot cause an automatic duplicate after restart.
    with db:
        row = db.execute("INSERT OR IGNORE INTO delivery VALUES (?, ?, 'pending')", (day, kind))
    if row.rowcount != 1:
        if existing(db, day, kind) != "sent":
            raise BriefingError("previous delivery outcome unknown; review before retrying")
        return "already_sent"

    try:
        reply = await client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                  json={"chat_id": chat, "text": message}, timeout=15)
        body = reply.json()
    except (httpx.HTTPError, ValueError):
        raise BriefingError("Telegram delivery outcome unknown; automatic retry suppressed") from None
    if reply.status_code in (400, 401, 403, 404, 429) and isinstance(body, dict) and body.get("ok") is False and body.get("error_code") == reply.status_code:
        with db:
            db.execute("DELETE FROM delivery WHERE day=? AND kind=? AND state='pending'", (day, kind))
        raise BriefingError(f"Telegram rejected delivery (HTTP {reply.status_code})")
    result = body.get("result") if isinstance(body, dict) else None
    if not (reply.is_success and isinstance(body, dict) and body.get("ok") is True and isinstance(result, dict)
            and type(result.get("message_id")) is int and result["message_id"] > 0):
        raise BriefingError("Telegram delivery not confirmed; automatic retry suppressed")
    with db:
        db.execute("UPDATE delivery SET state='sent' WHERE day=? AND kind=?", (day, kind))
    return "sent"


async def run(now, client, env):
    kind = due(now)
    if kind is None:
        return "out_of_window"
    token = env.get("BRIEF_TG_TOKEN", "").strip()
    chat = env.get("BRIEF_TG_CHAT_ID", "").strip()
    mount = env.get("RAILWAY_VOLUME_MOUNT_PATH", "")
    # Fail closed if deployment is missing persistent storage or Telegram settings.
    if ":" not in token or not chat or token.startswith("${{") or chat.startswith("${{"):
        raise BriefingError("Telegram configuration unavailable")
    if not mount or not Path(mount).is_absolute() or not Path(mount).is_dir():
        raise BriefingError("persistent delivery storage unavailable")
    day = now.astimezone(KST).date().isoformat()
    db = open_log(Path(mount))
    try:
        state = existing(db, day, kind)
        if state == "sent":
            return f"{kind} {day} already_sent"
        if state is not None:
            raise BriefingError("previous delivery outcome unknown; review before retrying")
        if kind == "morning":
            text = morning(now)
        else:
            base = api_base(env.get("FASTAPI_URL") or f"https://{API_HOST}")
            text = await close_report(client, base, now)
        status = await deliver(client, db, day, kind, token, chat, text)
        return f"{kind} {day} {status}"
    finally:
        db.close()


async def main():
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
        try:
            result = await run(datetime.now(KST), client, os.environ)
        except BriefingError as exc:
            print(f"[BRIEF-CRON] failed: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"[BRIEF-CRON] failed: {type(exc).__name__}", file=sys.stderr)
            return 1
    print(f"[BRIEF-CRON] {result}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
