"""Google 行事曆與信箱（待確認佇列）。

- 讀取：直接呼叫 Google API，0 token。
- 新增、修改、刪除一律要確認：Tin 的 calendar_propose 只會建立信件（approvals），
  使用者按「允許」後才真的寫入 Google。
"""

import asyncio
import json
import os
from datetime import date, datetime
from pathlib import Path

from app import db, errors
from app.config import PROJECT_ROOT, settings
from app.events import emit
from app.services.retry import with_retry

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
CALLBACK_URL = "http://127.0.0.1:8000/api/auth/google/callback"
CALENDAR_ID = "primary"
EVENT_FIELDS = ("title", "start", "end", "description")

# 轉址回本機用的是 http，oauthlib 預設只接受 https
os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
# Google 回傳的 scope 可能和要求的寫法略有不同，不要因此失敗
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")


# ---------------------------------------------------------------- 授權

_flows: dict[str, object] = {}   # state → 進行中的授權流程（callback 要用同一個物件）


def _secret_path() -> Path:
    if not settings.google_client_secret_file:
        raise errors.bad_request("尚未設定 GOOGLE_CLIENT_SECRET_FILE", scope="calendar")
    p = Path(settings.google_client_secret_file)
    p = p if p.is_absolute() else PROJECT_ROOT / p
    if not p.is_file():
        raise errors.bad_request("找不到 GOOGLE_CLIENT_SECRET_FILE 指向的檔案", scope="calendar")
    return p


def _make_flow():
    path = _secret_path()        # 先檢查設定，沒設好就不用往下
    from google_auth_oauthlib.flow import Flow

    return Flow.from_client_secrets_file(str(path), scopes=SCOPES, redirect_uri=CALLBACK_URL)


def login_url() -> str:
    flow = _make_flow()
    url, state = flow.authorization_url(access_type="offline", prompt="consent")
    _flows.clear()               # 只留最新的一次
    _flows[state] = flow
    return url


async def handle_callback(state: str, code: str) -> None:
    flow = _flows.pop(state, None)
    if flow is None:
        raise errors.bad_request("授權流程已失效，請重新連接", scope="calendar")
    try:
        await asyncio.to_thread(flow.fetch_token, code=code)
    except Exception as exc:
        raise errors.upstream_error(f"Google 授權失敗：{exc}", scope="calendar") from exc
    await _save_token(flow.credentials.to_json())


async def _save_token(token_json: str) -> None:
    await db.execute(
        """INSERT INTO oauth_tokens (provider, token) VALUES ('google', %s::jsonb)
           ON CONFLICT (provider) DO UPDATE SET token = EXCLUDED.token, updated_at = now()""",
        (token_json,),
    )


async def is_connected() -> bool:
    return await db.fetch_one(
        "SELECT 1 AS x FROM oauth_tokens WHERE provider = 'google'") is not None


def not_connected() -> errors.ApiError:
    return errors.conflict("尚未連接 Google 行事曆", scope="calendar", agent="tin")


# ---------------------------------------------------------------- Google 用戶端


class GoogleCalendar:
    """包住 googleapiclient 的同步呼叫。測試時整個換成假物件。"""

    def __init__(self, credentials) -> None:
        from googleapiclient.discovery import build

        self._events = build(
            "calendar", "v3", credentials=credentials, cache_discovery=False
        ).events()

    def list(self, time_min: str, time_max: str) -> list[dict]:
        items, token = [], None
        while True:
            page = self._events.list(
                calendarId=CALENDAR_ID, timeMin=time_min, timeMax=time_max,
                singleEvents=True, orderBy="startTime", maxResults=250, pageToken=token,
            ).execute()
            items += page.get("items", [])
            token = page.get("nextPageToken")
            if not token:
                return items

    def get(self, event_id: str) -> dict:
        return self._events.get(calendarId=CALENDAR_ID, eventId=event_id).execute()

    def insert(self, body: dict) -> dict:
        return self._events.insert(calendarId=CALENDAR_ID, body=body).execute()

    def patch(self, event_id: str, body: dict) -> dict:
        return self._events.patch(calendarId=CALENDAR_ID, eventId=event_id, body=body).execute()

    def delete(self, event_id: str) -> None:
        self._events.delete(calendarId=CALENDAR_ID, eventId=event_id).execute()


