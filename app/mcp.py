# -*- coding: utf-8 -*-
"""Read-only MCP server (+ propose_change) for TripCompanion."""
import datetime
import html
import json
import re
import time
import urllib.parse
from typing import Callable
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from . import live

SERVER_NAME = "tripcompanion"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_RESULT_BYTES = 14800
MISSING_END_CAP_S = 3 * 3600
BETWEEN_EVENTS_WINDOW_S = 2 * 3600

WEEKDAY_SHORT_ZH = ["一", "二", "三", "四", "五", "六", "日"]

INSTRUCTIONS = (
    "你是這個家庭西班牙旅行（2026-12-20 至 2027-01-04）的助手，資料來自「旅程夥伴」。\n"
    "- 一律用繁體中文（台灣用語）回答，簡短、先講結論。\n"
    "- 時間一律用當地時間，並說明是哪個時區。\n"
    "- trip_context 的位置是依行程推估，不是 GPS；不確定時先問對方現在在哪。\n"
    "- 推薦行程以外的地方（餐廳、景點、店家）時，先用網路搜尋確認今天的營業時間，12/24、12/25、12/26、12/31、1/1、1/6 特別注意；不要推薦會耽誤下一個固定行程（next_fixed）的安排。\n"
    "- 每個推薦的地點都附 Google Maps 連結：https://www.google.com/maps/dir/?api=1&destination=<地址或店名＋城市，URL 編碼>\n"
    "- 票券：給卡片連結（card_url），並說明「打開旅程夥伴，找 <日期> <時間>「<標題>」那張卡片」。\n"
    "- 不能直接改行程。使用者要改時用 propose_change 送出建議，並告訴對方要等管理者核准。"
)

