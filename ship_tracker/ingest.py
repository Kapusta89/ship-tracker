"""Передача свежих позиций от приложения боту.

Open Waters ограничивает число одновременных соединений на один токен, поэтому
поток поднимает только приложение (оно и так открыто у владельца). Бот на
сервере своих соединений не открывает: он принимает координаты, которые
приложение уже получило и записало в базу, по HTTP.

Формат запроса (POST, JSON)::

    {"version": 1,
     "sent_at": "2026-12-07T20:00:00",
     "vessels": [{"mmsi": "272123456", "lat": 45.1, "lon": 29.6,
                  "sog": 9.4, "cog": 187.0, "ts": "2026-12-07T19:59:31",
                  "name": "...", "ship_type": "Танкер", "destination": "..."}]}

Секрет приёма передаётся заголовком `X-Ship-Token`; без него сервер отвечает
403 и ничего не пишет.
"""

import json
from datetime import datetime, timedelta

import requests

from store import parse_iso

HEADER = "X-Ship-Token"
PATH = "/ingest"
PROTOCOL = 1
MAX_ITEMS = 6000
TIMEOUT = 25


def _with_offset(value):
    """Время позиции с часовым поясом приложения.

    В базе хранится местное время без пояса. Передать его как есть нельзя:
    бот на сервере живёт в своём поясе (UTC) и записал бы позиции на часы
    вперёд — такая метка «из будущего» затирала бы потом всё свежее.
    """
    moment = parse_iso(value)
    if moment is None:
        return value
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.isoformat(timespec="seconds")


def recent_positions(store, minutes=10.0, limit=MAX_ITEMS) -> list:
    """Последняя позиция каждого судна, обновлённая за `minutes` минут."""
    try:
        minutes = max(1.0, float(minutes))
    except (TypeError, ValueError):
        minutes = 10.0
    since = (datetime.now() - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    rows = store.conn.execute(
        "SELECT p.mmsi, p.lat, p.lon, p.sog, p.cog, p.ts,"
        "       v.name, v.type_label, v.destination"
        "  FROM positions p"
        "  JOIN vessels v ON v.mmsi = p.mmsi"
        " WHERE p.ts >= ?"
        "   AND p.ts = (SELECT MAX(q.ts) FROM positions q WHERE q.mmsi = p.mmsi)"
        " ORDER BY p.ts DESC"
        " LIMIT ?", (since, int(limit))).fetchall()
    items = []
    for row in rows:
        if row["lat"] is None or row["lon"] is None:
            continue
        items.append({
            "mmsi": str(row["mmsi"]),
            "lat": row["lat"],
            "lon": row["lon"],
            "sog": row["sog"],
            "cog": row["cog"],
            "ts": _with_offset(row["ts"]),
            "name": row["name"],
            "ship_type": row["type_label"],
            "destination": row["destination"],
        })
    return items


def build_payload(store, minutes=10.0) -> dict:
    return {
        "version": PROTOCOL,
        "sent_at": datetime.now().isoformat(timespec="seconds"),
        "vessels": recent_positions(store, minutes),
    }


def publish(store, url, token, minutes=10.0, log=None) -> int:
    """Отправляет боту последние позиции. Возвращает, сколько ушло."""
    payload = build_payload(store, minutes)
    items = payload["vessels"]
    if not items:
        return 0
    response = requests.post(url, json=payload, timeout=TIMEOUT,
                             headers={HEADER: token,
                                      "User-Agent": "ShipTracker/ingest"})
    if response.status_code != 200:
        raise RuntimeError(f"приём позиций ответил HTTP {response.status_code}")
    if log is not None:
        try:
            answer = response.json()
        except ValueError:
            answer = {}
        accepted = answer.get("accepted")
        log(f"Позиции отправлены боту: {len(items)}"
            + (f", принято {accepted}" if accepted is not None else ""))
    return len(items)


def apply_payload(core, payload) -> dict:
    """Кладёт присланные позиции в базу бота: координаты и паспорт судна."""
    if not isinstance(payload, dict):
        raise ValueError("ожидался объект JSON")
    items = payload.get("vessels")
    if not isinstance(items, list):
        raise ValueError("в запросе нет списка vessels")
    accepted = rejected = 0
    for item in items[:MAX_ITEMS]:
        if not isinstance(item, dict):
            rejected += 1
            continue
        mmsi = str(item.get("mmsi") or "").strip()
        lat, lon = item.get("lat"), item.get("lon")
        moment = parse_iso(item.get("ts"))
        if moment is not None and moment.tzinfo is not None:
            # время пришло с поясом отправителя — переводим в местное время бота,
            # в котором лежат все остальные записи базы
            moment = moment.astimezone().replace(tzinfo=None)
        if not mmsi or lat is None or lon is None or moment is None:
            rejected += 1
            continue
        sog, cog = item.get("sog"), item.get("cog")
        core.store.save_source_position(mmsi, "openwaters", lat, lon,
                                        sog, cog, moment)
        if core._accept_position(mmsi, lat, lon, sog, cog, moment, "openwaters"):
            accepted += 1
        else:
            rejected += 1
        # паспорт судна приходит вместе с позицией: имя, тип, назначение
        fields = {}
        for field, key in (("name", "name"), ("type_label", "ship_type"),
                           ("destination", "destination")):
            value = item.get(key)
            if value not in (None, ""):
                core.store.save_field(mmsi, field, value, moment, "openwaters")
                fields[field] = value
        if fields:
            core.store.upsert_static(mmsi, **fields)
    return {"accepted": accepted, "rejected": rejected,
            "items": min(len(items), MAX_ITEMS)}


def render(payload) -> str:
    """Короткое описание запроса — для журнала и ручной проверки."""
    return json.dumps({"version": payload.get("version"),
                       "vessels": len(payload.get("vessels") or [])},
                      ensure_ascii=False)