async def get_client() -> GoogleCalendar:
    row = await db.fetch_one("SELECT token FROM oauth_tokens WHERE provider = 'google'")
    if row is None:
        raise not_connected()
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = Credentials.from_authorized_user_info(row["token"], SCOPES)
    if not creds.valid:
        if not creds.refresh_token:
            raise not_connected()
        try:
            await asyncio.to_thread(creds.refresh, Request())
        except Exception as exc:
            raise errors.conflict(
                "Google 授權過期了，請重新連接", scope="calendar", agent="tin") from exc
        await _save_token(creds.to_json())
    return GoogleCalendar(creds)


def _status(exc: Exception) -> int | None:
    code = getattr(exc, "status_code", None) or getattr(getattr(exc, "resp", None), "status", None)
    try:
        return int(code)
    except (TypeError, ValueError):
        return None


async def _google(call):
    """執行一次 Google 呼叫（同步函式）：自動重試，最後失敗轉成統一錯誤。"""
    def retryable(exc: Exception) -> bool:
        code = _status(exc)
        return code is None or code == 429 or code >= 500

    try:
        return await with_retry(lambda: asyncio.to_thread(call), should_retry=retryable)
    except errors.ApiError:
        raise
    except Exception as exc:
        if _status(exc) == 429:
            raise errors.rate_limited(
                "Google 行事曆暫時太忙，稍後再試", scope="calendar", agent="tin") from exc
        raise errors.upstream_error(
            f"Google 行事曆呼叫失敗：{exc}", scope="calendar", agent="tin") from exc


# ---------------------------------------------------------------- 行程格式轉換


def _from_google(item: dict) -> dict:
    """Google 的行程 → 本專案的格式。整天的行程只有日期。"""
    def when(v: dict | None) -> str | None:
        return (v or {}).get("dateTime") or (v or {}).get("date")

    return {
        "id": item.get("id"),
        "title": item.get("summary") or "（無標題）",
        "start": when(item.get("start")),
        "end": when(item.get("end")),
        "description": item.get("description"),
    }


def _to_google(event: dict) -> dict:
    def when(v: str) -> dict:
        return {"date": v} if len(v) == 10 else {"dateTime": v}

    body: dict = {}
    if event.get("title") is not None:
        body["summary"] = event["title"]
    if event.get("start"):
        body["start"] = when(event["start"])
    if event.get("end"):
        body["end"] = when(event["end"])
    if "description" in event:
        body["description"] = event["description"] or ""
    return body


def _parse_time(value: str) -> datetime | date:
    try:
        return date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise errors.bad_request("時間格式要是 ISO 8601", scope="calendar")


def clean_event(raw: dict, *, partial: bool = False) -> dict:
    """檢查並整理行程欄位。partial=True 時只檢查有給的欄位（PATCH、修改提議）。"""
    if not isinstance(raw, dict):
        raise errors.bad_request("行程格式錯誤", scope="calendar")
    event: dict = {}
    for key in EVENT_FIELDS:
        if key not in raw:
            continue
        value = raw[key]
        if key == "description":
            event[key] = str(value).strip() or None if value is not None else None
            continue
        if not isinstance(value, str) or not value.strip():
            raise errors.bad_request(f"{key} 不能是空的", scope="calendar")
        event[key] = value.strip()
    if not partial:
        missing = [k for k in ("title", "start", "end") if k not in event]
        if missing:
            raise errors.bad_request(f"行程缺少：{'、'.join(missing)}", scope="calendar")
        event.setdefault("description", None)    # 信上固定有四個欄位
    return event