_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_BLOCK_END_RE = re.compile(r"</(?:p|div|li|tr)>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_NL_RE = re.compile(r"\n{3,}")


class ToolError(Exception):
    """User-facing tool error (rendered with isError: true)."""


def rpc_result(mid, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def rpc_error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    s = _BR_RE.sub("\n", str(raw))
    s = _BLOCK_END_RE.sub("\n", s)
    s = _TAG_RE.sub("", s)
    s = html.unescape(s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = _MULTI_NL_RE.sub("\n\n", s)
    return s.strip()


def _zone(name: str, fallback: ZoneInfo) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:
        return fallback


def _local_iso(naive_str: str, tz_name: str, fallback: ZoneInfo) -> str | None:
    if not naive_str:
        return None
    s = naive_str.strip().replace(" ", "T")[:16]
    try:
        dt = datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M").replace(tzinfo=_zone(tz_name, fallback))
        return dt.isoformat(timespec="seconds")
    except ValueError:
        return None


def _maps_url_for_dest(dest: str) -> str:
    return "https://www.google.com/maps/dir/?api=1&destination=" + urllib.parse.quote(dest, safe="")


def _maps_url(e: dict) -> str:
    dest = (e.get("location") or "").strip()
    if not dest:
        dest = ", ".join(p for p in ((e.get("title") or "").strip(), (e.get("city") or "").strip()) if p)
    return _maps_url_for_dest(dest) if dest else ""


def _is_fixed(e: dict) -> bool:
    return bool(e.get("category") == "transport" or (e.get("code") or "").strip() or e.get("attachments"))


def _open_hint(e: dict, fallback: ZoneInfo) -> str:
    s = (e.get("start_at") or "").strip().replace(" ", "T")[:16]
    try:
        dt = datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M").replace(tzinfo=_zone(e.get("tz", ""), fallback))
        wd = WEEKDAY_SHORT_ZH[dt.weekday()]
        when = f"{dt.month}/{dt.day}（{wd}）{dt.strftime('%H:%M')}"
    except ValueError:
        when = s
    return f"打開旅程夥伴，找 {when}「{e.get('title', '')}」那張卡片"


def _event_obj(e: dict, public_host: str, fallback: ZoneInfo, *, include_details: bool = False) -> dict:
    tz_name = e.get("tz") or str(fallback)
    obj = {
        "id": e["id"],
        "title": e.get("title", ""),
        "category": e.get("category", ""),
        "start_at": _local_iso(e.get("start_at", ""), tz_name, fallback),
        "end_at": _local_iso(e.get("end_at", ""), tz_name, fallback),
        "tz": tz_name,
        "city": e.get("city", ""),
        "location": e.get("location", ""),
        "notes": strip_html(e.get("notes", "")),
        "leave_at": e.get("leave_at", ""),
        "travel_note": e.get("travel_note", ""),
        "platform": e.get("platform", ""),
        "service_no": e.get("service_no", ""),
        "is_fixed": _is_fixed(e),
        "maps_url": _maps_url(e),
        "card_url": f"https://{public_host}/#ev={e['id']}",
        "has_ticket": bool(e.get("attachments")),
        "open_hint": _open_hint(e, fallback),
    }
    if include_details:
        obj["code"] = e.get("code", "")
        obj["warning"] = strip_html(e.get("warning", ""))
        obj["hint"] = strip_html(e.get("hint", ""))
        obj["eve"] = strip_html(e.get("eve", ""))
        obj["arrival_place"] = e.get("arrival_place", "")
        obj["leg"] = e.get("leg", "")
        obj["attachments"] = [{"name": a["name"]} for a in (e.get("attachments") or [])]
    return obj


def _parse_iso_arg(raw: str | None, tz: ZoneInfo, name: str) -> datetime.datetime:
    if raw is None or raw == "":
        return datetime.datetime.now(tz)
    if not isinstance(raw, str):
        raise ToolError(f"{name} 必須是 ISO 8601 時間字串")
    try:
        dt = datetime.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ToolError(f"{name} 時間格式不正確，請使用 ISO 8601")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _parse_date_arg(raw: str | None, default_date: datetime.date | None = None, name: str = "date") -> str:
    if (raw is None or raw == "") and default_date is not None:
        return default_date.isoformat()
    if not isinstance(raw, str):
        raise ToolError(f"{name} 格式要是 YYYY-MM-DD")
    s = raw.strip()
    try:
        datetime.date.fromisoformat(s)
    except ValueError:
        raise ToolError(f"{name} 格式要是 YYYY-MM-DD")
    return s


def _effective_windows(events: list[dict]) -> list[tuple[int, int]]:
    out = []
    n = len(events)
    for i, e in enumerate(events):
        s = int(e["start_ts"])
        if e.get("end_ts") is not None:
            end = max(s, int(e["end_ts"]))
        else:
            cap = s + MISSING_END_CAP_S
            if i + 1 < n:
                nxt_s = int(events[i + 1]["start_ts"])
                end = max(s, min(nxt_s, cap)) if nxt_s > s else cap
            else:
                end = cap
        out.append((s, end))
    return out


def _trip_phase(events: list[dict], today: datetime.date) -> str:
    main_events = [e for e in events if e.get("category") != "prep"] or events
    if not main_events:
        return "before"
    dates = sorted(e["day_key"] for e in main_events)
    if today.isoformat() < dates[0]:
        return "before"
    if today.isoformat() > dates[-1]:
        return "after"
    return "during"


def _weather_block(live_data: dict, day: str, tz: ZoneInfo) -> dict:
    days = (live_data.get("weather") or {}).get("days") or {}
    rec = days.get(day)
    if not rec:
        return {"status": "unavailable", "reason": "目前沒有這天的天氣預報資料"}
    updated_ts = int(rec.get("updated_ts") or 0)
    as_of = (datetime.datetime.fromtimestamp(updated_ts, tz=tz).isoformat(timespec="seconds")
             if updated_ts else None)
    freshness = max(0, int(time.time()) - updated_ts) if updated_ts else None
    return {"status": "ok", "as_of": as_of, "freshness_sec": freshness, "data": dict(rec)}


def _warnings_block(live_data: dict, day: str, tz: ZoneInfo) -> dict:
    warnings_map = (live_data.get("weather") or {}).get("warnings") or {}
    alarms_ts, alarms_dates = live.alarms_meta()
    if day in warnings_map:
        as_of = (datetime.datetime.fromtimestamp(alarms_ts, tz=tz).isoformat(timespec="seconds")
                 if alarms_ts else None)
        freshness = max(0, int(time.time()) - alarms_ts) if alarms_ts else None
        return {"status": "ok", "as_of": as_of, "freshness_sec": freshness,
                "data": list(warnings_map[day])}
    if alarms_ts and day in alarms_dates:
        return {
            "status": "ok",
            "as_of": datetime.datetime.fromtimestamp(alarms_ts, tz=tz).isoformat(timespec="seconds"),
            "freshness_sec": max(0, int(time.time()) - alarms_ts),
            "data": [],
        }
    return {"status": "unavailable", "reason": "目前沒有氣象警報資料（不代表沒有警報）"}


def _trim_to_limit(obj: dict) -> dict:
    """Keep serialized JSON under MAX_RESULT_BYTES."""
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    if len(raw) <= MAX_RESULT_BYTES:
        return obj
    out = dict(obj)
    # Trim event notes first if present
    for key in ("events",):
        if isinstance(out.get(key), list):
            trimmed = []
            for item in out[key]:
                if isinstance(item, dict) and isinstance(item.get("notes"), str) and len(item["notes"]) > 120:
                    item = {**item, "notes": item["notes"][:120] + "…"}
                trimmed.append(item)
            out[key] = trimmed
    if isinstance(out.get("notes"), str) and len(out["notes"]) > 1500:
        out["notes"] = out["notes"][:1500] + "…"
    raw = json.dumps(out, ensure_ascii=False).encode("utf-8")
    if len(raw) <= MAX_RESULT_BYTES:
        return out
    # As a last resort, drop trailing list items in large list fields
    for key in ("events", "hits", "items", "night_prep"):
        if isinstance(out.get(key), list):
            lst = list(out[key])
            while lst and len(json.dumps({**out, key: lst}, ensure_ascii=False).encode("utf-8")) > MAX_RESULT_BYTES:
                lst.pop()
            out[key] = lst
            out["truncated"] = True
    return out


TOOLS = [
    {
        "name": "trip_context",
        "description": "取得指定時間（預設現在）的旅程上下文：目前／上一個／下一個行程、下一個固定行程、推估位置、今日天氣與警報。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "at": {
                    "type": "string",
                    "description": "選填，ISO 8601 時間字串（例如 2026-12-23T11:00+01:00）；省略時使用現在時間。",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "day_plan",
        "description": "取得指定日期的完整行程清單（依時間排序）、當天預報與警報，以及 target_date 為該日的睡前準備清單。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "日期，格式 YYYY-MM-DD（例如 2026-12-23）。",
                }
            },
            "required": ["date"],
            "additionalProperties": False,
        },
    },
    {
        "name": "event_details",
        "description": "取得單一行程的完整詳細資料，包含訂位代碼（code）、完整備註與附件檔名（不含檔案網址）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {
                    "type": "integer",
                    "description": "行程編號（event id）。",
                }
            },
            "required": ["event_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search",
        "description": "以關鍵字（不分大小寫）搜尋行程的標題、地點、城市與備註，最多回傳 20 筆。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要搜尋的關鍵字。",
                }
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "live_status",
        "description": "取得指定日期（預設今天）的天氣預報、氣象警報與當天 Renfe 列車即時誤點狀態；缺資料會標示 unavailable。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "選填，日期 YYYY-MM-DD；省略時使用今天（當地時區）。",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "preparation",
        "description": "取得指定日期（預設明天）的睡前準備清單與完成狀態。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "選填，目標日期 YYYY-MM-DD；省略時使用明天（當地時區）。",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_change",
        "description": "送出一筆行程修改建議（新增／修改／刪除），不會直接更改行程，需等待行程管理者核准。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "update", "delete"],
                    "description": "建議動作：create（新增）、update（修改）或 delete（刪除）。",
                },
                "event_id": {
                    "type": "integer",
                    "description": "update 或 delete 時必填：目標行程編號。",
                },
                "fields": {
                    "type": "object",
                    "description": "create 時填完整欄位；update 時只填要更改的欄位（如 title、start_at、end_at、location、notes 等）。",
                },
                "reason": {
                    "type": "string",
                    "description": "修改原因（最多 500 字）。",
                },
            },
            "required": ["action", "reason"],
            "additionalProperties": False,
        },
    },
]