def check_same_day(event: dict) -> None:
    """信箱的表單是「日期＋開始時間＋結束時間」，所以提議只能是同一天內、有時間的行程。"""
    start, end = event.get("start") or "", event.get("end") or ""
    if len(start) <= 10 or len(end) <= 10:
        raise errors.bad_request("行程要有開始和結束的時間，不能是整天的行程", scope="calendar")
    if start[:10] != end[:10]:
        raise errors.bad_request("行程的開始和結束要在同一天", scope="calendar")


def check_times(event: dict) -> None:
    if event.get("start") and event.get("end"):
        start, end = _parse_time(event["start"]), _parse_time(event["end"])
        if type(start) is not type(end):
            raise errors.bad_request("開始和結束要同樣是日期或同樣是時間", scope="calendar")
        try:
            ok = start <= end if isinstance(start, date) and not isinstance(start, datetime) \
                else start < end
        except TypeError:   # 一個有時區、一個沒有
            raise errors.bad_request("開始和結束的時區寫法要一致", scope="calendar")
        if not ok:
            raise errors.bad_request("結束時間要在開始時間之後", scope="calendar")


# ---------------------------------------------------------------- 讀取


def month_range(month: str) -> tuple[str, str]:
    """'2026-11' → 該月第一天與下個月第一天（本機時區）的 ISO 字串。"""
    try:
        year, mon = (int(x) for x in month.split("-"))
        start = datetime(year, mon, 1).astimezone()
        end = (datetime(year + 1, 1, 1) if mon == 12 else datetime(year, mon + 1, 1)).astimezone()
    except (ValueError, AttributeError):
        raise errors.bad_request("month 的格式是 YYYY-MM，例如 2026-11", scope="calendar")
    return start.isoformat(), end.isoformat()


async def list_events(month: str) -> list[dict]:
    time_min, time_max = month_range(month)
    client = await get_client()
    items = await _google(lambda: client.list(time_min, time_max))
    return [_from_google(i) for i in items if i.get("status") != "cancelled"]


# ---------------------------------------------------------------- 信箱（approvals）


def _approval_out(row: dict) -> dict:
    """資料列 → API 格式。提議的理由存在 proposed 裡，這裡拿出來放到最外層。"""
    proposed = dict(row["proposed"])
    reason = proposed.pop("reason", None)
    return {
        "id": row["id"],
        "action": row["action"],
        "status": row["status"],
        "created_at": row["created_at"].astimezone().isoformat(timespec="seconds"),
        "proposed": proposed,
        "final": row["final"],
        "google_event_id": row["google_event_id"],
        "reason": reason,
    }


_SELECT = """SELECT id, run_id, action, google_event_id, proposed, final, status, created_at
             FROM approvals"""


async def _get(approval_id: int) -> dict:
    row = await db.fetch_one(_SELECT + " WHERE id = %s", (approval_id,))
    if row is None:
        raise errors.not_found("找不到這封信", scope="calendar")
    return row


async def list_approvals(status: str | None) -> list[dict]:
    if status is not None and status not in ("pending", "approved", "rejected", "failed"):
        raise errors.bad_request("沒有這種狀態", scope="calendar")
    rows = await db.fetch_all(
        _SELECT + " WHERE (%(s)s::text IS NULL OR status = %(s)s) ORDER BY id", {"s": status})
    return [_approval_out(r) for r in rows]