TOOL_NAMES = {t["name"] for t in TOOLS}


class Server:
    def __init__(
        self,
        build_state: Callable[[datetime.datetime], dict],
        create_proposal: Callable[..., tuple[int | None, int, str]],
        public_host_fn: Callable[[], str],
        trip_tz: ZoneInfo,
        trip_tz_name: str,
    ) -> None:
        self._build_state = build_state
        self._create_proposal = create_proposal
        self._public_host_fn = public_host_fn
        self._trip_tz = trip_tz
        self._trip_tz_name = trip_tz_name

    def _base(self, now: datetime.datetime, guidance: list[str]) -> dict:
        return {
            "as_of": now.isoformat(timespec="seconds"),
            "timezone": self._trip_tz_name,
            "guidance": guidance,
        }

    def call(self, name: str, args: dict, person: str) -> dict:
        public_host = self._public_host_fn()
        now = datetime.datetime.now(self._trip_tz)

        if name == "trip_context":
            ref = _parse_iso_arg(args.get("at"), self._trip_tz, "at")
            ref_ts = int(ref.timestamp())
            state = self._build_state(ref)
            events = state["events"]
            windows = _effective_windows(events)

            cur_idx = None
            for i, (s, end) in enumerate(windows):
                if s <= ref_ts < end:
                    cur_idx = i
            current = events[cur_idx] if cur_idx is not None else None

            prev_ev = None
            prev_end = None
            for i, (s, end) in enumerate(windows):
                if i == cur_idx:
                    continue
                if end <= ref_ts:
                    prev_ev = events[i]
                    prev_end = end
            if prev_ev is None:
                for i, (s, end) in enumerate(windows):
                    if i != cur_idx and s < ref_ts:
                        prev_ev = events[i]
                        prev_end = end

            next_ev = next((e for e in events if int(e["start_ts"]) > ref_ts), None)
            next_fixed = next((e for e in events if int(e["start_ts"]) > ref_ts and _is_fixed(e)), None)
            min_to_next = int(round((int(next_ev["start_ts"]) - ref_ts) / 60)) if next_ev else None
            min_to_next_fixed = (int(round((int(next_fixed["start_ts"]) - ref_ts) / 60))
                                 if next_fixed else None)

            today_str = ref.date().isoformat()
            today_events = [e for e in events if e["day_key"] == today_str]
            phase = _trip_phase(events, ref.date())
            today_city = (
                (current.get("city") if current else "")
                or (today_events[0].get("city") if today_events else "")
                or (prev_ev.get("city") if prev_ev and phase == "during" else "")
            )

            if current is not None:
                cat = current.get("category")
                if cat == "transport":
                    conf = "low"
                elif cat in ("sight", "meal", "hotel"):
                    conf = "high"
                else:
                    conf = "medium"
                loc_est = {
                    "place": current.get("title", ""),
                    "address": current.get("location", ""),
                    "maps_url": _maps_url(current),
                    "source": "itinerary_estimate",
                    "confidence": conf,
                }
            elif today_events:
                within_next = next_ev is not None and min_to_next is not None and min_to_next <= 120
                within_prev = prev_end is not None and (ref_ts - prev_end) <= BETWEEN_EVENTS_WINDOW_S
                anchor = None
                if prev_ev and prev_ev["day_key"] == today_str:
                    anchor = prev_ev
                elif next_ev and next_ev["day_key"] == today_str:
                    anchor = next_ev
                else:
                    anchor = today_events[0]
                loc_est = {
                    "place": anchor.get("title", "") if anchor else today_city,
                    "address": anchor.get("location", "") if anchor else "",
                    "maps_url": _maps_url(anchor) if anchor else (_maps_url_for_dest(today_city) if today_city else ""),
                    "source": "itinerary_estimate",
                    "confidence": "medium" if (within_next or within_prev) else "low",
                }
            else:
                loc_est = {
                    "place": today_city or "未知",
                    "address": "",
                    "maps_url": _maps_url_for_dest(today_city) if today_city else "",
                    "source": "itinerary_estimate",
                    "confidence": "low",
                }

            live_data = state["live"]
            out = {
                **self._base(ref, [
                    "位置是依行程推估，不是 GPS；不確定時請先問對方現在在哪",
                    "推薦行程外地點前請上網確認今天營業時間，並避免耽誤 next_fixed",
                ]),
                "trip_phase": phase,
                "today_city": today_city,
                "current": _event_obj(current, public_host, self._trip_tz) if current else None,
                "previous": _event_obj(prev_ev, public_host, self._trip_tz) if prev_ev else None,
                "next": _event_obj(next_ev, public_host, self._trip_tz) if next_ev else None,
                "next_fixed": _event_obj(next_fixed, public_host, self._trip_tz) if next_fixed else None,
                "minutes_to_next": min_to_next,
                "minutes_to_next_fixed": min_to_next_fixed,
                "today_weather": _weather_block(live_data, today_str, self._trip_tz),
                "active_warnings": _warnings_block(live_data, today_str, self._trip_tz),
                "location_estimate": loc_est,
            }
            return _trim_to_limit(out)

        if name == "day_plan":
            date_str = _parse_date_arg(args.get("date"))
            state = self._build_state(now)
            events = state["events"]
            valid_dates = sorted({e["day_key"] for e in events})
            day_events = [e for e in events if e["day_key"] == date_str]
            if not day_events:
                return {
                    **self._base(now, ["該日期不在行程內，請改查 valid_dates 中的日期"]),
                    "date": date_str,
                    "events": [],
                    "valid_dates": valid_dates,
                    "note": "這一天沒有安排行程，請參考 valid_dates。",
                }
            live_data = state["live"]
            prep_items = [p for p in state["night_prep"] if p["target_date"] == date_str]
            out = {
                **self._base(now, [
                    "所有時間皆為各行程當地時區；推薦其他地點時請先上網確認營業時間",
                    "訂位代碼僅在 event_details 提供",
                ]),
                "date": date_str,
                "events": [_event_obj(e, public_host, self._trip_tz) for e in day_events],
                "weather": _weather_block(live_data, date_str, self._trip_tz),
                "warnings": _warnings_block(live_data, date_str, self._trip_tz),
                "night_prep": prep_items,
            }
            return _trim_to_limit(out)

        if name == "event_details":
            eid = args.get("event_id")
            if isinstance(eid, bool) or not isinstance(eid, int):
                raise ToolError("event_id 必須是整數")
            state = self._build_state(now)
            ev = next((e for e in state["events"] if e["id"] == eid), None)
            if ev is None:
                raise ToolError(f"找不到編號 {eid} 的行程")
            out = {
                **self._base(now, [
                    "提供票券時請附上 card_url 與 open_hint，方便對方打開旅程夥伴找卡片",
                    "附件僅列出檔名，不會提供檔案網址",
                ]),
                "event": _event_obj(ev, public_host, self._trip_tz, include_details=True),
            }
            return _trim_to_limit(out)

        if name == "search":
            q = str(args.get("query") or "").strip()
            if not q:
                raise ToolError("請提供搜尋關鍵字")
            needle = q.casefold()
            state = self._build_state(now)
            matches = []
            for e in state["events"]:
                hay = "\n".join([
                    e.get("title", ""),
                    e.get("location", ""),
                    e.get("city", ""),
                    strip_html(e.get("notes", "")),
                ]).casefold()
                if needle in hay:
                    matches.append({
                        "id": e["id"],
                        "title": e.get("title", ""),
                        "start_at": _local_iso(e.get("start_at", ""), e.get("tz", ""), self._trip_tz),
                        "city": e.get("city", ""),
                        "card_url": f"https://{public_host}/#ev={e['id']}",
                    })
            out = {
                **self._base(now, ["如需訂位代碼或完整備註，請再呼叫 event_details"]),
                "query": q,
                "total_hits": len(matches),
                "hits": matches[:20],
            }
            return _trim_to_limit(out)

        if name == "live_status":
            date_str = _parse_date_arg(args.get("date"), default_date=now.date())
            state = self._build_state(now)
            live_data = state["live"]
            trains_map = live_data.get("trains") or {}
            mapped = live.map_events(state["events"])
            day_trains = []
            for e in state["events"]:
                if e["day_key"] == date_str and e["id"] in mapped:
                    rec = trains_map.get(str(e["id"]))
                    if rec:
                        upd = int(rec.get("updated_ts") or 0)
                        day_trains.append({
                            "event_id": e["id"],
                            "title": e.get("title", ""),
                            "service_no": e.get("service_no", ""),
                            "start_at": _local_iso(e.get("start_at", ""), e.get("tz", ""), self._trip_tz),
                            "status": "ok",
                            "delay_min": rec.get("delay_min"),
                            "train_status": rec.get("status"),
                            "as_of": (datetime.datetime.fromtimestamp(upd, tz=self._trip_tz).isoformat(timespec="seconds")
                                      if upd else None),
                            "freshness_sec": max(0, int(time.time()) - upd) if upd else None,
                        })
                    else:
                        day_trains.append({
                            "event_id": e["id"],
                            "title": e.get("title", ""),
                            "service_no": e.get("service_no", ""),
                            "start_at": _local_iso(e.get("start_at", ""), e.get("tz", ""), self._trip_tz),
                            "status": "unavailable",
                            "delay_min": None,
                            "reason": "即時誤點資料目前無法取得（不代表準點）",
                        })
            out = {
                **self._base(now, [
                    "即時資料若標示 unavailable，代表目前抓不到來源，切勿當成沒有誤點或沒有警報",
                    "出發前仍建議確認車站螢幕與官方 App",
                ]),
                "date": date_str,
                "weather": _weather_block(live_data, date_str, self._trip_tz),
                "warnings": _warnings_block(live_data, date_str, self._trip_tz),
                "trains": day_trains,
                "trains_feed_status": (
                    "unavailable" if any(t["status"] == "unavailable" for t in day_trains)
                    and not any(t["status"] == "ok" for t in day_trains)
                    else ("no_mapped_trains" if not day_trains else "ok")
                ),
            }
            return _trim_to_limit(out)

        if name == "preparation":
            default_tomorrow = now.date() + datetime.timedelta(days=1)
            date_str = _parse_date_arg(args.get("date"), default_date=default_tomorrow)
            state = self._build_state(now)
            items = [p for p in state["night_prep"] if p["target_date"] == date_str]
            out = {
                **self._base(now, ["勾選完成狀態可直接在旅程夥伴網頁操作，無需透過建議修改"]),
                "date": date_str,
                "items": items,
            }
            return _trim_to_limit(out)

        if name == "propose_change":
            action = args.get("action")
            event_id = args.get("event_id")
            fields = args.get("fields")
            reason = args.get("reason")
            pid, status, err = self._create_proposal(
                action=action,
                event_id=event_id,
                fields=fields,
                reason=reason,
                author=f"Claude（{person}）",
                source="mcp",
            )
            if pid is None:
                raise ToolError(err or "送出建議失敗")
            return {
                **self._base(now, ["修改尚未套用，請告訴使用者已送出並等待管理者核准"]),
                "id": pid,
                "status": "pending",
                "message": "已送出，等管理者核准",
            }

        raise ToolError(f"未知的工具：{name}")

    def handle(self, msg, person: str) -> dict | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            return rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
        method = msg["method"]
        mid = msg.get("id")
        if "id" not in msg:
            return None
        params = msg.get("params") or {}

        if method == "initialize":
            asked = params.get("protocolVersion") if isinstance(params, dict) else None
            version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return rpc_result(mid, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": SERVER_NAME,
                    "title": "旅程夥伴",
                    "version": SERVER_VERSION,
                },
                "instructions": INSTRUCTIONS,
            })
        if method == "ping":
            return rpc_result(mid, {})
        if method == "tools/list":
            return rpc_result(mid, {"tools": TOOLS})
        if method in ("resources/list", "prompts/list", "resources/templates/list"):
            key = {
                "resources/list": "resources",
                "prompts/list": "prompts",
                "resources/templates/list": "resourceTemplates",
            }[method]
            return rpc_result(mid, {key: []})
        if method == "tools/call":
            if not isinstance(params, dict):
                return rpc_error(mid, -32602, "params must be an object")
            name = params.get("name")
            args = params.get("arguments") or {}
            if name not in TOOL_NAMES:
                return rpc_error(mid, -32602, f"unknown tool: {name}")
            if not isinstance(args, dict):
                return rpc_error(mid, -32602, "arguments must be an object")
            try:
                data = self.call(name, args, person)
                return rpc_result(mid, {
                    "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                    "structuredContent": data,
                    "isError": False,
                })
            except ToolError as exc:
                return rpc_result(mid, {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                })
            except HTTPException as exc:
                return rpc_result(mid, {
                    "content": [{"type": "text", "text": str(exc.detail)}],
                    "isError": True,
                })
            except (TypeError, ValueError, OverflowError) as exc:
                return rpc_result(mid, {
                    "content": [{"type": "text", "text": f"參數錯誤：{exc}"}],
                    "isError": True,
                })
        return rpc_error(mid, -32601, f"method not found: {method}")