async def propose(
    action: str, event: dict | None, google_event_id: str | None,
    reason: str | None, run_id: int | None,
) -> dict:
    """建立一封待確認的信。**不會寫入 Google。**"""
    if action not in ("create", "update", "delete"):
        raise errors.bad_request("action 只能是 create、update、delete", scope="calendar")
    if action == "create":
        proposed = clean_event(event or {})
        google_event_id = None
    else:
        if not google_event_id:
            raise errors.bad_request("修改或刪除要給 google_event_id", scope="calendar")
        # 把現有的行程抓下來當底，信上才看得到要改、要刪的是哪一個
        client = await get_client()
        current = _from_google(await _google(lambda: client.get(google_event_id)))
        changes = clean_event(event or {}, partial=True) if action == "update" else {}
        proposed = {k: current.get(k) for k in EVENT_FIELDS} | changes
    check_times(proposed)
    if action != "delete":
        check_same_day(proposed)
    if reason:
        proposed["reason"] = str(reason).strip()
    row = await db.fetch_one(
        """INSERT INTO approvals (run_id, action, google_event_id, proposed)
           VALUES (%s, %s, %s, %s::jsonb) RETURNING id""",
        (run_id, action, google_event_id, json.dumps(proposed, ensure_ascii=False)),
    )
    out = _approval_out(await _get(row["id"]))
    await emit("approval.created", {"approval": out})
    return out


async def edit(approval_id: int, changes: dict) -> dict:
    """使用者在信上手動修改內容，存在 final。"""
    row = await _get(approval_id)
    if row["status"] != "pending":
        raise errors.conflict("這封信已經處理過了", scope="calendar")
    if row["action"] == "delete":
        raise errors.conflict("刪除的信不能修改內容", scope="calendar")
    cleaned = clean_event(changes, partial=True)
    if not cleaned:
        raise errors.bad_request("沒有要修改的欄位", scope="calendar")
    base = row["final"] or {k: v for k, v in row["proposed"].items() if k in EVENT_FIELDS}
    final = base | cleaned
    check_times(final)
    check_same_day(final)
    await db.execute(
        "UPDATE approvals SET final = %s::jsonb WHERE id = %s",
        (json.dumps(final, ensure_ascii=False), approval_id),
    )
    out = _approval_out(await _get(approval_id))
    await emit("approval.updated", {"approval": out})
    return out


async def approve(approval_id: int) -> tuple[dict, int | None]:
    """允許：用 final（沒改過就用 proposed）寫入 Google。回傳（信, 所屬的 run_id）。"""
    row = await _get(approval_id)
    if row["status"] != "pending":
        raise errors.conflict("這封信已經處理過了", scope="calendar")
    event = row["final"] or {k: v for k, v in row["proposed"].items() if k in EVENT_FIELDS}
    event_id = row["google_event_id"]
    try:
        client = await get_client()
        if row["action"] == "create":
            created = await _google(lambda: client.insert(_to_google(event)))
            event_id = created.get("id")
        elif row["action"] == "update":
            await _google(lambda: client.patch(event_id, _to_google(event)))
        else:
            await _google(lambda: client.delete(event_id))
    except errors.ApiError as exc:
        await db.execute(
            "UPDATE approvals SET status = 'failed', error = %s, decided_at = now() WHERE id = %s",
            (exc.message, approval_id),
        )
        out = _approval_out(await _get(approval_id))
        await emit("approval.updated", {"approval": out})
        await errors.emit_error("calendar", exc.code, exc.message, "tin")
        return out, row["run_id"]
    await db.execute(
        """UPDATE approvals SET status = 'approved', google_event_id = %s, decided_at = now()
           WHERE id = %s""",
        (event_id, approval_id),
    )
    out = _approval_out(await _get(approval_id))
    await emit("approval.updated", {"approval": out})
    return out, row["run_id"]


async def reject(approval_id: int) -> tuple[dict, int | None]:
    """拒絕：流程結束，不重新提議。"""
    row = await _get(approval_id)
    if row["status"] != "pending":
        raise errors.conflict("這封信已經處理過了", scope="calendar")
    await db.execute(
        "UPDATE approvals SET status = 'rejected', decided_at = now() WHERE id = %s",
        (approval_id,),
    )
    out = _approval_out(await _get(approval_id))
    await emit("approval.updated", {"approval": out})
    return out, row["run_id"]
