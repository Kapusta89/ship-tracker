"""Ядро приложения: настройки, приём AIS, геозоны, фильтр цели и алерты.

Логика целиком повторяет условие задания, но уже на реальных данных:

    тип = танкер (AIS Type 80–89)
    назначение (AIS Destination) содержит наш порт (Измаил, Вилково, Затока,
        Черноморск, Одесса, Южный, Очаков)
    отправление (последний порт, из которого судно вышло по нашим данным)
        содержит один из портов отправления из настроек

Порт отправления AIS не передаёт, поэтому программа определяет его сама:
входит судно в геозону порта — открывается визит, выходит — визит
закрывается и порт становится «откуда вышел».
"""

import functools
import json
import math
import queue
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import net
import places
import requests

import ais_feed
import analysis
import cargo
import flags
import forecast
import geo
import metrics
import portcalls
import services_feed
import watch
from store import Store, parse_iso

# Повторы запросов при обрывах DNS/TLS — общий сетевой слой.
net.install()

APP_DIR = (Path(sys.executable).resolve().parent
           if getattr(sys, "frozen", False) else Path(__file__).resolve().parent)
DATA_DIR = APP_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "ship_tracker.db"

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"

# пауза между внеочередными опросами источников по кнопке «Обновить»
MIN_SOURCE_POLL_SECONDS = 15.0

# Позиция старше этого возраста не показывается вообще: это уже не обстановка
MAX_VIEW_AGE_HOURS = 9.0

# Предел правдоподобной скорости судна: быстрее этого — не судно, а ошибка
# источника (чужая точка, перепутанный MMSI). 60 узлов с большим запасом
# больше любого судна в нашем районе.
MAX_SPEED_KNOTS = 60.0
# Служебные значения AIS: 102.3 узла — «скорость не передана», COG 360 и
# heading 511 — «курса нет». В карточке они выглядели как «курс -1°».
NO_SPEED_KNOTS = 102.2
NO_HEADING = 511


def valid_coordinates(lat, lon) -> bool:
    """Диапазон координат и отсев пустой точки (0, 0)."""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return False
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return False
    if abs(lat) < 1e-6 and abs(lon) < 1e-6:
        return False
    return True


def clean_motion(sog=None, cog=None, heading=None):
    """Убирает служебные значения AIS, оставляя None вместо «не передано»."""
    def number(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    speed = number(sog)
    if speed is not None and (speed < 0 or speed >= NO_SPEED_KNOTS):
        speed = None
    course = number(cog)
    if course is not None and not (0.0 <= course < 360.0):
        course = None
    direction = number(heading)
    if direction is not None and (direction == NO_HEADING
                                  or not (0.0 <= direction < 360.0)):
        direction = None
    return speed, course, direction


JUNK_DESTINATIONS = {"", "-", "—", "–", "N/A", "NA", "NONE", "NULL", "UNKNOWN",
                     "TBN", "TBA", "FOR ORDERS", "ORDERS", "OFFSHORE", "SEA",
                     "AT SEA", "HIGH SEAS", "0"}


def valid_static_field(field, value):
    """Проверяет паспортное поле и возвращает очищенное значение или None.

    Агрегаторы присылают «—» вместо назначения, осадку 40 м и тип 0. Такие
    значения нельзя пускать в базу: они вытесняют настоящие данные и выглядят
    как факт. Диапазоны проверяются для каждого поля отдельно.
    """
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text:
        return None
    upper = " ".join(text.upper().split())
    if field == "destination":
        if upper in JUNK_DESTINATIONS or len(text) < 2 or len(text) > 40:
            return None
        return " ".join(text.split())
    if field == "name":
        if upper in {"-", "—", "UNKNOWN", "N/A", "NO NAME", "NONAME", "TEST",
                     "DEMO", "EXAMPLE", "SAMPLE"} or len(text) > 60:
            return None
        return text
    if field == "imo":
        digits = "".join(ch for ch in text if ch.isdigit())
        # часть источников дополняет 7-значный IMO нулями до 9 знаков
        while len(digits) > 7 and digits.endswith("0"):
            digits = digits[:-1]
        return digits if len(digits) == 7 and digits != "0000000" else None
    if field == "callsign":
        if upper in {"-", "—", "N/A", "NA", "UNKNOWN", "0", "NONE"}:
            return None
        return text if 2 <= len(text) <= 12 else None
    if field == "type_code":
        try:
            code = int(float(value))
        except (TypeError, ValueError):
            return None
        return code if 20 <= code <= 99 else None
    if field == "type_label":
        if upper in {"-", "—", "UNKNOWN", "N/A", "NONE"}:
            return None
        return text if len(text) <= 40 else None
    if field == "draft":
        try:
            draft = float(value)
        except (TypeError, ValueError):
            return None
        return round(draft, 2) if 0 < draft <= 30 else None
    if field == "length_m":
        try:
            length = float(value)
        except (TypeError, ValueError):
            return None
        return round(length, 1) if 5 <= length <= 500 else None
    if field == "beam_m":
        try:
            beam = float(value)
        except (TypeError, ValueError):
            return None
        return round(beam, 1) if 2 <= beam <= 80 else None
    if field == "eta_declared":
        # источники пишут ETA и полями AIS, и строкой «MM-DD HH:MM»: в базе
        # всегда ISO, иначе карточка не могла разобрать срок прибытия
        return ais_feed.parse_eta(value)
    return text


class AppError(Exception):
    """Ошибка, которую можно показать пользователю как есть."""


DEFAULT_CONFIG = {
    "api_key": "",
    "openwaters_token": "",
    "use_openwaters": True,
    "use_snapshot": True,
    # Open Waters ограничивает число соединений на токен, поэтому поток держит
    # только приложение, а бот на сервере получает те же позиции по HTTP.
    # publish_url/publish_token — куда и с каким секретом шлёт приложение,
    # ingest_port/ingest_token — где и с каким секретом принимает бот,
    # feed_from_app — бот не открывает своих соединений Open Waters.
    "publish_url": "",
    "publish_token": "",
    "publish_minutes": 1.0,
    "ingest_port": 0,
    "ingest_token": "",
    "feed_from_app": False,
    # снимок района опрашивается раз в минуту: это самый частый бесплатный
    # источник, который отдаёт свежие позиции тысяч судов (медиана 2-3 мин)
    "snapshot_minutes": 1,
    # как часто писать трек судна в базу: живой AIS приходит чаще, но история
    # нужна для расчёта хода и стоянок — 15 с хватает, запись дешевле минуты
    "position_interval_seconds": 15,
    "snapshot_max_age_hours": 6,
    # слежение за нашими судами по MMSI по всему миру (AISStream FiltersShipMMSI):
    # единственный бесплатный способ увидеть судно, ушедшее за пределы района
    "use_mmsi_watch": True,
    # AISStream: 3 подписки на аккаунт и 200 MMSI в одной подписке. Слежение
    # по MMSI идёт отдельными соединениями (до `mmsi_watch_connections`),
    # а всего их не больше `ais_connection_limit` — районный поток тоже ест слот.
    "mmsi_watch_connections": 3,
    "ais_connection_limit": 3,
    # как часто пересобирать список MMSI на живом соединении: суда в пути
    # поднимаются выше стоящих, чтобы лимит тратился на актуальные
    "mmsi_refresh_minutes": 10,
    # районный поток AISStream (живые позиции всего трафика в прямоугольниках).
    # Если освободить его слот, MMSI-слежение получит третье соединение.
    "use_area_feed": True,
    # сколько часов позиция считается «сейчас в море», а не историей
    "sea_fresh_hours": 12,
    "port_watch_km": 30,
    # всё, что попадает в этот радиус от любого нашего порта, — «своё» судно:
    # пишется в базу и показывается во вкладке «Все суда» (800–1000 км)
    "area_radius_km": 900,
    # дальние районы наблюдения: суда, идущие к нашим портам через Средиземное
    # море, за 800–1500 км от Дуная. Снимок района такие суда не видит, поэтому
    # они запрашиваются отдельными прямоугольниками. Судно попадает в базу
    # только если у него в Destination наш порт (остальной трафик отсеивается).
    "far_boxes": [
        [[35.0, 22.0], [42.0, 30.0]],   # Мраморное и Эгейское моря, Босфор
        [[30.0, 25.0], [38.0, 36.0]],   # восток Средиземного: Кипр, Левант
        [[30.0, 10.0], [38.0, 25.0]],   # центр Средиземного: Италия, Греция
    ],
    "use_history": True,
    "use_vf": False,
    "use_vfa": False,
    "use_mt": False,
    "use_mst": False,
    "use_dt": False,
    # бесплатные открытые источники: ожидаемые прибытия AIS-catcher,
    # профили и разрывы AIS в Global Fishing Watch (нужен токен)
    "use_aci": True,
    "aci_minutes": 60,
    # сколько часов сигнал AIS-catcher считается свежим для «Ожидаемых»:
    # страницу порта сервер обновляет сам, судно может молчать час
    "expected_fresh_hours": 6,
    # публичные карты судов без ключа: дают позиции всех судов района
    "use_gor": True,
    "gor_minutes": 15,
    "use_mlive": True,
    "mlive_minutes": 15,
    # карточки судов Ship Radar 24: тип, осадка, размеры, позывной, назначение
    "use_srd": True,
    "srd_minutes": 15,
    # ShipFinder: публичная карта без ключа, точечно по нашим судам
    "use_sfp": True,
    "sfp_minutes": 5,
    "sfp_limit": 12,
    "sfp_stale_minutes": 5,
    # Новые источники: публичные карточки Maritime Optima (то же приложение,
    # что ShipAtlas), справочник типов MarineLink и каталог ShipNext по токену
    "use_mo": True,
    "mo_minutes": 30,
    "use_sa": True,
    "sa_minutes": 40,
    "use_mlink": True,
    "use_sn": False,
    "sn_key": "",
    "sn_minutes": 60,
    # Резерв, когда живой AIS молчит: альтернативные источники опрашиваются
    # чаще и по большему числу судов, пока данные не вернутся.
    "failover_minutes": 8,
    "failover_poll_minutes": 3,
    "failover_limit": 40,
    "use_gfw": False,
    "gfw_key": "",
    "gfw_minutes": 60,
    "gfw_days": 7,
    "gfw_max_vessels": 60,
    # платные/ключевые источники: Datalastic (x-api-key) и AISHub (логин)
    "use_dat": False,
    "dat_key": "",
    "dat_minutes": 600,
    "dat_max_vessels": 10,
    "use_aishub": False,
    "aishub_key": "",
    "aishub_minutes": 600,
    "vf_key": "",
    "mt_key": "",
    "mst_key": "",
    "mst_minutes": 120,
    "mst_daily_coins": 150,
    "mst_max_vessels": 40,
    # ожидаемые прибытия VesselFinder: суда с нашим портом в Destination
    "vfa_minutes": 720,
    "vfa_lookahead_minutes": 720,
    "vfa_max_records": 40,
    "vfa_daily_coins": 300,
    "bounding_boxes": geo.DEFAULT_BOUNDING_BOXES,
    "message_types": ["PositionReport", "ExtendedClassBPositionReport",
                      "StandardClassBPositionReport", "ShipStaticData",
                      "StaticDataReport"],
    "ports": geo.DEFAULT_PORTS,
    "filter_destinations": ["IZMAIL", "VYLKOVE", "ZATOKA", "CHORNOMORSK",
                           "ODESSA", "YUZHNY", "OCHAKIV"],
    "filter_origins": ["ODESSA", "CHORNOMORSK", "YUZHNY", "OCHAKIV"],
    "trip_window_hours": 96,
    "min_speed_knots": 2.0,
    "alert_cooldown_hours": 6,
    # Сторож за отдельными судами: список правил вида
    # {"mmsi": "…", "enter_km": 50, "port": "IZMAIL",
    #  "destination": true, "silent_hours": 6}. Работает независимо от
    # общего фильтра `filter_origins`/`filter_destinations`.
    "watch_rules": [],
    "stale_minutes": 15,
    # Судно, у которого позиция старше этого срока, не показываем ни на радаре,
    # ни во вкладках: это уже не обстановка, а мусор в списке.
    "hide_after_hours": 20,
    # Постоянное обновление координат всех судов прямыми запросами к Open Waters:
    # полный круг по базе занимает минуты, а не часы, как при ожидании AIS.
    "bulk_refresh_enabled": True,
    "bulk_refresh_workers": 6,
    "bulk_refresh_batch": 200,
    "bulk_refresh_pause_seconds": 5,
    # Бесплатный ключ VesselAPI (150 вызовов в месяц): перед тем как убрать
    # устаревшее судно со всех вкладок, им проверяется его AIS-позиция.
    "vesselapi_key": "",
    "stale_lookup_limit": 6,
    # Стоящее в порту или на рейде судно не двигается: его позиция остаётся
    # верной дольше, чем у идущего. 0 — не разрешать вовсе.
    "berth_stale_hours": 9,
    # Стоящее судно без пункта назначения в AIS в этом радиусе от нашего
    # порта считается нашим: это якорная стоянка у порта, а не чужой трафик.
    "berth_watch_km": 20,
    # суда без нашего порта в AIS, идущие к нам по курсу: осторожный фильтр
    "approach_radius_km": 300,
    "approach_angle_deg": 25,
    "approach_min_sog": 1.5,
    "approach_min_closing_km": 2.0,
    "approach_min_track_minutes": 15,
    "approach_confirm_hits": 2,
    "approach_confirm_minutes": 10,
    "history_days": 7,
    # Окно сборки стоянок по своим позициям: все суда, которые были в наших
    # портах за эти дни, попадают в историю для аналитики.
    "visits_backfill_days": 4,
    "forget_vessels_hours": 24,
    "telegram_token": "",
    "telegram_chat_id": "",
    "telegram_commands": True,
}

# MMSI демо-судов из старых версий с тестовым потоком: их удаляем из базы,
# чтобы на карте оставались только настоящие суда AIS.
# Порты соседей: судно с таким портом в AIS не считается идущим к нам,
# даже если по курсу оно пока совпадает с направлением на наш порт.
FOREIGN_PORTS = ("CONSTANTA", "CONSTANTZA", "AGIGEA", "MIDIA", "MANGALIA",
                 "VARNA", "BURGAS", "SOZOPOL", "BALCHIK", "RENI", "RENII",
                 "GALATI", "GALATZ", "BRAILA", "TULCEA", "SULINA", "SFANTU",
                 "ISTANBUL", "BOSPHORUS", "AMBARLI", "TUZLA", "NOVOROSSIYSK",
                 "POTI", "BATUMI", "SAMSUN", "TRABZON", "KARASU", "EREĞLI")

LEGACY_DEMO_MMSI = ("272123456", "272654321", "272998877", "272001122",
                    "272445566", "272334455")


# ------------------------------------------------------------------ настройки

def merge_ports(saved, defaults) -> list:
    """Дополняет список портов новыми по умолчанию, не трогая свои геозоны."""
    result = []
    seen = set()
    defaults_by_name = {str(port["name"]).strip().upper(): port for port in defaults}
    for port in list(saved or []):
        if not isinstance(port, dict) or not port.get("name"):
            continue
        port = dict(port)
        # UN/LOCODE нужен внешним API; в старых настройках его нет
        default = defaults_by_name.get(str(port["name"]).strip().upper())
        if default and not port.get("locode") and default.get("locode"):
            port["locode"] = default["locode"]
        result.append(port)
        seen.add(str(port["name"]).strip().upper())
    for port in defaults:
        if port["name"].upper() not in seen:
            result.append(dict(port))
    return result


def _is_legacy_boxes(boxes) -> bool:
    """Совпадает ли район подписки со старым узким прямоугольником вдоль Дуная."""
    def normalized(value):
        try:
            return sorted(tuple(sorted((round(p[0], 3), round(p[1], 3)) for p in box))
                          for box in value)
        except (TypeError, ValueError, IndexError):
            return None

    current = normalized(boxes)
    if current is None:
        return False
    for legacy in geo.LEGACY_BOUNDING_BOXES:
        if normalized(legacy) == current:
            return True
    return False


def ensure_boxes(boxes, ports) -> list:
    """Расширяет район подписки, чтобы в него попадали все настроенные порты.

    Без этого порт есть в списке, но сообщений AIS по нему не приходит:
    AISStream присылает только то, что попало в прямоугольник подписки.
    """
    cleaned = []
    for box in boxes or []:
        try:
            (lat1, lon1), (lat2, lon2) = box
            cleaned.append([[float(lat1), float(lon1)], [float(lat2), float(lon2)]])
        except (TypeError, ValueError):
            continue
    if not cleaned:
        return json.loads(json.dumps(geo.DEFAULT_BOUNDING_BOXES))
    if _is_legacy_boxes(cleaned):
        # старый район вдоль Дуная без моря — приёмников AIS там нет, поток молчит
        return json.loads(json.dumps(geo.DEFAULT_BOUNDING_BOXES))

    south = min(min(corner[0][0], corner[1][0]) for corner in cleaned)
    west = min(min(corner[0][1], corner[1][1]) for corner in cleaned)
    north = max(max(corner[0][0], corner[1][0]) for corner in cleaned)
    east = max(max(corner[0][1], corner[1][1]) for corner in cleaned)
    changed = False
    for port in ports or []:
        try:
            lat, lon = float(port["lat"]), float(port["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (south <= lat <= north and west <= lon <= east):
            south, west = min(south, lat), min(west, lon)
            north, east = max(north, lat), max(east, lon)
            changed = True
    if not changed:
        return cleaned
    radius = 0.35  # запас вокруг дальнего порта, чтобы видеть подходы
    return [[[round(south - radius, 2), round(west - radius, 2)],
             [round(north + radius, 2), round(east + radius, 2)]]]


def load_config(path=None) -> dict:
    path = Path(path) if path else CONFIG_PATH
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise AppError(f"Не удалось прочитать настройки {path.name}: {error}")
        if isinstance(saved, dict):
            config.update(saved)
    config["ports"] = merge_ports(config.get("ports"), geo.DEFAULT_PORTS)
    config["bounding_boxes"] = ensure_boxes(config.get("bounding_boxes"), config["ports"])
    # пустой/null в файле не должен отключать дальние районы: без них суда,
    # идущие к нам из Средиземного моря, вообще не видны
    if not config.get("far_boxes"):
        config["far_boxes"] = [list(box) for box in DEFAULT_CONFIG["far_boxes"]]
    # Типы AIS-сообщений: старые сохранённые настройки не должны отключать
    # позиции Class B и статические данные — иначе поток «молчит» по части судов
    types = [str(item) for item in (config.get("message_types") or [])]
    for name in ("PositionReport", "ExtendedClassBPositionReport",
                 "StandardClassBPositionReport", "ShipStaticData",
                 "StaticDataReport", "LongRangeAisBroadcastMessage"):
        if name not in types:
            types.append(name)
    config["message_types"] = types
    return config


def save_config(config: dict, path=None) -> Path:
    path = Path(path) if path else CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# -------------------------------------------------------------- сопоставление

@functools.lru_cache(maxsize=8192)
def norm(value) -> str:
    if value is None:
        return ""
    # split() без аргумента режет по любым пробельным и быстрее re.sub
    return " ".join(str(value).split()).upper()


# Слово в Destination: любые разделители (запятая, «>», «/», скобки) режем один раз.
_WORD_SPLIT = re.compile(r"[^0-9A-Z]+")


def port_matches(value, targets) -> bool:
    """Ищет название порта внутри строки: «IZMAIL», «IZMAIL, UA», «IZMAIL>ODESSA».

    Проверка по готовым словам, а не регуляркой на каждое название: срабатывает
    на каждом сообщении AIS для каждого судна, и старая версия съедала
    секунды на каждом обновлении карты.
    """
    text = norm(value)
    if not text:
        return False
    words = None
    for target in targets or []:
        target = norm(target)
        if not target:
            continue
        if " " in target:
            if target in text:
                return True
            continue
        if words is None:
            words = set(_WORD_SPLIT.split(text))
        if target in words:
            return True
    return False


def matched_port(value, targets):
    """Название цели, которая совпала (для подписи в интерфейсе)."""
    text = norm(value)
    if not text:
        return None
    words = set(_WORD_SPLIT.split(text))
    for target in targets or []:
        target = norm(target)
        if not target:
            continue
        if (target in text) if " " in target else (target in words):
            return target
    return None


def split_list(text) -> list:
    return [part.strip() for part in re.split(r"[,;\n]+", text or "") if part.strip()]


def parse_chat_ids(value) -> list:
    """Все chat_id из настроек: «123, -100456;789» → ['123', '-100456', '789'].

    Один бот может работать на нескольких устройствах: у каждого свой чат,
    поэтому в поле chat_id допускается несколько id через запятую.
    """
    result = []
    for part in re.split(r"[,;\s]+", str(value or "")):
        part = part.strip()
        if not part:
            continue
        # u Telegram id числовые, у групп и каналов они отрицательные
        if part.lstrip("-").isdigit() and part not in result:
            result.append(part)
    return result


def position_stamp(vessel) -> str:
    """Время последней ПОЗИЦИИ судна, а не последнего обновления записи.

    `updated_at` двигается и тогда, когда приходит только паспорт судна
    (GFW, карточки сервисов): позиция при этом остаётся старой, и судно
    выглядело свежим на карте и в таблицах. Для возраста берём `position_at`;
    у старых записей его нет — тогда `updated_at`.
    """
    if not vessel:
        return None
    return vessel.get("position_at") or vessel.get("updated_at")


def position_age_hours(vessel, now=None) -> float:
    """Сколько часов назад судно передало последнюю позицию (None — неизвестно)."""
    stamp = position_stamp(vessel)
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(str(stamp)[:19])
    except (TypeError, ValueError):
        return None
    now = now or datetime.now()
    if moment.tzinfo is not None and now.tzinfo is None:
        now = now.astimezone()
    if moment > now:
        return 0.0
    return (now - moment).total_seconds() / 3600.0


def berth_stale_hours(config) -> float:
    """Сколько часов позиция стоящего судна остаётся актуальной.

    Судно у причала или на рейде не двигается, поэтому его последняя точка
    не врёт так быстро, как точка идущего судна. Сверху порог ограничен
    `MAX_VIEW_AGE_HOURS`: позиция старше 6 часов — уже не обстановка, а история,
    и судно убирается из просмотра, сколько бы оно ни стояло.
    Ноль — максимально жёсткий режим, только `stale_minutes`.
    """
    try:
        hours = max(0.0, float((config or {}).get("berth_stale_hours") or 0))
    except (TypeError, ValueError):
        return 0.0
    return min(hours, MAX_VIEW_AGE_HOURS) if hours else 0.0


def berth_watch_km(config) -> float:
    """Радиус вокруг порта, где стоящее судно без Destination считается нашим.

    Судно, которое молчит о пункте назначения и стоит в 15–25 км от порта,
    обычно ждёт на якоре лоцмана или очереди на обработку. В открытых сетях
    у наших портов такие позиции — часто единственное, что видно.
    """
    try:
        return max(0.0, min(100.0, float((config or {}).get("berth_watch_km") or 0)))
    except (TypeError, ValueError):
        return 0.0


def port_place(vessel, ports, watch_km=0.0) -> dict | None:
    """Где судно относительно портов: у причала, на рейде или нигде.

    Рейд — это стоянка почти без хода в пределах 12 км от границы геозоны
    порта: так стоят суда в ожидании лоцмана и очереди на обработку.
    `watch_km` добавляет якорную стоянку дальше рейда: судно без пункта
    назначения, которое просто стоит в этом радиусе от порта.
    """
    if not vessel or not ports:
        return None
    lat, lon = vessel.get("lat"), vessel.get("lon")
    if lat is None or lon is None:
        return None
    try:
        speed = float(vessel.get("sog") or 0)
    except (TypeError, ValueError):
        speed = 0.0
    port = geo.port_at(lat, lon, ports)
    if port:
        place = "у причала" if speed < 0.5 else "в порту"
        return {"port_name": port.get("name"), "place": place, "port_km": 0.0}
    best = None
    for candidate in ports:
        try:
            km = geo.haversine_km(lat, lon, float(candidate["lat"]), float(candidate["lon"]))
            radius = float(candidate.get("radius_km") or 5.0)
        except (KeyError, TypeError, ValueError):
            continue
        gap = km - radius
        if best is None or gap < best[0]:
            best = (gap, candidate, km)
    if not best:
        return None
    gap, candidate, km = best
    if gap <= 12 and speed <= 1.5:
        place = "рейд: ждёт лоцмана" if speed < 0.5 else "подход к порту"
        return {"port_name": candidate.get("name"), "place": place, "port_km": km}
    # судно не сообщает пункт назначения и просто стоит у порта на якоре
    if (watch_km and speed <= 1.5 and km <= watch_km
            and not norm(vessel.get("destination"))):
        return {"port_name": candidate.get("name"), "place": "стоит у порта",
                "port_km": km}
    return None


def in_port_area(vessel, config) -> bool:
    """Стоит ли судно в порту, на рейде или на якорной стоянке у порта."""
    try:
        return bool(port_place(vessel, (config or {}).get("ports") or [],
                               berth_watch_km(config)))
    except Exception:
        return False


def stale_hours(vessel, config) -> float:
    """Порог устаревания для конкретного судна, в часах.

    Идущие суда — строго `stale_minutes`. Стоящие в порту или на рейде —
    до `berth_stale_hours`, потому что их позиция не меняется.
    """
    try:
        base = float((config or {}).get("stale_minutes") or 15) / 60.0
    except (TypeError, ValueError):
        base = 0.25
    base = max(0.05, base)
    limit = berth_stale_hours(config)
    if limit <= base or not vessel:
        return base
    if not in_port_area(vessel, config):
        return base
    try:
        sog = float(vessel.get("sog"))
    except (TypeError, ValueError):
        sog = None
    if sog is None or sog <= 1.0:
        return limit
    return base


def hide_after_hours(config) -> float:
    """Срок, после которого судно убирается со всех экранов совсем."""
    try:
        hours = float((config or {}).get("hide_after_hours") or 20)
    except (TypeError, ValueError):
        hours = 20.0
    return max(1.0, hours)


def is_abandoned(vessel, config) -> bool:
    """Судно молчит дольше `hide_after_hours` (или позиции нет вовсе)."""
    age = position_age_hours(vessel)
    return age is None or age > hide_after_hours(config)


def is_stale(vessel, config) -> bool:
    """Пора ли помечать судно устаревшим (бледная точка, пометка в карточке)."""
    age = position_age_hours(vessel)
    return age is None or age > stale_hours(vessel, config)


# ------------------------------------------------------------------ телеграм

class TelegramError(AppError):
    pass


def telegram_call(token, method, payload=None, params=None, timeout=30):
    if not (token or "").strip():
        raise TelegramError("Не задан токен бота.")
    try:
        response = net.post_connect_retry(
            TELEGRAM_API.format(token=token.strip(), method=method),
            json=payload, params=params, timeout=timeout)
    except requests.RequestException as error:
        raise TelegramError(f"Нет связи с Telegram: {error}")
    try:
        data = response.json()
    except ValueError:
        raise TelegramError(f"Telegram ответил HTTP {response.status_code}: {response.text[:200]}")
    if not data.get("ok"):
        raise TelegramError(f"Telegram отказал ({response.status_code}): {data.get('description')}")
    return data.get("result")


def send_telegram(token, chat_id, text):
    if not str(chat_id or "").strip():
        raise TelegramError("Не задан chat_id получателя.")
    return telegram_call(token, "sendMessage", {
        "chat_id": str(chat_id).strip(),
        "text": text,
        "disable_web_page_preview": True,
    })


def fmt_number(value) -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    return str(int(number)) if number.is_integer() else f"{number:.1f}"


def fmt_tons(value) -> str:
    """Тонны с разделением разрядов: «5 112»."""
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{round(number):,}".replace(",", " ")


def build_alert_text(target: dict) -> str:
    lines = [
        "🚨 ЦЕЛЬ В ДВИЖЕНИИ",
        f"Судно: {target.get('name') or target.get('mmsi')}",
    ]
    if target.get("imo"):
        lines.append(f"IMO: {target['imo']}")
    lines += [
        f"MMSI: {target.get('mmsi')}",
        f"Флаг: {flag_line(target)}",
        f"Маршрут: {target.get('origin')} → {target.get('destination')}",
        f"Скорость: {fmt_number(target.get('sog'))} уз · Осадка: {fmt_number(target.get('draft'))} м",
        f"Координаты: {fmt_number(target.get('lat'))}, {fmt_number(target.get('lon'))}",
        f"Прибытие: {eta_line(target)}",
        f"Время: {datetime.now():%d.%m.%Y %H:%M}",
        f"https://www.marinetraffic.com/en/ais/details/ships/mmsi:{target.get('mmsi')}",
    ]
    return "\n".join(lines)


def flag_line(target: dict) -> str:
    """Страна флага для алерта: эмодзи + название + ISO-код."""
    country = target.get("country") or ""
    emoji = target.get("flag_emoji") or ""
    iso2 = target.get("flag_iso") or ""
    if not country:
        return "не определён по MMSI"
    text = f"{emoji} {country}".strip()
    if iso2:
        text += f" ({iso2})"
    return text


def fmt_moment(moment) -> str:
    return moment.strftime("%d.%m.%Y %H:%M") if moment else "—"


def duration_text(hours) -> str:
    """«через 2 д 4 ч» / «через 35 мин»."""
    if hours is None:
        return ""
    minutes = int(round(float(hours) * 60))
    if minutes < 60:
        return f"через {max(1, minutes)} мин"
    days, rest = divmod(minutes, 24 * 60)
    hours_left, minutes_left = divmod(rest, 60)
    if days:
        return f"через {days} д {hours_left} ч"
    return f"через {hours_left} ч {minutes_left:02d} мин"


def span_text(hours) -> str:
    """Длительность без «через»: «35 мин», «2 ч 05 мин», «1 д 3 ч»."""
    if hours is None:
        return "—"
    minutes = int(round(float(hours) * 60))
    if minutes < 1:
        return "меньше минуты"
    if minutes < 60:
        return f"{minutes} мин"
    days, rest = divmod(minutes, 24 * 60)
    hours_left, minutes_left = divmod(rest, 60)
    if days:
        return f"{days} д {hours_left} ч"
    return f"{hours_left} ч {minutes_left:02d} мин"


def eta_line(target: dict) -> str:
    """Расчётное прибытие + заявленное капитаном (если AIS его передал)."""
    parts = []
    calculated = target.get("eta_calc")
    if calculated:
        parts.append(f"{fmt_moment(calculated)} (расчёт {duration_text(target.get('eta_hours'))},"
                     f" {fmt_number(target.get('distance_km'))} км)")
    declared = parse_iso(target.get("eta_declared"))
    if target.get("eta_declared"):
        parts.append(f"{fmt_moment(declared)} (по AIS)" if declared
                     else str(target["eta_declared"]))
    return "; ".join(parts) if parts else "нет данных (нет скорости или порта)"


# ---------------------------------------------------------------------- ядро

class RadarCore:
    """Крутит поток AIS, пишет в базу и поднимает алерты."""

    def __init__(self, config: dict, store: Store, log=None, on_alert=None):
        self.config = config
        self.store = store
        self.log = log or (lambda message: None)
        self.on_alert = on_alert or (lambda alert: None)
        self.stop_event = threading.Event()
        self.events = queue.Queue(maxsize=20000)
        self.feed = None
        self.feeds = []
        self.consumer = None
        self.alerts_enabled = True
        self.stats = {
            "events": 0, "positions": 0, "static": 0, "alerts": 0,
            "dropped": 0, "last_event": None, "started_at": None,
        }
        self._last_stored = {}
        self._local_alerts = {}
        self._alert_queue = queue.Queue()
        self.alert_worker = None
        self._last_housekeeping = 0.0
        # суда без нашего порта в AIS, которые по ходу идут к нам:
        # {mmsi: {port, km, angle, closing_km, first, last, hits, confirmed}}
        self._approach = {}
        self.service_status = {}
        self.on_service_status = None
        # суда из списка «нужно видеть всегда» (`pinned_mmsis`): их не отсекают
        # правила связи с портами — иначе судно, у которого в AIS чужой порт,
        # пропадает с радара и из списков, хотя его специально отслеживают
        self.pinned_mmsis = self._load_pinned(config)
        # сторож за конкретными судами: правила их не отсекают ни на радаре,
        # ни в базах, а сообщения идут мимо общего фильтра алертов
        self.watch_rules = watch.load_rules(config)
        self.watch_state = watch.load_state()
        self._source_conflict = {}
        self._feed_lock = None
        self.feed_elsewhere = False
        # карточки одного судна могли запросить два потока сразу (автообновление
        # и кнопка) — поток карточек один на всё приложение, с общей сессией
        self._card_feed = None
        self._card_feed_lock = threading.Lock()
        # сообщение о лимите Open Waters пишется в журнал окна
        try:
            ais_feed.set_openwaters_log(self.log)
        except Exception:
            pass

    # ------------------------------------------------------------ запуск
    def start(self, feed=True, services=True):
        """Поднимает приём AIS и разбор событий.

        `feed=False` — режим бота, поднятого окном: AIS принимает само окно,
        а бот только читает общую базу. Иначе зависший бот уносит с собой
        поток AIS, и окно навсегда показывает старые данные.

        `services=False` — не опрашивать внешние сервисы: их уже опрашивает
        окно, а второй набор запросов только делит лимиты сайтов (у Open
        Waters — 120 запросов в минуту на адрес) и даёт отказы 429.
        """
        self._start_publisher()
        if self.feed and self.feed.is_alive():
            return
        if self.feed_elsewhere and any(feed.is_alive() for feed in self.feeds):
            return
        if not feed:
            self.feed_elsewhere = True
            self.stop_event = threading.Event()
            self.events = queue.Queue(maxsize=20000)
            self._start_consumer()
            if services:
                self._start_services()
                self._start_startup_refresh()
            return
        # AIS принимает только один процесс: второй читает уже готовую базу
        lock = claim_feed_lock(self.store)
        if lock is None:
            self.feed_elsewhere = True
            self.log("Поток AIS уже принимается другим процессом — "
                     "данные берутся из общей базы.")
            # свои AIS-потоки не поднимаем, но внешние API по ключу работают:
            # их события всё равно надо разбирать и складывать в общую базу
            self.stop_event = threading.Event()
            self.events = queue.Queue(maxsize=20000)
            self._start_consumer()
            self._start_services()
            self._start_startup_refresh()
            return
        self._feed_lock = lock
        self.feed_elsewhere = False
        # новый event и очередь на каждый запуск: старые потоки видят свой (уже поднятый) флаг
        self.stop_event = threading.Event()
        self.events = queue.Queue(maxsize=20000)
        self.stats["started_at"] = datetime.now()
        self._start_alert_worker()
        # сторож за отдельными судами проверяет потерю связи по таймеру:
        # сообщений AIS от пропавшего судна нет, значит и события нет
        self._start_watch_worker()
        self._start_consumer()
        self._start_feed()
        self._start_startup_refresh()

    def _start_publisher(self):
        """Отправляет боту свежие позиции из базы, если задан адрес приёма.

        Работает только у приложения: оно держит соединения Open Waters.
        Бот адреса не задаёт и ничего не отправляет.
        """
        url = (self.config.get("publish_url") or "").strip()
        token = (self.config.get("publish_token") or "").strip()
        if not url or not token:
            return
        thread = getattr(self, "_publish_thread", None)
        if thread is not None and thread.is_alive():
            return
        try:
            minutes = float(self.config.get("publish_minutes") or 1.0)
        except (TypeError, ValueError):
            minutes = 1.0
        minutes = max(0.5, minutes)
        self._publish_stop = threading.Event()
        self._publish_thread = threading.Thread(
            target=self._publish_worker, args=(url, token, minutes),
            daemon=True, name="publish-positions")
        self._publish_thread.start()
        self.log(f"Свежие позиции уходят боту на {url} каждые {minutes:g} мин: "
                 "Open Waters подключается только приложение.")

    def _publish_worker(self, url, token, minutes):
        import ingest
        stop = self._publish_stop
        failed = False
        # Первая отправка — почти сразу после старта: бот должен получить
        # данные приложения за несколько секунд, а не через интервал.
        delay = 5.0
        while not stop.wait(delay):
            delay = minutes * 60.0
            try:
                sent = ingest.publish(self.store, url, token, minutes * 3.0)
            except Exception as error:
                if not failed:
                    self.log(f"Позиции боту не отправлены: {net.brief_error(error)}"
                             " — повторю сам.")
                failed = True
                continue
            if failed:
                self.log("Отправка позиций боту восстановлена.")
                failed = False
            if sent:
                self.stats["published"] = self.stats.get("published", 0) + sent

    def _start_feed(self):
        config = self.config
        # в базе не должно остаться демо-судов прошлых версий: только настоящие
        removed = self.store.purge_vessels(list(LEGACY_DEMO_MMSI))
        self._last_stored.clear()
        self._local_alerts.clear()
        if removed:
            self.log(f"Из базы убраны демо-суда прежней версии: {removed}. "
                     f"Остаются только реальные суда AIS.")
        dropped = self.purge_unrelated(48)
        if dropped:
            self.log(f"Из базы убраны суда без связи с нашими портами дольше двух суток: "
                     f"{dropped}. В списках и на карте остаются только связанные с портами.")
        self.feed = None
        self.feeds = []
        # Основной поток AISStream
        api_key = (config.get("api_key") or "").strip()
        # Слотов на AISStream всего три на аккаунт (и на IP): каждый поток —
        # отдельное соединение, четвёртое сервер отклоняет. Поэтому сначала
        # считаем, сколько слотов занято районом и Open Waters, а оставшиеся
        # раздаём MMSI-слежению.
        try:
            slots_total = max(1, int(config.get("ais_connection_limit") or 3))
        except (TypeError, ValueError):
            slots_total = 3
        slots_used = 0
        if api_key and config.get("use_area_feed", True):
            feed1 = ais_feed.AISStreamFeed(
                api_key, config.get("bounding_boxes"),
                config.get("message_types"), self._receive, self.log, self.stop_event,
                stream_url=ais_feed.STREAM_URL, name="ais-feed")
            feed1.start()
            self.feed = feed1
            self.feeds.append(feed1)
            slots_used += 1
        elif not api_key:
            self.log("API-ключ AISStream не задан — основной поток не запущен.")
        else:
            self.log("Районный поток AISStream отключён (use_area_feed: false) — "
                     "трафик района берём из снимка, а слот отдан MMSI-слежению.")
        # Дополнительный поток Open Waters AIS (совместим с протоколом)
        # Поток Open Waters без своего токена сервер закрывает сразу
        # (1008: Api Key Is Not Valid), поэтому без токена его не запускаем:
        # иначе поток только жрёт соединения и пишет ошибки в журнал.
        ow_token = (config.get("openwaters_token") or "").strip()
        # Соединения Open Waters держит приложение: у токена ограничено число
        # одновременных подключений, и вторая копия обрывает первую.
        from_app = bool(config.get("feed_from_app"))
        if from_app:
            self.log("Open Waters: поток ведёт приложение — бот не открывает "
                     "своих соединений, позиции приходят от него по HTTP.")
        elif config.get("use_openwaters", True) and not ow_token:
            self.log("Open Waters AIS: личный токен не задан — поток пропущен, "
                     "позиции берём из снимка Open Waters и AISStream.")
        elif config.get("use_openwaters", True):
            url = getattr(ais_feed, "OPENWATERS_URL", None)
            if url:
                try:
                    feed2 = ais_feed.AISStreamFeed(
                        ow_token, config.get("bounding_boxes"),
                        config.get("message_types"), self._receive, self.log, self.stop_event,
                        stream_url=url, name="ais-feed-ow")
                    feed2.start()
                    if not self.feed:
                        self.feed = feed2
                    self.feeds.append(feed2)
                except Exception as error:
                    self.log(f"Open Waters AIS: не удалось запустить ({net.brief_error(error)})")
        # Слежение по MMSI: наши суда в любой точке мира, где есть приём AIS.
        # AISStream такой фильтр не отдаёт (подписка принимается, кадров нет),
        # поэтому основной путь — Open Waters: один поток, до 50 судов, а при
        # списке MMSI площадь подписки не расходуется.
        if config.get("use_mmsi_watch", True) and ow_token and not from_app:
            try:
                mmsi_refresh = float(config.get("mmsi_refresh_minutes") or 10)
            except (TypeError, ValueError):
                mmsi_refresh = 10.0
            mmsi_refresh = min(60.0, max(1.0, mmsi_refresh))
            try:
                watch = ais_feed.MmsiWatchFeed(
                    ow_token, self.watch_mmsis(50, 0, 1),
                    config.get("message_types"),
                    self._receive, self.log, self.stop_event,
                    stream_url=ais_feed.OPENWATERS_URL,
                    name="ais-feed-ow-mmsi", world_box=True,
                    resubscribe_seconds=mmsi_refresh * 60.0)
                watch.start()
                if not self.feed:
                    self.feed = watch
                self.feeds.append(watch)
                self.log("Слежение по MMSI: Open Waters, один поток, до 50 судов "
                         "в любой точке мира — слоты AISStream и площадь подписки "
                         f"не тратятся; список пересобирается каждые {mmsi_refresh:g} мин.")
            except Exception as error:
                self.log("Слежение по MMSI (Open Waters): не удалось запустить "
                         f"({net.brief_error(error)}).")
        elif config.get("use_mmsi_watch", True) and api_key:
            try:
                wanted = int(config.get("mmsi_watch_connections") or 1)
            except (TypeError, ValueError):
                wanted = 1
            wanted = max(1, wanted)
            try:
                refresh_minutes = float(config.get("mmsi_refresh_minutes") or 10)
            except (TypeError, ValueError):
                refresh_minutes = 10.0
            refresh_minutes = min(60.0, max(1.0, refresh_minutes))
            count = max(0, min(wanted, slots_total - slots_used))
            started = 0
            if not count:
                self.log("Слежение по MMSI: свободных соединений AISStream нет "
                         f"(лимит {slots_total}) — все слоты заняты районным потоком.")
            for index in range(count):
                try:
                    watch = ais_feed.MmsiWatchFeed(
                        api_key,
                        (lambda slot=index, slots=count:
                         self.watch_mmsis(50, slot, slots)),
                        config.get("message_types"),
                        self._receive, self.log, self.stop_event,
                        stream_url=ais_feed.STREAM_URL,
                        name=f"ais-feed-mmsi-{index + 1}", part=index, parts=count,
                        resubscribe_seconds=refresh_minutes * 60.0)
                    watch.start()
                    self.feeds.append(watch)
                    started += 1
                    if not self.feed:
                        self.feed = watch
                except Exception as error:
                    self.log(f"Слежение по MMSI, соединение {index + 1}: "
                             f"не удалось запустить ({net.brief_error(error)})")
            if started:
                self.log(f"Слежение по MMSI: соединений {started}, по 50 MMSI — "
                         f"до {started * 50} судов (AISStream занято "
                         f"{slots_used + started} из {slots_total}); список "
                         f"пересобирается каждые {refresh_minutes:g} мин — идущие "
                         f"к нашим портам поднимаются выше стоящих.")
            if count < wanted:
                self.log("Для следующего MMSI-соединения нужен свободный слот: "
                         "отключите районный поток (use_area_feed: false) — тогда "
                         "слежение возьмёт все три и до 570 судов.")
        # Снимок района: последние известные позиции всех судов вокруг портов
        # плюс дальние районы (Средиземное море) — чтобы видеть суда, которые
        # идут к нам за сотни километров, а не только у самого порта
        if config.get("use_snapshot", True):
            boxes = ais_feed.tile_boxes(list(config.get("bounding_boxes") or [])
                                        + list(config.get("far_boxes") or []))
            if not boxes:
                port_box = ais_feed.ports_bbox(config.get("ports") or [])
                if port_box:
                    south, west, north, east = port_box
                    boxes = ais_feed.tile_boxes([[[south, west], [north, east]]])
            if boxes:
                try:
                    minutes = float(config.get("snapshot_minutes") or 1)
                    feed3 = ais_feed.SnapshotFeed(
                        boxes, self._receive, self.log, self.stop_event,
                        interval_minutes=minutes,
                        max_age_hours=config.get("snapshot_max_age_hours") or 6)
                    feed3.start()
                    self.feeds.append(feed3)
                    self.log(f"Снимок района: клеток {len(boxes)}, обновление "
                             f"каждые {minutes:g} мин.")
                except Exception as error:
                    self.log(f"Снимок района: не удалось запустить ({net.brief_error(error)})")
            else:
                self.log("Снимок района: не заданы порты наблюдения.")
        # История стоянок: визиты, которые программа сама не видела
        if config.get("use_history", True):
            threading.Thread(target=self._history_worker, daemon=True,
                             name="history-stays").start()
            threading.Thread(target=self._visits_worker, daemon=True,
                             name="visits-backfill").start()
        # устаревшие суда не выбрасываем сразу: сначала ищем их AIS заново
        threading.Thread(target=self._stale_worker, daemon=True,
                         name="stale-revival").start()
        # наши суда и закреплённые обновляются по прямому запросу, не дожидаясь
        # следующего сообщения в общем потоке AIS
        # обновление координат поднимается в _start_services (см. ниже)
        # суда без нашего порта в AIS, но идущие к нам по курсу
        threading.Thread(target=self._approach_worker, daemon=True,
                         name="approach-scan").start()
        self._start_services()
        if config.get("use_sfp", True):
            threading.Thread(target=self._live_web_worker, daemon=True,
                             name="live-web").start()
        if config.get("use_srd", True):
            # история заходов: второй ресурс для конечного назначения
            threading.Thread(target=self._portcalls_worker, daemon=True,
                             name="portcalls-history").start()
        # Резерв: если живой AIS замолчал, постоянную передачу данных
        # продолжают Open Waters, ShipFinder и карточки сайта
        threading.Thread(target=self._failover_worker, daemon=True,
                         name="source-failover").start()
        threading.Thread(target=self.reconcile_vessels, daemon=True,
                         name="reconcile-vessels").start()
        # Все каналы стартуют здесь же, каждый в своём потоке: ни один не ждёт
        # ответа другого, поэтому подключения работают одновременно.
        live = [feed for feed in self.feeds if not getattr(feed, "service", False)]
        self.log(f"Подключения запущены одновременно: живых потоков {len(live)}, "
                 f"сервисов {len(self.feeds) - len(live)} — каждый в своём потоке.")

    def _start_startup_refresh(self):
        """Обновление данных при открытии: ждёт первый ответ от всех источников.

        Все включённые источники опрашиваются одновременно (каждый в своём
        потоке), поэтому при открытии программы данные обновляются за один
        заход, а не по очереди. Когда все ответили — в журнал пишется итог,
        и окно перерисовывает таблицы и карту.
        """
        threading.Thread(target=self._startup_refresh_worker, daemon=True,
                         name="startup-refresh").start()

    def _startup_refresh_worker(self):
        feeds = [feed for feed in list(self.feeds)
                 if callable(getattr(getattr(feed, "first_done", None), "wait", None))]
        if not feeds:
            return
        started = time.time()
        answered = 0
        announced = False
        for feed in feeds:
            left = max(1.0, 90.0 - (time.time() - started))
            if feed.first_done.wait(left):
                answered += 1
                if not announced:
                    # не ждём самого медленного: на карте уже есть первые данные,
                    # остальные источники досылают свои параллельно
                    announced = True
                    title = getattr(feed, "title", None) or getattr(feed, "name", "источник")
                    self.log(f"Первые данные при открытии: {title} — карта "
                             f"заполняется по мере ответов остальных источников.")
                    callback = getattr(self, "on_refresh", None)
                    if callback:
                        try:
                            callback()
                        except Exception:
                            pass
        try:
            vessels = len(self.store.vessels(3000))
        except Exception:
            vessels = 0
        self.log(f"Данные при открытии обновлены за {time.time() - started:.0f} с: "
                 f"источников ответило {answered} из {len(feeds)}, "
                 f"судов в базе {vessels}.")
        callback = getattr(self, "on_refresh", None)
        if callback:
            try:
                callback()
            except Exception:
                pass

    def refresh_all_sources(self):
        """Внеочередной опрос всех включённых источников — одним заходом.

        Не ждёт расписания и не трогает уже запущенные потоки: просто просит
        каждый из них выполнить следующий цикл сейчас. Возвращает число
        источников, которым отправлен запрос.
        """
        # каждое нажатие «Обновить» будит все источники: без паузы частые
        # клики тратили бы лимиты платных API (VesselFinder, MyShipTracking)
        moment = time.time()
        if moment - getattr(self, "_last_source_poll", 0) < MIN_SOURCE_POLL_SECONDS:
            return 0
        asked = 0
        for feed in list(self.feeds):
            wake = getattr(feed, "wake", None)
            if not callable(wake):
                continue
            try:
                wake()
                asked += 1
            except Exception:
                continue
        if asked:
            self._last_source_poll = moment
            self.log(f"Внеочередное обновление: опрос отправлен источникам — {asked}.")
            self._start_startup_refresh()
        return asked

    def _start_services(self):
        """Поднимает опрос выбранных внешних сервисов (см. services_feed).

        Все включённые источники стартуют сразу, каждый в своём потоке:
        запросы уходят одновременно, а не по очереди.
        """
        config = self.config
        self.service_status = {}
        started = []
        for key in ("vf", "vfa", "mt", "mst", "dt", "aci", "gfw", "dat", "aishub",
                    "gor", "mlive", "srd", "mo", "sa", "mlink", "sn"):
            if not config.get(f"use_{key}"):
                continue
            title = services_feed.SERVICE_TITLES.get(key, key)
            api_key = (config.get(f"{key}_key") or "").strip()
            if key == "vfa" and not api_key:
                # ожидаемые прибытия — тот же ключ VesselFinder
                api_key = (config.get("vf_key") or "").strip()
            if services_feed.needs_key(key) and not api_key:
                self._set_service_status(key, "нужен ключ API")
                self.log(f"{title}: не задан ключ API — поток не запущен.")
                continue
            feed = services_feed.build(
                key, self._receive, self.log, self.stop_event,
                api_key=api_key,
                bboxes=config.get("bounding_boxes"),
                on_status=self._set_service_status,
                vessels=(self.enrich_candidates if key in ("srd", "mo", "sa", "mlink")
                         else self.profile_candidates if key == "gfw"
                         else self.tracked_mmsis),
                minutes=config.get(f"{key}_minutes"),
                daily_coins=(config.get("vfa_daily_coins") if key == "vfa"
                             else config.get("mst_daily_coins")),
                max_vessels=config.get(f"{key}_max_vessels"),
                state_path=DATA_DIR / "credits.json",
                ports=config.get("ports"),
                lookahead_minutes=config.get("vfa_lookahead_minutes"),
                max_records=config.get("vfa_max_records"),
                cache_path=(DATA_DIR / "expected.json" if key == "aci"
                            else DATA_DIR / "gfw.json" if key == "gfw" else None),
                days=config.get("gfw_days"))
            if feed is None:
                self._set_service_status(key, "нет доступного API")
                continue
            self._set_service_status(key, "запуск…")
            feed.start()
            self.feeds.append(feed)
            started.append(title)
        if started:
            self.log(f"Источники запущены одновременно ({len(started)}): "
                     + ", ".join(started) + ".")
        # Постоянное обновление координат: поднимаем здесь, потому что этот
        # метод вызывают все режимы запуска (окно, бот, второй процесс без
        # своего потока AIS) — иначе в части из них обновление не стартовало.
        if not getattr(self, "_refresh_threads_started", False):
            self._refresh_threads_started = True
            threading.Thread(target=self._focus_refresh_worker, daemon=True,
                             name="focus-refresh").start()
            threading.Thread(target=self._bulk_refresh_worker, daemon=True,
                             name="bulk-refresh").start()

    def tracked_mmsis(self):
        """MMSI всех судов в базе — для обогащения внешними API."""
        try:
            rows = self.store.vessels(2000)
        except Exception:
            return []
        return [str(row.get("mmsi") or "") for row in rows if row.get("mmsi")]

    def watch_mmsis(self, limit=190, part=0, parts=1):
        """Суда для глобального слежения по MMSI — одна доля списка.

        AISStream принимает 50 MMSI в одной подписке (`FiltersShipMMSI`),
        поэтому список делится на несколько соединений: каждое берёт свою
        долю `part` из `parts` (без пересечений), и три подписки по 50
        покрывают до 150 судов. В список входят и суда, связанные с нашими
        портами (они остаются на связи за пределами прямоугольников), и весь
        трафик района — чтобы в слежении был не только узкий круг.
        """
        try:
            rows = self.store.vessels(2000)
        except Exception:
            return []
        tokens = set()
        for name in self.config.get("filter_destinations") or []:
            if name:
                tokens.add(str(name).strip().upper())
        for port in self.config.get("ports") or []:
            for field in ("name", "locode"):
                value = str(port.get(field) or "").strip().upper()
                if value:
                    tokens.add(value)

        def ours(row):
            destination = str(row.get("destination") or "").upper()
            return any(token in destination for token in tokens if token)

        # Судно у наших портов должно попадать в подписку даже без Destination:
        # подписка AISStream не имеет географии, поэтому такие суда мы находим
        # по MMSI в любой точке мира, где их слышит хоть один приёмник.
        watch_km = berth_watch_km(self.config)
        ports = self.config.get("ports") or []

        def near_port(row, km=None):
            limit = km or watch_km
            try:
                lat, lon = float(row.get("lat")), float(row.get("lon"))
            except (TypeError, ValueError):
                return False
            for port in ports:
                try:
                    if geo.haversine_km(lat, lon, float(port["lat"]),
                                        float(port["lon"])) <= limit:
                        return True
                except (KeyError, TypeError, ValueError):
                    continue
            return False

        ordered = sorted(rows, key=lambda row: str(row.get("updated_at") or ""),
                         reverse=True)

        boxes = self.config.get("bounding_boxes") or []

        def in_area(row):
            try:
                return geo.in_bbox(float(row.get("lat")), float(row.get("lon")), boxes)
            except (TypeError, ValueError):
                return False

        def underway(row):
            """Есть ли подтверждённый ход: стоящее судно следить не срочно."""
            try:
                return float(row.get("sog")) >= 0.5
            except (TypeError, ValueError):
                return False

        # закреплённые и суда под сторожем следим в любой точке мира: без
        # отдельной подписки по MMSI их сообщения за пределами района пропадают
        pinned = set(str(item) for item in (getattr(self, "pinned_mmsis", ()) or ()))
        pinned.update(self.watched_mmsis())

        def rank(row):
            # Закреплённое судно следим всегда: оно может уйти за пределы
            # района (STAR стоит у Сулины), и без отдельной подписки по MMSI
            # его сообщения AIS пропадают.
            if str(row.get("mmsi") or "") in pinned:
                return -1
            # Самое ценное — судно, которое прямо сейчас идёт к нашему порту:
            # его позиция нужна каждую минуту. Стоящие в порту и так видны
            # районным потоком, поэтому они ниже.
            if ours(row) and underway(row):
                return 0                      # идёт к нам на ходу
            if near_port(row):
                return 1                      # у причала или в акватории
            if near_port(row, 50.0):
                return 2                      # портовый район (рейд, подход)
            if ours(row):
                return 3                      # числится к нам, но без хода
            if in_area(row) and underway(row):
                return 4                      # живой трафик района
            return 5 if in_area(row) else 6   # стоящие в районе и всё остальное

        ordered.sort(key=rank)
        # Общий объём на все соединения: 50 на каждое (лимит сервера),
        # дальше делим по кругу —
        # так при потере одного соединения пропадает только его доля.
        capacity = max(1, limit) * max(1, parts)
        result = []
        seen = set()
        for row in ordered:
            if len(result) >= capacity:
                break
            mmsi = str(row.get("mmsi") or "")
            if mmsi and mmsi not in seen:
                seen.add(mmsi)
                result.append(mmsi)
        if parts > 1:
            return result[part::parts]
        return result

    def request_enrich(self, mmsi, name=""):
        """Разово дочитать паспорт судна из внешних сервисов.

        Работает и когда источник отключён галочкой: это один запрос по
        конкретному судну, а не постоянный опрос. Результат идёт обычным
        событием `static` и ложится в базу, поэтому имя и тип сразу видны
        в таблицах и карточке. Повторно по тому же судну — не чаще раза в 12 ч.
        """
        mmsi = str(mmsi or "").strip()
        if not mmsi:
            return False
        now = time.monotonic()
        asked = getattr(self, "_enrich_asked", None)
        if asked is None:
            asked = self._enrich_asked = {}
        if now - asked.get(mmsi, -1e9) < 12 * 3600:
            return False
        asked[mmsi] = now

        def worker():
            try:
                feed = services_feed.build(
                    "srd", self._receive, self.log, self.stop_event,
                    vessels=lambda: [{"mmsi": mmsi, "name": name}])
                if feed is None:
                    return
                # Карточка читается, только если известно имя: без него адрес
                # на сайте не собрать. Имя уже есть — просим тип, размеры, осадку.
                if not str(name or "").strip():
                    return
                feed.poll_once()
                self.log(f"Паспорт {mmsi}: запрос в Ship Radar 24 отправлен.")
            except Exception as error:
                self.log(f"Паспорт {mmsi}: {net.brief_error(error)}")

        threading.Thread(target=worker, daemon=True, name=f"enrich-{mmsi}").start()
        return True

    def _history_worker(self):
        """Подтягивает стоянки из трека Open Waters после старта потока."""
        if self.stop_event.wait(20):
            return
        while not self.stop_event.is_set():
            try:
                result = self.import_history_stays(limit=60, pause=0.5)
            except Exception as error:
                self.log(f"История стоянок: {net.brief_error(error)}")
                break
            if result.get("imported"):
                self.log(f"История стоянок: добавлено визитов {result['imported']} "
                         f"(проверено судов {result['checked']}).")
            # повторяем регулярно: судно могло зайти в порт уже после запуска
            if self.stop_event.wait(20 * 60):
                break

    def _visits_worker(self):
        """Собирает стоянки по своим позициям: все суда у портов за 4 дня."""
        if self.stop_event.wait(15):
            return
        while not self.stop_event.is_set():
            try:
                result = self.backfill_visits()
            except Exception as error:
                self.log(f"История стоянок: {net.brief_error(error)}")
                break
            if result.get("imported") or result.get("closed"):
                self.log(f"История стоянок: за {result['days']:g} дн. добавлено "
                         f"визитов {result['imported']}"
                         + (f", закрыто ушедших {result['closed']}" if result.get("closed") else "")
                         + f" (судов {result['vessels']}, точек трека {result['points']}).")
            # повторяем регулярно: суда заходят в порты постоянно
            if self.stop_event.wait(3 * 3600):
                break

    def _stale_worker(self):
        """Каждые три минуты ищет заново AIS у судов с устаревшей позицией.

        Судно не пропадает со вкладок сразу: сначала его пробуют найти по MMSI
        в Open Waters и VesselAPI. Не нашлось — остаётся скрытым, пока не
        уйдёт из базы по сроку давности.
        """
        if self.stop_event.wait(90):
            return
        while not self.stop_event.is_set():
            try:
                limit = int(self.config.get("stale_lookup_limit") or 6)
            except (TypeError, ValueError):
                limit = 6
            try:
                self.revive_stale(limit=max(1, min(20, limit)))
            except Exception as error:
                self.log(f"AIS-поиск устаревших: {net.brief_error(error)}")
            if self.stop_event.wait(180):
                break

    def _start_consumer(self):
        self.consumer = threading.Thread(target=self._consume, args=(self.stop_event,),
                                        name="ais-consumer", daemon=True)
        self.consumer.start()

    def _start_alert_worker(self):
        self.alert_worker = threading.Thread(target=self._alert_worker, daemon=True,
                                            name="alerts-send")
        self.alert_worker.start()

    def _start_watch_worker(self):
        """Поднимает проверку правил сторожа по таймеру."""
        thread = getattr(self, "_watch_thread", None)
        if thread is not None and thread.is_alive():
            return
        self._watch_thread = threading.Thread(target=self._watch_worker, daemon=True,
                                              name="watch-rules")
        self._watch_thread.start()

    def _watch_worker(self):
        """Сторож по таймеру: у молчащего судна событий AIS больше нет.

        «Вход в радиус» и «смена Destination» проверяются на каждом
        сообщении (см. `_watch_vessel`), а потерю связи по сообщению не
        узнать — поэтому раз в пять минут обходим правила с `silent_hours`.
        """
        if self.stop_event.wait(120):
            return
        while not self.stop_event.is_set():
            try:
                self._check_watch_silence()
            except Exception as error:
                self.log(f"Сторож: проверка связи не удалась ({net.brief_error(error)})")
            if self.stop_event.wait(300):
                break

    def _alert_worker(self):
        """Шлёт алерты в Telegram в своём потоке, чтобы не задерживать AIS."""
        while not self.stop_event.is_set() or not self._alert_queue.empty():
            try:
                target, text = self._alert_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._send_alert(target, text)
            except Exception as error:
                self.log(f"Алерт по {target.get('name')}: сбой отправки ({net.brief_error(error)})")

    def stop(self, wait=3):
        self.stop_event.set()
        publish_stop = getattr(self, "_publish_stop", None)
        if publish_stop is not None:
            publish_stop.set()
        for thread in list(getattr(self, "feeds", [])) + [self.feed, self.consumer,
                                                          getattr(self, "alert_worker", None)]:
            if thread and thread.is_alive():
                thread.join(timeout=wait)
        self.feed = None
        self.feeds = []
        self.consumer = None
        lock = getattr(self, "_feed_lock", None)
        if lock is not None:
            try:
                lock.close()
            except OSError:
                pass
            self._feed_lock = None

    def ais_feeds(self) -> list:
        """Только AIS-потоки: внешние API по ключу сюда не входят."""
        return [feed for feed in getattr(self, "feeds", [])
                if feed and not getattr(feed, "service", False)]

    def running(self) -> bool:
        if self.feed and self.feed.is_alive():
            return True
        return any(feed.is_alive() for feed in self.ais_feeds())

    def feed_silence_minutes(self) -> float:
        """Сколько минут в общей базе нет новых позиций.

        Показываем 0.0, если позиций нет вовсе или время не разобрать: тогда
        решать, встал ли чужой поток, нельзя.
        """
        try:
            last = self.store.conn.execute(
                "SELECT MAX(position_at) FROM vessels").fetchone()[0]
        except Exception:
            return 0.0
        if not last:
            return 0.0
        try:
            moment = datetime.fromisoformat(str(last)[:19])
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, (datetime.now() - moment).total_seconds() / 60.0)

    def takeover_feed(self, silence_minutes=2.0) -> bool:
        """Забирает AIS себе, если чужой процесс его больше не принимает.

        Второе окно (или бот) AIS не принимает — данные берёт из общей базы.
        Но если тот процесс завис или был убит, база перестаёт пополняться,
        а окно навсегда показывает старые данные: в шапке «принимает другой
        процесс», в базе тишина. Здесь мы это замечаем и поднимаем поток сами.
        """
        if not self.feed_elsewhere:
            return False
        if self.feed_silence_minutes() < silence_minutes:
            return False
        lock = claim_feed_lock(self.store)
        if lock is None:
            # чужой процесс жив и держит блокировку: ждём дальше
            return False
        self._feed_lock = lock
        self.feed_elsewhere = False
        old_event = getattr(self, "stop_event", None)
        if old_event is not None:
            # старый потребитель событий должен выйти: он смотрит в прежнюю очередь
            old_event.set()
        self.stop_event = threading.Event()
        self.events = queue.Queue(maxsize=20000)
        self.stats["started_at"] = datetime.now()
        if not (self.alert_worker and self.alert_worker.is_alive()):
            self._start_alert_worker()
        self._start_consumer()
        self._start_feed()
        self.log("Поток AIS прежнего процесса замолчал — принимаю данные сам.")
        return True

    def feed_state(self) -> dict:
        """Сводное состояние AIS: на связи, если отвечает хотя бы один канал."""
        feeds = self.ais_feeds()
        connected = [feed for feed in feeds if getattr(feed, "connected", False)]
        error = next((getattr(feed, "last_error", "") for feed in feeds
                      if getattr(feed, "last_error", "")), "")
        since = next((feed.connected_since for feed in connected
                      if getattr(feed, "connected_since", None)), None)
        return {
            "running": self.running(),
            "connected": bool(connected),
            "error": error,
            "connected_since": since,
        }

    def feeds_state(self) -> list:
        """Состояние каждого канала отдельно — для вкладки «Подключение»."""
        rows = []
        for feed in getattr(self, "feeds", []):
            if not feed:
                continue
            rows.append({
                "name": getattr(feed, "feed_title", None) or feed.name,
                "connected": bool(getattr(feed, "connected", False)),
                "events": int(getattr(feed, "events", 0)),
                "error": getattr(feed, "last_error", "") or "",
                "since": getattr(feed, "connected_since", None),
            })
        return rows

    # ------------------------------------------------ только «наши» суда
    @staticmethod
    def _load_pinned(config) -> set:
        """MMSI из `pinned_mmsis`: суда, которые показываются всегда."""
        raw = (config or {}).get("pinned_mmsis") or []
        if isinstance(raw, str):
            raw = raw.replace(";", ",").split(",")
        return {str(item).strip() for item in raw if str(item).strip()}

    def watched_mmsis(self) -> set:
        """MMSI судов, за которыми следят правила сторожа."""
        return watch.rules_mmsis(getattr(self, "watch_rules", ()))

    def set_watch_rules(self, rules):
        """Заменяет правила сторожа из окна — без перезапуска сбора.

        Конфиг обновляет само окно (оно же его и сохраняет), а здесь
        обновляются правила в памяти и состояние: новое судно сразу
        считается «своим», а не только после перезапуска.
        """
        self.config["watch_rules"] = list(rules or [])
        self.watch_rules = watch.load_rules(self.config)
        self.watch_state = watch.load_state()
        return self.watch_rules

    def _vessel_related(self, mmsi, lat=None, lon=None, vessel=None, destination=None,
                        area=False) -> bool:
        """Относится ли судно к нашим портам: стоит/проходит рядом, был в порту
        или следует в него/из него по данным AIS.

        area=True добавляет проверку по широкому району (`area_radius_km`):
        так судно, идущее через Чёрное море в сотнях километров от порта,
        тоже записывается в базу и попадает во вкладку «Все суда».
        """
        mmsi = str(mmsi)
        # список «видеть всегда» и сторож перебивают любые правила отбора:
        # судно, за которым следят, не должно пропадать из базы
        if mmsi and mmsi in getattr(self, "pinned_mmsis", ()):
            return True
        if mmsi and mmsi in self.watched_mmsis():
            return True
        ports = self.config.get("ports") or []
        if ports and lat is not None and lon is not None:
            if geo.port_at(lat, lon, ports):
                return True
        if self._history_related(mmsi):
            return True
        names = self._destination_names(ports)
        text = destination if destination is not None else (vessel or {}).get("destination")
        if text and matched_port(text, names):
            return True
        if ports and lat is not None and lon is not None:
            watch = float(self.config.get("port_watch_km") or 0)
            if area:
                watch = max(watch, self.area_radius_km())
            if watch > 0:
                for port in ports:
                    try:
                        distance = geo.haversine_km(lat, lon, float(port["lat"]), float(port["lon"]))
                    except (KeyError, TypeError, ValueError):
                        continue
                    if distance <= watch:
                        return True
        return False

    def _within_area(self, lat, lon) -> bool:
        """Судно в пределах района наблюдения (`area_radius_km`) от любого порта."""
        ports = self.config.get("ports") or []
        if lat is None or lon is None or not ports:
            return False
        radius = self.area_radius_km()
        if radius <= 0:
            return False
        for port in ports:
            try:
                km = geo.haversine_km(lat, lon, float(port["lat"]), float(port["lon"]))
            except (KeyError, TypeError, ValueError):
                continue
            if km <= radius:
                return True
        return False

    def area_radius_km(self) -> float:
        """Радиус района вокруг портов, по которому суда считаются своими."""
        try:
            value = float(self.config.get("area_radius_km") or 0)
        except (TypeError, ValueError):
            value = 900.0
        return max(0.0, min(1500.0, value))

    def port_names(self) -> list:
        """Все написания наших портов, как они бывают в поле Destination."""
        variants = geo.port_aliases(self.config.get("ports") or [])
        return [variant for group in variants.values() for variant in group]

    def destination_is_ours(self, text) -> bool:
        """Стоит ли в Destination нашего судна один из наших портов."""
        return bool(text) and bool(matched_port(text, self.port_names()))

    def vessel_links(self, vessel, visit_ports=None) -> dict:
        """С какими нашими портами связано судно: {порт: {"kind": «идёт»|«был»|«рядом»}}.

        «Идёт» — порт в поле Destination; «был» — программа видела визит
        (стоял или выходил); «рядом» — судно в пределах `port_watch_km` от порта.
        Такой же набор портов, по которому вкладка «В море» считает судно своим.
        """
        links = {}
        if not vessel:
            return links
        ports = self.config.get("ports") or []
        destination = str(vessel.get("destination") or "")
        if destination:
            for name, variants in geo.port_aliases(ports).items():
                if matched_port(destination, list(variants)):
                    links[name] = {"kind": "идёт"}
        mmsi = str(vessel.get("mmsi") or "")
        if mmsi:
            # visit_ports — один запрос на весь список: иначе вкладка «В море»
            # делала бы по запросу в базу на каждую строку
            if isinstance(visit_ports, dict):
                for name in visit_ports.get(mmsi, ()):
                    links.setdefault(name, {"kind": "был"})
            else:
                try:
                    for visit in self.store.visits(20, mmsi=mmsi):
                        name = str(visit.get("port") or "").strip().upper()
                        if name and name not in links:
                            links[name] = {"kind": "был"}
                except Exception:
                    pass
        lat, lon = vessel.get("lat"), vessel.get("lon")
        try:
            watch = float(self.config.get("port_watch_km") or 0)
        except (TypeError, ValueError):
            watch = 0.0
        if lat is not None and lon is not None and watch > 0:
            # «рядом» — только ближайший порт: иначе гирло Дуная давало бы
            # у судна сразу три-четыре порта и кнопки портов совпадали
            nearest, nearest_km = None, None
            for port in ports:
                name = str(port.get("name") or "").strip().upper()
                if not name:
                    continue
                try:
                    km = geo.haversine_km(lat, lon, float(port["lat"]), float(port["lon"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if nearest_km is None or km < nearest_km:
                    nearest, nearest_km = name, km
            if nearest and nearest_km is not None and nearest_km <= watch:
                links.setdefault(nearest, {"kind": "рядом", "km": nearest_km})
        return links

    def was_in_our_port(self, mmsi) -> bool:
        """Было ли судно в нашем порту или вышло оттуда за последние дни."""
        return self._history_related(mmsi)

    def _destination_names(self, ports) -> list:
        """Все варианты наших портов для поля Destination — с кэшем.

        Список строится один раз на настройки, а не для каждого судна:
        он одинаков для всей выборки и меняется только в настройках портов.
        """
        key = tuple(norm(port.get("name")) for port in ports or [])
        cached = getattr(self, "_names_cache", None)
        if cached and cached[0] == key:
            return cached[1]
        variants = geo.port_aliases(ports)
        names = [variant for group in variants.values() for variant in group]
        self._names_cache = (key, names)
        return names

    def _history_related(self, mmsi) -> bool:
        """Был ли визит в наш порт / выход из него. Ответ кэшируется на минуту:
        иначе на каждое сообщение AIS шло бы по два запроса в базу."""
        cache = getattr(self, "_related_cache", None)
        if cache is None:
            cache = self._related_cache = {}
        now = time.monotonic()
        hit = cache.get(mmsi)
        if hit and now - hit[1] < 60:
            return hit[0]
        value = bool(self.store.has_visits(mmsi) or
                     self.store.last_departure(mmsi, self.config.get("trip_window_hours") or 96))
        if len(cache) > 5000:
            cache.clear()
        cache[mmsi] = (value, now)
        return value

    def _cached_selection(self, key, builder, seconds=2.0) -> list:
        """Отбор судов с коротким кэшем: карта перерисовывается чаще, чем
        меняются данные, и пересчитывать сотни судов на каждый кадр незачем."""
        now = time.monotonic()
        cached = getattr(self, "_selection_cache", None)
        if cached is None:
            cached = self._selection_cache = {}
        hit = cached.get(key)
        if hit and now - hit[0] < seconds:
            return hit[1]
        value = builder()
        cached[key] = (now, value)
        return value

    def visible(self, rows) -> list:
        """Убирает суда, которые молчат дольше `hide_after_hours`."""
        return [row for row in rows if not self.is_abandoned(row)]

    def related_vessels(self, limit=1000, include_old=False) -> list:
        """Только суда, связанные с нашими портами — для карты и списков.

        База чистится реже, чем приходят сообщения, поэтому судно, которое
        прошло рядом и ушло в море, может ещё полежать в базе. На экран оно
        уже не попадает: фильтр проверяется при каждой отрисовке.
        """
        def select():
            rows = [vessel for vessel in self.store.vessels(limit)
                    if self._vessel_related(vessel.get("mmsi"), vessel.get("lat"),
                                            vessel.get("lon"), vessel)]
            return rows if include_old else self.visible(rows)

        return self._cached_selection(("related", limit, include_old), select)

    def sea_vessels(self, limit=1000) -> list:
        """Суда, которые прямо сейчас находятся в море.

        Берём только связанные с нашими портами суда, у которых есть позиция
        вне портовых геозон. «В море» — это и идущие под ходом, и те, кто
        стоит на рейде или на якоре перед входом: любой, кто не в порту.

        Судно с нашим портом в Destination показывается на любом расстоянии:
        идущее из Средиземного моря за 1000 км — тоже наше судно, а срок
        давности позиции у него больше (дальние районы опрашиваются реже),
        поэтому для таких судов фильтр `sea_fresh_hours` не применяется.
        Порядок: сначала под ходом (быстрее — выше), потом остальные.
        """
        try:
            fresh_hours = float(self.config.get("sea_fresh_hours") or 12)
        except (TypeError, ValueError):
            fresh_hours = 12.0
        ports = self.config.get("ports") or []
        now = datetime.now()
        rows = []
        # после подключения дальних районов в базе тысячи судов, и «свежие
        # 500» могут оказаться чужими: связанные с портами вытеснялись
        for vessel in self.related_vessels(max(limit, 3000)):
            lat, lon = vessel.get("lat"), vessel.get("lon")
            if lat is None or lon is None:
                continue
            if ports and geo.port_at(lat, lon, ports):
                continue
            # возраст — по времени позиции: обогащение паспорта его не двигает
            age = position_age_hours(vessel, now)
            ours = self.destination_is_ours(vessel.get("destination"))
            if age is not None and age > fresh_hours and not ours:
                continue
            row = dict(vessel)
            row["age_hours"] = age
            row["dest_ours"] = ours
            row["underway"] = (vessel.get("sog") or 0) > 0.5
            rows.append(row)
        rows.sort(key=lambda item: (0 if item["underway"] else 1,
                                    -(item.get("sog") or 0),
                                    str(item.get("name") or "")))
        return rows

    def sea_without_position(self, limit=1000) -> list:
        """Связанные суда без позиции: сигнала AIS нет, но они в списке."""
        return [vessel for vessel in self.related_vessels(max(limit, 3000))
                if vessel.get("lat") is None or vessel.get("lon") is None]

    def profile_candidates(self, limit=200) -> list:
        """Суда без паспорта — для обогащения из реестра GFW.

        Отдаёт те записи, у которых нет IMO, типа или длины: именно они в
        карточках выглядят как прочерки. Сначала идут свежие суда.
        """
        try:
            rows = self.store.vessels(2000)
        except Exception:
            return []
        result = []
        for row in rows:
            if self.is_station_mmsi(row.get("mmsi")):
                continue
            if not (row.get("name") or row.get("lat") is not None):
                continue
            if row.get("imo") and row.get("type_code") is not None and row.get("length_m"):
                continue
            result.append(str(row.get("mmsi")))
            if len(result) >= limit:
                break
        return result

    def enrich_candidates(self, limit=400) -> list:
        """Суда, у которых не хватает паспортных данных для нашего стандарта.

        Отдаёт записи из базы, у которых нет имени, типа, осадки или размеров —
        их карточки дочитывает поток Ship Radar 24. Сначала идут суда со
        свежей позицией: неопознанное судно в районе важнее старой записи
        где-то в Средиземном море.
        """
        try:
            rows = self.store.vessels(2000)
        except Exception:
            return []
        rows.sort(key=lambda row: str(row.get("position_at") or row.get("updated_at") or ""),
                  reverse=True)
        try:
            stale_hours = float(self.config.get("srd_stale_hours") or 2.0)
        except (TypeError, ValueError):
            stale_hours = 2.0
        stale_limit = timedelta(hours=max(0.5, stale_hours))
        result = []
        stale_rows = []
        for row in rows:
            if self.is_station_mmsi(row.get("mmsi")):
                continue
            if row.get("lat") is None and not row.get("destination"):
                continue
            # Без имени карточку на сайте не открыть, поэтому такие суда в
            # список не идут — их паспорт ждёт имени из AIS.
            missing = (row.get("type_code") is None or row.get("draft") is None
                       or row.get("length_m") is None or row.get("beam_m") is None
                       or not row.get("imo"))
            if not str(row.get("name") or "").strip():
                continue
            # Молчащее отслеживаемое судно тоже идёт в список: в карточке
            # Ship Radar 24 есть его позиция, и это единственный источник для
            # судов, которых нет в Open Waters (например STAR 666089403).
            moment = row.get("position_at") or row.get("updated_at")
            fresh = True
            stamp = None
            try:
                stamp = parse_iso(moment)
                fresh = stamp is not None and (datetime.now() - stamp) < stale_limit
            except (TypeError, ValueError):
                fresh = True
            # Скрытые (молчат дольше hide_after_hours) сюда не идут: их всё
            # равно не видно на карте, и они не должны вытеснять те суда,
            # что сейчас в окне наблюдения.
            hidden_limit = datetime.now() - timedelta(hours=self.hide_after_hours())
            stale = (row.get("tracked") == 1 and not fresh
                     and stamp is not None and stamp >= hidden_limit)
            if not missing and not stale:
                continue
            entry = dict(row)
            entry["stale"] = stale
            if stale:
                # молчащие суда идут первыми: их карточка — единственный
                # источник свежей позиции, и она не должна теряться в конце
                # списка из-за того, что позиция старая
                mmsi = str(row.get("mmsi") or "")
                ours = self.destination_is_ours(row.get("destination"))
                entry["_urgent"] = 0 if mmsi in getattr(self, "pinned_mmsis", ())                     else (1 if ours else 2)
                entry["_age"] = (datetime.now() - stamp).total_seconds() if stamp else 0.0
                stale_rows.append(entry)
            else:
                result.append(entry)
            # Просматриваем весь список: самые «молчащие» могут оказаться
            # в самом его конце, и обрывать перебор нельзя.
            if len(result) >= limit * 2 and len(stale_rows) >= limit * 2:
                break
        # Кого давно не слышно — того и читаем первым: у самых старых позиций
        # шансов «оживеть» больше всего.
        # Сначала закреплённые и идущие в наши порты, потом остальные —
        # от самых давно молчащих к свежим.
        stale_rows.sort(key=lambda row: (row.get("_urgent", 2), -row.get("_age", 0.0)))
        # половина списка — молчащим судам, половина — паспортам: иначе
        # позиции вытесняли бы дочитывание типа, осадки и размеров
        stale_quota = max(1, limit // 2)
        return (stale_rows[:stale_quota] + result)[:limit]

    def stale_hours(self, vessel=None) -> float:
        """Порог устаревания в часах: общий или для конкретного судна."""
        if vessel is None:
            try:
                return max(0.05, float(self.config.get("stale_minutes") or 15) / 60.0)
            except (TypeError, ValueError):
                return 0.25
        return stale_hours(vessel, self.config)

    def hide_after_hours(self) -> float:
        return hide_after_hours(self.config)

    def is_abandoned(self, vessel) -> bool:
        """Скрывать ли судно полностью: молчит дольше `hide_after_hours`."""
        mmsi = str((vessel or {}).get("mmsi") or "")
        if mmsi and mmsi in getattr(self, "pinned_mmsis", ()):
            return False
        return is_abandoned(vessel, self.config)

    def is_stale(self, vessel) -> bool:
        """Пора ли прятать судно из вкладок: позиции нет или она старая."""
        return is_stale(vessel, self.config)

    def port_place(self, vessel) -> dict | None:
        """Где судно относительно портов: у причала, на рейде или нигде."""
        return port_place(vessel, self.config.get("ports") or [],
                          berth_watch_km(self.config))

    def port_focus(self, vessel) -> str | None:
        """Почему судно попадает на радар наших портов — или None.

        На радаре только своя обстановка: судно идёт в наш порт, стоит в нём,
        стоит на рейде (ждёт лоцмана или перевалки) или маневрирует на подходе.
        Всё остальное — чужой трафик района, рыбаки у своих берегов, суда,
        просто проходящие мимо — на радар не попадает вовсе.
        """
        if not vessel:
            return None
        if str(vessel.get("mmsi") or "") in getattr(self, "pinned_mmsis", ()):
            # судно из списка «видеть всегда»: показываем, даже если оно
            # сейчас идёт не к нам (например, ждёт у Босфора)
            return "в списке наблюдения"
        lat, lon = vessel.get("lat"), vessel.get("lon")
        if lat is not None and lon is not None:
            place = self.port_place(vessel)
            if place:
                return place.get("place") or "у порта"
            # судно в геозоне отмечено самим приёмом AIS (поле port)
            if port_matches(vessel.get("port"), [name for name in self.port_names()]):
                return "в порту"
        if self.destination_is_ours(vessel.get("destination")):
            return "идёт в наш порт"
        # порта нет в AIS, но по ходу судно идёт к нам — с осторожным допуском
        approach = self.approach_confirmed(vessel.get("mmsi"))
        if approach:
            return f"идёт к нам по курсу: {approach.get('port_name')}"
        return None

    def port_focus_vessels(self, limit=3000, include_old=False) -> list:
        """Суда нашей обстановки — то, что рисуется на радаре.

        Молчащие дольше `hide_after_hours` сюда не попадают: на радаре и во
        вкладках остаётся только то, что реально на связи. `include_old` нужен
        поиску устаревших судов — ему как раз нужны те, кого мы спрятали.
        """
        def select():
            try:
                rows = self.store.vessels(limit)
            except Exception:
                return []
            rows = [row for row in rows if self.port_focus(row)]
            return rows if include_old else self.visible(rows)

        return self._cached_selection(("focus", limit, include_old), select, seconds=3.0)

    # ------------------------- суда без нашего порта в AIS, но идущие к нам
    def _setting_float(self, name, default: float) -> float:
        """Число из настроек: пустое или битое значение — берём умолчание."""
        try:
            value = float(self.config.get(name))
        except (TypeError, ValueError):
            return float(default)
        return value if value > 0 else float(default)

    def approach_radius_km(self) -> float:
        return self._setting_float("approach_radius_km", 300.0)

    def approach_angle_deg(self) -> float:
        return min(60.0, self._setting_float("approach_angle_deg", 25.0))

    def approach_min_sog(self) -> float:
        return self._setting_float("approach_min_sog", 1.5)

    def approach_min_closing_km(self) -> float:
        return self._setting_float("approach_min_closing_km", 2.0)

    def approach_min_track_minutes(self) -> float:
        return self._setting_float("approach_min_track_minutes", 15.0)

    def approach_confirm_hits(self) -> int:
        return max(2, int(self._setting_float("approach_confirm_hits", 2)))

    def approach_confirm_minutes(self) -> float:
        return self._setting_float("approach_confirm_minutes", 10.0)

    def _bearing_deg(self, lat1, lon1, lat2, lon2) -> float:
        """Начальный пеленг с первой точки на вторую, в градусах."""
        phi1, phi2 = math.radians(float(lat1)), math.radians(float(lat2))
        dlon = math.radians(float(lon2) - float(lon1))
        x = math.sin(dlon) * math.cos(phi2)
        y = (math.cos(phi1) * math.sin(phi2)
             - math.sin(phi1) * math.cos(phi2) * math.cos(dlon))
        return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0

    def _angle_gap(self, first, second) -> float:
        """Разница между двумя направлениями по модулю, 0–180°."""
        return abs(((float(first) - float(second) + 180.0) % 360.0) - 180.0)

    def approach_port(self, vessel) -> dict | None:
        """Идёт ли судно к нашему порту по своему ходу, без порта в AIS.

        Проверяется только геометрия, без догадок по названию или типу:
        судно под ходом, ближайший наш порт в пределах `approach_radius_km`,
        курс совпадает с направлением на порт (не больше
        `approach_angle_deg`), а по точкам трека расстояние до порта убывает.
        Возвращает {port_name, km, angle, closing_km, span_min} или None.
        """
        if not vessel:
            return None
        try:
            lat, lon = float(vessel.get("lat")), float(vessel.get("lon"))
            sog = float(vessel.get("sog") or 0)
        except (TypeError, ValueError):
            return None
        if sog < self.approach_min_sog():
            return None
        destination = str(vessel.get("destination") or "").strip().upper()
        if any(name in destination for name in FOREIGN_PORTS):
            # судно явно идёт в порт соседей: даже похожий курс — не повод
            return None
        ports = self.config.get("ports") or []
        best = None
        for port in ports:
            try:
                km = geo.haversine_km(lat, lon, float(port["lat"]), float(port["lon"]))
            except (KeyError, TypeError, ValueError):
                continue
            if best is None or km < best[0]:
                best = (km, port)
        if not best or best[0] > self.approach_radius_km():
            return None
        km, port = best
        course = vessel.get("cog")
        if course is None:
            course = vessel.get("heading")
        points = self._recent_track(vessel.get("mmsi"))
        span_min = 0.0
        if len(points) >= 2:
            try:
                first_at = parse_iso(points[0]["ts"])
                last_at = parse_iso(points[-1]["ts"])
                span_min = (last_at - first_at).total_seconds() / 60.0
            except (TypeError, ValueError):
                span_min = 0.0
            if course is None and span_min > 0:
                course = self._bearing_deg(points[0]["lat"], points[0]["lon"],
                                           points[-1]["lat"], points[-1]["lon"])
        try:
            course = float(course)
        except (TypeError, ValueError):
            return None
        bearing = self._bearing_deg(lat, lon, port["lat"], port["lon"])
        angle = self._angle_gap(course, bearing)
        if angle > self.approach_angle_deg():
            return None
        closing = None
        if len(points) >= 2:
            try:
                first_km = geo.haversine_km(float(points[0]["lat"]), float(points[0]["lon"]),
                                            float(port["lat"]), float(port["lon"]))
                closing = first_km - km
            except (KeyError, TypeError, ValueError):
                closing = None
        return {"port_name": port.get("name"), "km": km, "angle": angle,
                "closing_km": closing, "span_min": span_min}

    def _recent_track(self, mmsi, hours=3.0) -> list:
        """Последние точки трека судна — для проверки, куда оно реально идёт."""
        mmsi = str(mmsi or "")
        if not mmsi:
            return []
        try:
            return self.store.track(mmsi, hours=hours)[-12:]
        except Exception:
            return []

    def scan_approaches(self, limit=3000) -> dict:
        """Ищет суда без нашего порта в AIS, которые по ходу идут к нам.

        Один кадр ничего не решает: судно подтверждается либо убыванием
        расстояния до порта по треку (не меньше `approach_min_closing_km`
        за `approach_min_track_minutes`), либо повторными наблюдениями
        с тем же курсом (`approach_confirm_hits` за `approach_confirm_minutes`).
        """
        now = time.monotonic()
        state = self._approach
        checked = confirmed = 0
        seen = set()
        known_place = self.config.get("ports") or []
        for vessel in self.store.vessels(limit):
            mmsi = str(vessel.get("mmsi") or "")
            if not mmsi:
                continue
            # уже наши — по порту в Destination или по стоянке в порту/на рейде
            if self.destination_is_ours(vessel.get("destination")):
                state.pop(mmsi, None)
                continue
            if port_place(vessel, known_place, berth_watch_km(self.config)):
                state.pop(mmsi, None)
                continue
            hit = self.approach_port(vessel)
            if not hit:
                state.pop(mmsi, None)
                continue
            checked += 1
            seen.add(mmsi)
            entry = state.get(mmsi)
            if not entry or entry.get("port") != hit["port_name"]:
                entry = {"first": now, "hits": 0}
            entry.update(hit)
            entry["last"] = now
            entry["hits"] = int(entry.get("hits") or 0) + 1
            closing = hit.get("closing_km")
            by_track = (closing is not None
                        and closing >= self.approach_min_closing_km()
                        and (hit.get("span_min") or 0) >= self.approach_min_track_minutes())
            entry["confirmed"] = bool(by_track or (
                entry["hits"] >= self.approach_confirm_hits()
                and now - entry["first"] >= self.approach_confirm_minutes() * 60.0))
            state[mmsi] = entry
            if entry["confirmed"]:
                confirmed += 1
        # забываем тех, кого долго не видели или кто уже не идёт к нам
        for mmsi in list(state):
            if mmsi not in seen and now - state[mmsi].get("last", 0.0) > 1800.0:
                state.pop(mmsi, None)
        if confirmed:
            names = [mmsi for mmsi, entry in state.items() if entry.get("confirmed")]
            self.log(f"По курсу к нашим портам: подтверждено {confirmed} "
                     f"(проверено {checked}): {', '.join(names[:8])}")
        return {"checked": checked, "confirmed": confirmed}

    def approach_confirmed(self, mmsi):
        """Подтверждённое судно, идущее к нам по курсу — или None."""
        entry = self._approach.get(str(mmsi or ""))
        return entry if entry and entry.get("confirmed") else None

    def approach_mmsis(self) -> set:
        """MMSI всех подтверждённых «идёт к нам по курсу»."""
        return {mmsi for mmsi, entry in self._approach.items() if entry.get("confirmed")}

    def _approach_worker(self):
        """Каждые две минуты проверяет, кто идёт к нам без порта в AIS."""
        if self.stop_event.wait(45):
            return
        while not self.stop_event.is_set():
            try:
                self.scan_approaches()
            except Exception as error:
                self.log(f"Проверка курса к портам: {net.brief_error(error)}")
            if self.stop_event.wait(120):
                break

    def _accept_position(self, mmsi, lat, lon, sog=None, cog=None, moment=None,
                         source=None) -> bool:
        """Пишет позицию источника, если она новее и правдоподобна."""
        if lat is None or lon is None or moment is None:
            return False
        if not valid_coordinates(lat, lon):
            self._reject_position(mmsi, lat, lon, source, "координаты вне диапазона")
            return False
        sog, cog, _heading = clean_motion(sog, cog)
        vessel = self.store.vessel(mmsi) or {}
        stored = parse_iso(vessel.get("position_at"))
        if stored is not None and moment <= stored:
            return False
        if not self._position_allowed(mmsi, lat, lon, moment, source):
            return False
        self.store.upsert_position(mmsi, lat, lon, sog=sog, cog=cog, when=moment)
        self.store.add_position(mmsi, lat, lon, sog, cog, moment)
        return True

    def _position_allowed(self, mmsi, lat, lon, moment, source=None) -> bool:
        """Диапазон координат и предел скорости перехода между точками.

        Ошибка источника (чужая точка, перепутанный MMSI) уводит судно на
        десятки километров за секунду. Такая точка не должна попадать на
        радар; исключение — если её подтверждает другой источник рядом по
        времени: значит, судно действительно там (например, сменило район).
        """
        if not valid_coordinates(lat, lon):
            self._reject_position(mmsi, lat, lon, source, "координаты вне диапазона")
            return False
        vessel = self.store.vessel(mmsi) or {}
        stored = parse_iso(vessel.get("position_at"))
        if stored is None or vessel.get("lat") is None or vessel.get("lon") is None:
            return True
        try:
            elapsed = max(0.0, (moment - stored).total_seconds())
            km = geo.haversine_km(float(vessel["lat"]), float(vessel["lon"]),
                                  float(lat), float(lon))
        except (TypeError, ValueError):
            return True
        allowed = max(2.0, MAX_SPEED_KNOTS * 1.852 * (elapsed / 3600.0) + 1.0)
        if km <= allowed:
            return True
        if self._confirmed_elsewhere(mmsi, lat, lon, moment, source):
            self.log(f"Точка {mmsi}: переход {km:.0f} км за {elapsed:.0f} с "
                     f"подтверждён другим источником.")
            return True
        self._reject_position(mmsi, lat, lon, source,
                              f"скачок {km:.0f} км за {elapsed:.0f} с")
        return False

    def _confirmed_elsewhere(self, mmsi, lat, lon, moment, source=None,
                             km=5.0, minutes=15.0) -> bool:
        """Есть ли рядом по времени и месту точка другого источника."""
        try:
            rows = self.store.source_positions(mmsi)
        except Exception:
            return False
        for row in rows:
            if source and row.get("source") == source:
                continue
            try:
                other = parse_iso(row.get("ts"))
                other_lat = float(row["lat"])
                other_lon = float(row["lon"])
            except (TypeError, ValueError, KeyError):
                continue
            if other is None or abs((other - moment).total_seconds()) > minutes * 60:
                continue
            try:
                if geo.haversine_km(float(lat), float(lon), other_lat, other_lon) <= km:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def _reject_position(self, mmsi, lat, lon, source, reason):
        """Пишет отброшенную точку в журнал, но не чаще раза в 10 минут."""
        now = time.monotonic()
        cache = getattr(self, "_position_rejects", None)
        if cache is None:
            cache = self._position_rejects = {}
        if now - cache.get(mmsi, 0.0) < 600:
            return
        if len(cache) > 20000:
            cache.clear()
        cache[mmsi] = now
        name = (self.store.vessel(mmsi) or {}).get("name") or mmsi
        self.log(f"Точка {name} ({source or 'источник'}) отброшена: {reason}.")

    def refresh_vessel(self, mmsi) -> dict | None:
        """Срочно обновляет одно судно по прямому запросу к Open Waters.

        Один HTTP-запрос отдаёт последнюю позицию (`seen`), ход, курс, место
        рядом и паспорт (IMO, позывной, длина, осадка, назначение, ETA) —
        это быстрее, чем ждать следующего сообщения в общем потоке AIS.
        """
        data = ais_feed.fetch_vessel(str(mmsi))
        if not data:
            return None
        return self._apply_vessel_data(mmsi, data)

    def refresh_vessels(self, mmsis) -> int:
        """Обновляет пачку судов: до 10 MMSI за один запрос Open Waters.

        Сайт разрешает 120 запросов в минуту на адрес, а судов в базе больше
        двух тысяч. Поэтому позиции берутся пачками: один запрос отвечает
        сразу за десять судов, и свежие данные успевают ко всем, а не только
        к первым восьмидесяти.
        """
        ids = []
        for value in mmsis or []:
            mmsi = str(value or "").strip()
            if mmsi:
                ids.append(mmsi)
        updated = 0
        size = max(1, int(getattr(ais_feed, "OPENWATERS_BATCH", 10)))
        for start in range(0, len(ids), size):
            if self.stop_event.is_set():
                break
            try:
                found = ais_feed.fetch_vessels(ids[start:start + size])
            except Exception as error:
                self.log(f"Обновление координат: {net.brief_error(error)}")
                continue
            for data in found:
                try:
                    if self._apply_vessel_data(data.get("mmsi"), data):
                        updated += 1
                except Exception:
                    continue
        return updated

    def _apply_vessel_data(self, mmsi, data) -> dict | None:
        """Пишет в базу позицию и паспорт из ответа Open Waters."""
        if not isinstance(data, dict):
            return None
        mmsi = str(mmsi or data.get("mmsi") or "").strip()
        if not mmsi:
            return None
        # источник отдаёт время в UTC с «Z»: переводим в местное, как в базе
        moment = None
        seen = str(data.get("seen") or "").strip()
        if seen:
            try:
                parsed = datetime.fromisoformat(seen.replace("Z", "+00:00"))
                moment = (parsed.astimezone().replace(tzinfo=None)
                          if parsed.tzinfo else parsed)
            except ValueError:
                moment = parse_iso(seen)
        sog, cog, _heading = clean_motion(data.get("sog"), data.get("cog"))
        self.store.save_source_position(
            str(mmsi), "openwaters", data.get("lat"), data.get("lon"),
            sog, cog, moment)
        fresh = self._accept_position(str(mmsi), data.get("lat"), data.get("lon"),
                                      sog, cog, moment, "openwaters")
        # паспорт из прямого запроса идёт теми же полями, что и от других
        # источников: свежесть решается по каждому полю отдельно
        for field, value in (("name", data.get("name")),
                             ("imo", str(data.get("imo") or "") or None),
                             ("callsign", data.get("callsign")),
                             ("destination", data.get("destination")),
                             ("draft", data.get("draught")),
                             ("eta_declared", data.get("eta")),
                             ("length_m", data.get("length")),
                             ("beam_m", data.get("beam"))):
            if value not in (None, ""):
                self.store.save_field(str(mmsi), field, value, moment, "openwaters")
        self.store.upsert_static(str(mmsi), **self.merged_static(str(mmsi)))
        return dict(data, fresh=bool(fresh))

    def card_feed(self):
        """Один поток карточек Ship Radar 24 на всё приложение.

        У потока своя сессия с cookies сайта: первое открытие главной
        страницы стоит несколько секунд, и повторять его на каждую карточку
        нельзя — карточка в окне должна обновляться быстро.
        """
        with self._card_feed_lock:
            feed = self._card_feed
            if feed is None:
                feed = services_feed.build(
                    "srd", self._receive, self.log, self.stop_event,
                    vessels=lambda: [])
                self._card_feed = feed
            return feed

    def refresh_card(self, mmsi, name="") -> dict | None:
        """Разовая карточка судна на Ship Radar 24 — по кнопке «Обновить».

        Open Waters знает не все суда: местные буксиры и катера есть только
        в карточке сайта (именно оттуда пришла позиция STAR). Запрашиваем
        не чаще раза в две минуты на судно, чтобы не злить сайт.
        """
        mmsi = str(mmsi or "").strip()
        if not mmsi or not str(name or "").strip():
            return None
        now = time.monotonic()
        asked = getattr(self, "_card_asked", None)
        if asked is None:
            asked = self._card_asked = {}
        if now - asked.get(mmsi, -1e9) < 120.0:
            return None
        asked[mmsi] = now
        try:
            feed = self.card_feed()
        except Exception as error:
            self.log(f"Карточка {mmsi}: {net.brief_error(error)}")
            return None
        if feed is None:
            return None
        try:
            return feed.poll_vessel(mmsi, name)
        except Exception as error:
            self.log(f"Карточка {mmsi}: {net.brief_error(error)}")
            return None

    def refresh_shipfinder(self, mmsi) -> dict | None:
        """Разовая позиция с публичной карты ShipFinder — по кнопке.

        Нужна для «молчащих» судов: AIS от них не приходит, Open Waters их не
        знает, а карточка ShipFinder отдаёт последнюю известную точку, курс,
        скорость, осадку и назначение. Время сайта может уходить вперёд —
        shipfinder_position уже заменяет будущее текущим.
        """
        mmsi = str(mmsi or "").strip()
        if not mmsi.isdigit():
            return None
        found = services_feed.shipfinder_position(mmsi, timeout=20)
        if not found:
            return None
        moment = found.get("at") or datetime.now()
        try:
            self.store.save_source_position(
                mmsi, "shipfinder", found.get("lat"), found.get("lon"),
                found.get("sog"), found.get("cog"), moment)
        except Exception:
            pass
        updated = self._accept_position(
            mmsi, found.get("lat"), found.get("lon"), found.get("sog"),
            found.get("cog"), moment, "shipfinder")
        saved = False
        for field, value in (("destination", found.get("destination")),
                             ("draft", found.get("draft")),
                             ("eta_declared", found.get("eta"))):
            cleaned = valid_static_field(field, value)
            if cleaned is not None:
                try:
                    saved = self.store.save_field(
                        mmsi, field, cleaned, moment, "shipfinder") or saved
                except Exception:
                    pass
        if saved:
            try:
                self.store.upsert_static(mmsi, **self.merged_static(mmsi))
            except Exception:
                pass
        return dict(found, updated=bool(updated))

    def refresh_vessel_now(self, mmsi) -> dict:
        """Обновляет одно судно прямо сейчас — все источники одновременно.

        Раньше Open Waters, ShipFinder и карточка сайта спрашивались по
        очереди, и открытая карточка ждала сумму всех ответов (до минуты и
        больше). Теперь запросы уходят вместе, и в карточку сразу идёт то,
        что ответило первым; окно перерисовывает её по свежим данным базы.
        """
        from concurrent.futures import ThreadPoolExecutor

        mmsi = str(mmsi or "").strip()
        if not mmsi:
            return {"text": "судно не выбрано", "fresh": False}
        row = self.store.vessel(mmsi) or {}
        name = str(row.get("name") or "")
        lat, lon = row.get("lat"), row.get("lon")

        brief = net.brief_error

        def openwaters():
            try:
                data = self.refresh_vessel(mmsi)
            except Exception as error:
                return "error", f"Open Waters: {brief(error)}"
            if not data:
                return "none", "Open Waters: судна нет в базе"
            if data.get("fresh"):
                return "ok", "Open Waters: новая позиция"
            return "same", "Open Waters: позиция без изменений"

        def shipfinder():
            try:
                found = self.refresh_shipfinder(mmsi)
            except Exception as error:
                return "error", f"ShipFinder: {brief(error)}"
            if not found or found.get("lat") is None:
                return "none", "ShipFinder: позиции нет"
            point = f"{float(found['lat']):.5f}, {float(found['lon']):.5f}"
            stamp = found.get("at")
            when = f" от {stamp:%d.%m %H:%M}" if stamp else ""
            if found.get("updated"):
                return "ok", f"ShipFinder: позиция обновлена ({point}{when})"
            return "same", f"ShipFinder: координаты подтверждены ({point}{when})"

        def card():
            if not name:
                return "none", "карточки нет: имя судна неизвестно"
            try:
                payload = self.refresh_card(mmsi, name)
            except Exception as error:
                return "error", f"карточка сайта: {brief(error)}"
            if payload and payload.get("lat") is not None:
                return "ok", "карточка сайта: позиция обновлена"
            if payload:
                return "same", "карточка сайта: прочитана, позиции нет"
            return "same", "карточка сайта: повтор через минуту"

        def near():
            # точечные снимки района: кто из карт знает это судно
            parts = []
            fresh_here = False
            for source, title, loader in (
                    ("snapshot", "снимок Open Waters",
                     lambda: ais_feed.snapshot_near(lat, lon)),
                    ("goradar", "Goradar",
                     lambda: services_feed.goradar_near(lat, lon)),
                    ("mlive", "MarineTraffic.live",
                     lambda: services_feed.mlive_near(lat, lon))):
                try:
                    events = loader()
                except Exception as error:
                    parts.append(f"{title}: {brief(error)}")
                    continue
                found = next((event for event in events
                              if str(event.get("mmsi")) == mmsi), None)
                if not found:
                    parts.append(f"{title}: нет данных")
                    continue
                if self._apply_near_found(mmsi, found, source):
                    fresh_here = True
                    parts.append(f"{title}: новая позиция")
                else:
                    parts.append(f"{title}: позиция без изменений")
            return fresh_here, parts

        jobs = {"ow": openwaters, "sfp": shipfinder}
        if name:
            jobs["card"] = card
        if lat is not None and lon is not None:
            jobs["near"] = near
        results = {}
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = {key: pool.submit(job) for key, job in jobs.items()}
            for key, future in futures.items():
                try:
                    results[key] = future.result(timeout=120)
                except Exception as error:
                    results[key] = "error", f"{key}: {brief(error)}"

        parts = []
        fresh = False
        for key in ("ow", "sfp", "card"):
            item = results.get(key)
            if not item:
                continue
            state, text = item
            parts.append(text)
            if state == "ok":
                fresh = True
        flashed = results.get("near")
        if flashed:
            near_fresh, near_parts = flashed
            parts.extend(near_parts)
            fresh = fresh or near_fresh
        head = "✓ обновлено: " if fresh else "позиция без изменений: "
        return {"text": head + "; ".join(parts), "fresh": fresh}

    def _apply_near_found(self, mmsi, found, source) -> bool:
        """Пишет точку из точечного запроса к источнику.

        Возвращает True, только если точка оказалась новее той, что уже
        в базе: старые ответы источников не должны перебивать свежие.
        """
        lat, lon = found.get("lat"), found.get("lon")
        if lat is None or lon is None:
            return False
        moment = found.get("at") or datetime.now()
        sog, cog, _heading = clean_motion(found.get("sog"), found.get("cog"))
        try:
            self.store.save_source_position(
                str(mmsi), source, lat, lon, sog, cog, moment)
        except Exception:
            pass
        return bool(self._accept_position(
            str(mmsi), lat, lon, sog, cog, moment, source))

    def refresh_focus(self, limit=20) -> dict:
        """Обновляет по прямому запросу наши суда и закреплённые (pinned)."""
        focus = []
        try:
            focus.extend(self.pinned_mmsis or [])
        except Exception:
            pass
        # суда из правил сторожа обновляются так же, как закреплённые
        focus.extend(sorted(self.watched_mmsis()))
        try:
            vessels = self.related_vessels(400)
        except Exception:
            vessels = []
        for vessel in vessels:
            mmsi = str(vessel.get("mmsi") or "")
            if not mmsi or mmsi in focus:
                continue
            focus.append(mmsi)
        # наши суда и закреплённые обновляются пачками по 10 MMSI: один запрос
        # отвечает сразу за десять судов, поэтому свежие координаты получают
        # все, а не только те, кому хватило лимита сайта
        batch = focus[:max(1, int(limit))]
        try:
            updated = self.refresh_vessels(batch)
        except Exception as error:
            self.log(f"Обновление наших судов: {net.brief_error(error)}")
            return {"checked": len(batch), "updated": 0}
        return {"checked": len(batch), "updated": updated}

    # ------------------------------------------- координаты «в моменте» (ShipFinder)
    def live_web_candidates(self, limit=12, stale_minutes=5.0) -> list:
        """Суда, которым полезно уточнить позицию на внешней карте.

        Свежие позиции не трогаем: внешняя карта нужна там, где AIS молчит.
        Закреплённые суда идут первыми, затем идущие в наши порты.
        """
        try:
            limit = max(1, int(limit))
        except (TypeError, ValueError):
            limit = 12
        cutoff = datetime.now() - timedelta(minutes=max(1.0, float(stale_minutes or 5)))
        pinned = set(str(item) for item in (self.pinned_mmsis or ()))
        fresh = datetime.now() - timedelta(minutes=2)

        def priority(row):
            mmsi = str(row.get("mmsi") or "")
            if mmsi in pinned:
                return 0
            if self.destination_is_ours(row.get("destination")):
                return 1
            if row.get("port"):
                return 2
            if row.get("tracked"):
                return 3
            return 9

        picked = []
        for row in self.store.vessels(3000):
            mmsi = str(row.get("mmsi") or "")
            if not mmsi:
                continue
            rank = priority(row)
            moment = parse_iso(row.get("position_at"))
            if moment is not None and moment >= fresh:
                continue
            if moment is not None and moment >= cutoff and rank != 0:
                continue
            picked.append((rank, moment, row))
        picked.sort(key=lambda item: (item[0],
                                      -(item[1].timestamp() if item[1] else 0)))
        return [row for _rank, _moment, row in picked[:limit]]

    def refresh_live_positions(self, limit=None) -> dict:
        """Точечно обновляет координаты наших судов на публичной карте."""
        if limit is None:
            limit = int(self.config.get("sfp_limit") or 12)
        stale = float(self.config.get("sfp_stale_minutes") or 5)
        rows = self.live_web_candidates(limit=limit, stale_minutes=stale)
        # запросы к карте идут параллельно: раньше суда читались по одному
        # с паузой 0.8 с, и 12 судов занимали больше 20 секунд
        from concurrent.futures import ThreadPoolExecutor

        def fetch(row):
            if self.stop_event.is_set():
                return None
            mmsi = str(row.get("mmsi"))
            try:
                found = services_feed.shipfinder_position(mmsi)
            except Exception:
                found = None
            time.sleep(0.2)
            return mmsi, found

        fetched = []
        if rows:
            workers = max(1, min(4, len(rows)))
            with ThreadPoolExecutor(max_workers=workers,
                                    thread_name_prefix="shipfinder-") as pool:
                fetched = [item for item in pool.map(fetch, rows) if item]
        checked = 0
        updated = 0
        # в базу пишет только этот поток: соединение SQLite общее на процесс
        for mmsi, found in fetched:
            checked += 1
            if not found:
                continue
            moment = found.get("at") or datetime.now()
            try:
                self.store.save_source_position(
                    mmsi, "shipfinder", found.get("lat"), found.get("lon"),
                    found.get("sog"), found.get("cog"), moment)
            except Exception:
                pass
            if self._accept_position(mmsi, found.get("lat"), found.get("lon"),
                                     found.get("sog"), found.get("cog"),
                                     moment, "shipfinder"):
                updated += 1
            for field, value in (("destination", found.get("destination")),
                                 ("draft", found.get("draft")),
                                 ("eta_declared", found.get("eta"))):
                cleaned = valid_static_field(field, value)
                if cleaned is not None:
                    try:
                        self.store.save_field(mmsi, field, cleaned, moment, "shipfinder")
                    except Exception:
                        pass
        if checked:
            stamp = datetime.now().strftime("%H:%M")
            self._set_service_status("sfp", f"обновлено {updated} из {checked} · {stamp}")
            if updated:
                self.log(f"ShipFinder: свежие координаты у {updated} из {checked} судов.")
        return {"checked": checked, "updated": updated}

    def _live_web_worker(self):
        """Каждые N минут уточняет позиции наших судов на публичной карте."""
        try:
            minutes = float(self.config.get("sfp_minutes") or 5)
        except (TypeError, ValueError):
            minutes = 5
        # короткая пауза: свежие координаты нужны сразу после открытия,
        # а не через полторы минуты
        if self.stop_event.wait(10):
            return
        while not self.stop_event.is_set():
            try:
                if self.config.get("use_sfp", True):
                    self.refresh_live_positions()
            except Exception as error:
                self.log(f"ShipFinder: {net.brief_error(error)}")
            if self.stop_event.wait(max(120.0, minutes * 60.0)):
                break

    # ------------------------------------------- история порт-заходов (кэш)
    def _load_portcalls(self) -> dict:
        try:
            data = json.loads(services_feed.SHIPRADAR_PORTCALLS_PATH
                              .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_portcalls(self, data) -> None:
        path = services_feed.SHIPRADAR_PORTCALLS_PATH
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                           encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def portcalls_history(self, mmsi) -> dict:
        """Заходы судна из кэша MarineTraffic.live (обновляет фоновый поток)."""
        return self._load_portcalls().get(str(mmsi or "")) or {}

    def portcall_candidates(self, limit=25) -> list:
        """Наши и закреплённые суда: для них важна история конечных портов."""
        try:
            limit = max(1, int(limit))
        except (TypeError, ValueError):
            limit = 25
        pinned = set(str(item) for item in (self.pinned_mmsis or ()))

        def rank(row):
            mmsi = str(row.get("mmsi") or "")
            if mmsi in pinned:
                return 0
            if self.destination_is_ours(row.get("destination")):
                return 1
            if row.get("tracked"):
                return 2
            if row.get("port"):
                return 3
            return 9

        rows = []
        for row in self.store.vessels(3000):
            if not str(row.get("mmsi") or "") or not row.get("name"):
                continue
            moment = parse_iso(row.get("position_at"))
            rows.append((rank(row), -(moment.timestamp() if moment else 0), row))
        rows.sort(key=lambda item: (item[0], item[1]))
        return [row for _rank, _moment, row in rows[:limit]]

    def refresh_portcalls(self, limit=25, ttl_hours=24) -> dict:
        """Догружает историю заходов для наших судов и складывает в кэш."""
        cache = self._load_portcalls()
        now = time.time()
        targets = []
        for row in self.portcall_candidates(limit):
            mmsi = str(row.get("mmsi"))
            item = cache.get(mmsi) or {}
            try:
                fetched = float(item.get("fetched") or 0)
            except (TypeError, ValueError):
                fetched = 0
            if fetched and now - fetched < ttl_hours * 3600:
                continue
            targets.append(mmsi)
        # история заходов читается параллельно: пауза 1 с на судно
        # превращала 25 судов в полминуты ожидания
        from concurrent.futures import ThreadPoolExecutor

        def fetch(mmsi):
            if self.stop_event.is_set():
                return mmsi, None
            try:
                data = services_feed.shipradar_portcalls(mmsi)
            except Exception:
                data = None
            time.sleep(0.25)
            return mmsi, data

        fetched = []
        if targets:
            with ThreadPoolExecutor(max_workers=max(1, min(4, len(targets))),
                                    thread_name_prefix="portcalls-") as pool:
                fetched = list(pool.map(fetch, targets))
        checked = updated = 0
        for mmsi, data in fetched:
            checked += 1
            if not data:
                continue
            data["fetched"] = now
            cache[mmsi] = data
            updated += 1
        if updated:
            self._save_portcalls(cache)
            self.log(f"Порты заходов: обновлено {updated} из {checked} судов.")
        return {"checked": checked, "updated": updated}

    def _portcalls_worker(self):
        """Раз в два часа обновляет историю заходов наших судов."""
        if self.stop_event.wait(45):
            return
        while not self.stop_event.is_set():
            try:
                self.refresh_portcalls()
            except Exception as error:
                self.log(f"Порты заходов: {net.brief_error(error)}")
            if self.stop_event.wait(2 * 3600):
                break

    # ------------------------------------------- резерв при молчании AIS
    def failover_state(self) -> dict:
        return {"active": bool(getattr(self, "_failover_active", False)),
                "silence": self.feed_silence_minutes(),
                "since": getattr(self, "_failover_started", None),
                "last": getattr(self, "_failover_last", 0.0)}

    def check_failover(self) -> bool:
        """Переключает постоянную передачу на альтернативы при тишине AIS."""
        try:
            limit_minutes = float(self.config.get("failover_minutes") or 8)
        except (TypeError, ValueError):
            limit_minutes = 8.0
        silence = self.feed_silence_minutes()
        alive = [feed for feed in self.ais_feeds() if feed.is_alive()]
        # «Нет живых потоков» — тоже поломка, но при только что стартовавшей
        # программе данных ещё нет: ждём тот же порог тишины.
        if silence < max(2.0, limit_minutes):
            if getattr(self, "_failover_active", False):
                self._failover_active = False
                minutes = 0.0
                started = getattr(self, "_failover_started", None)
                if started:
                    minutes = (datetime.now() - started).total_seconds() / 60.0
                self.log(f"Живой AIS вернулся — резерв выключен "
                         f"(молчал ≈ {minutes:.0f} мин).")
            return False
        if not getattr(self, "_failover_active", False):
            self._failover_active = True
            self._failover_started = datetime.now()
            self.log(f"Живой AIS молчит {silence:.0f} мин (потоков живо: "
                     f"{len(alive)}) — включаю резерв: Open Waters, ShipFinder "
                     f"и карточки сайта.")
        try:
            every = float(self.config.get("failover_poll_minutes") or 3) * 60.0
        except (TypeError, ValueError):
            every = 180.0
        if time.time() - getattr(self, "_failover_last", 0.0) < every:
            return True
        self._failover_last = time.time()
        threading.Thread(target=self._failover_refresh, daemon=True,
                         name="failover-refresh").start()
        return True

    def _failover_refresh(self):
        """Внеочередной опрос альтернативных источников позиций."""
        asked = 0
        try:
            asked = self.refresh_all_sources()
        except Exception as error:
            self.log(f"Резерв: источники не проснулись ({net.brief_error(error)})")
        try:
            self.refresh_focus(limit=30)
        except Exception as error:
            self.log(f"Резерв: Open Waters — {net.brief_error(error)}")
        limit = int(self.config.get("failover_limit") or 40)
        try:
            result = self.refresh_live_positions(limit=limit)
            self.log(f"Резерв: ShipFinder проверил {result['checked']} судов, "
                     f"новых позиций {result['updated']}; источников разбужено {asked}.")
        except Exception as error:
            self.log(f"Резерв: ShipFinder — {net.brief_error(error)}")

    def _failover_worker(self):
        if self.stop_event.wait(60):
            return
        while not self.stop_event.is_set():
            try:
                self.check_failover()
            except Exception as error:
                self.log(f"Резерв источников: {net.brief_error(error)}")
            if self.stop_event.wait(60):
                break

    def reconcile_vessels(self, limit=3000) -> int:
        """Приводит строки судов к самым свежим допустимым значениям полей.

        Даже если раньше в базу попал мусор или старое значение обошло
        послойную проверку, при старте строка собирается заново из журнала
        полей: у каждого поля своё время и источник, побеждает свежайшее.
        """
        try:
            rows = self.store.vessels(limit)
        except Exception:
            return 0
        changed = 0
        for row in rows:
            mmsi = str(row.get("mmsi") or "")
            if not mmsi:
                continue
            values = self.merged_static(mmsi)
            if not values:
                continue
            if all(str(row.get(field)) == str(value) for field, value in values.items()):
                continue
            try:
                self.store.upsert_static(mmsi, touch=False, **values)
                changed += 1
            except Exception:
                continue
        if changed:
            self.log(f"Данные судов сверены с источниками: обновлено {changed}.")
        return changed

    def bulk_refresh(self, batch=150, workers=6) -> dict:
        """Обновляет позиции очередной пачки судов — по кругу, без пропусков.

        Каждый проход берёт следующий кусок списка (наши и закреплённые первыми,
        дальше все остальные, включая скрытые), поэтому за несколько минут
        координаты обновляются у всех судов базы, а не только у тех, кому
        повезло попасть в MMSI-подписку AISStream.
        """
        from concurrent.futures import ThreadPoolExecutor

        try:
            # обновляем все суда базы, а не только связанные с нашими портами:
            # координаты нужны по любому судну, которое может появиться на карте
            rows = self.store.vessels(4000)
        except Exception:
            rows = []
        if not rows:
            return {"checked": 0, "updated": 0}
        pinned = set(getattr(self, "pinned_mmsis", ()) or ())
        ordered = sorted(rows, key=lambda row: (
            0 if str(row.get("mmsi")) in pinned else
            1 if self.destination_is_ours(row.get("destination")) else 2,
            str(row.get("mmsi"))))
        offset = getattr(self, "_bulk_offset", 0) % len(ordered)
        slice_ = ordered[offset:offset + batch]
        if len(slice_) < batch:
            slice_ += ordered[:batch - len(slice_)]
        self._bulk_offset = (offset + len(slice_)) % len(ordered)

        def one(chunk):
            try:
                return self.refresh_vessels(chunk)
            except Exception:
                return 0

        size = max(1, int(getattr(ais_feed, "OPENWATERS_BATCH", 10)))
        # в slice_ лежат строки судов, а запрос идет по MMSI: собираем номера
        mmsis = [str(row.get("mmsi") or "").strip() for row in slice_]
        mmsis = [mmsi for mmsi in mmsis if mmsi]
        chunks = [mmsis[start:start + size]
                  for start in range(0, len(mmsis), size)]
        try:
            with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(chunks)))) as pool:
                results = list(pool.map(one, chunks))
        except Exception as error:
            self.log(f"Обновление координат: {net.brief_error(error)}")
            return {"checked": len(slice_), "updated": 0}
        return {"checked": len(slice_), "updated": sum(results),
                "total": len(ordered)}

    def _bulk_refresh_worker(self):
        """Крутит обновление координат всех судов, пока приложение запущено."""
        if self.stop_event.wait(45):
            return
        while not self.stop_event.is_set():
            try:
                if not self.config.get("bulk_refresh_enabled", True):
                    if self.stop_event.wait(120):
                        break
                    continue
                result = self.bulk_refresh(
                    batch=int(self.config.get("bulk_refresh_batch") or 150),
                    workers=int(self.config.get("bulk_refresh_workers") or 6))
                if result.get("checked"):
                    # итог последнего прохода показывается на вкладке «Подключение»
                    self.last_bulk = dict(result, at=datetime.now())
                    self.log(f"Координаты: обновлено {result['updated']} из "
                             f"{result['checked']} (в базе {result.get('total', '?')}).")
            except Exception as error:
                self.log(f"Обновление координат: {net.brief_error(error)}")
            try:
                pause = float(self.config.get("bulk_refresh_pause_seconds") or 5)
            except (TypeError, ValueError):
                pause = 5.0
            if self.stop_event.wait(max(1.0, pause)):
                break

    def _focus_refresh_worker(self):
        """Каждые несколько минут тянет свежие данные по нашим судам."""
        try:
            minutes = float(self.config.get("focus_refresh_minutes") or 5)
        except (TypeError, ValueError):
            minutes = 5.0
        if self.stop_event.wait(20):
            return
        while not self.stop_event.is_set():
            try:
                result = self.refresh_focus(limit=int(self.config.get("focus_refresh_limit") or 20))
                if result.get("updated"):
                    self.log(f"Свежие данные: обновлено {result['updated']} "
                             f"из {result['checked']} судов (Open Waters).")
            except Exception as error:
                self.log(f"Обновление наших судов: {net.brief_error(error)}")
            if self.stop_event.wait(max(60.0, minutes * 60.0)):
                break

    def revive_vessel(self, mmsi) -> str | None:
        """Ищет судно заново во всех источниках, прежде чем убрать его.

        Сначала трек Open Waters (без ключа, по MMSI), затем VesselAPI, если
        в настройках задан его бесплатный ключ. Возвращает название источника,
        где нашлась более свежая точка, либо None — тогда судно остаётся
        скрытым во всех вкладках.
        """
        vessel = self.store.vessel(mmsi) or {}
        name = vessel.get("name") or mmsi
        stored = parse_iso(vessel.get("position_at"))
        try:
            points = ais_feed.fetch_track(mmsi, timeout=15)
        except Exception:
            points = []
        if points:
            last = points[-1]
            moment = last.get("at")
            if moment is not None and (stored is None or moment > stored):
                if self._accept_position(mmsi, last.get("lat"), last.get("lon"),
                                         last.get("sog"), None, moment,
                                         "openwaters"):
                    self.log(f"AIS-поиск: {name} найден заново в треке Open Waters.")
                    return "Open Waters"
        key = str(self.config.get("vesselapi_key") or "").strip()
        if key:
            try:
                found = services_feed.vesselapi_position(mmsi, key)
            except Exception as error:
                self.log(f"AIS-поиск (VesselAPI): {net.brief_error(error)}")
                found = None
            if found and self._accept_position(mmsi, found.get("lat"), found.get("lon"),
                                               found.get("sog"), found.get("cog"),
                                               found.get("at"), "vesselapi"):
                values = {}
                for field, value in (("draft", found.get("draft")),
                                     ("destination", found.get("destination")),
                                     ("eta_declared", found.get("eta"))):
                    cleaned = valid_static_field(field, value)
                    if cleaned is not None:
                        values[field] = cleaned
                        self.store.save_field(mmsi, field, cleaned,
                                              found.get("at"), "vesselapi")
                if values:
                    self.store.upsert_static(mmsi, **self.merged_static(mmsi))
                self.log(f"AIS-поиск: {name} найден заново в VesselAPI.")
                return "VesselAPI"
        return None

    def stale_focus(self, max_age_hours=48.0, limit=40) -> list:
        """Суда нашей обстановки с устаревшей позицией — кого искать заново."""
        result = []
        for vessel in self.port_focus_vessels(3000, include_old=True):
            age = position_age_hours(vessel)
            if age is None or age <= stale_hours(vessel, self.config):
                continue
            if age > float(max_age_hours):
                continue
            result.append(vessel)
        result.sort(key=lambda row: position_age_hours(row) or 1e9)
        return result[:limit]

    def revive_stale(self, limit=6, max_age_hours=48.0) -> dict:
        """Перепроверяет устаревшие суда по всем источникам.

        Устаревшее судно сначала ищется заново по MMSI. Нашлась свежая точка —
        оно возвращается на радар и во вкладки; не нашлась — остаётся скрытым
        и со временем уходит из базы.
        """
        found = 0
        checked = 0
        sources = {}
        for vessel in self.stale_focus(max_age_hours=max_age_hours, limit=limit):
            if self.stop_event.is_set():
                break
            checked += 1
            try:
                source = self.revive_vessel(str(vessel.get("mmsi")))
            except Exception as error:
                self.log(f"AIS-поиск: {net.brief_error(error)}")
                source = None
            if source:
                found += 1
                sources[source] = sources.get(source, 0) + 1
        if found:
            detail = ", ".join(f"{name}: {count}" for name, count in sources.items())
            self.log(f"AIS-поиск: проверено {checked}, найдено заново {found} ({detail}).")
        return {"checked": checked, "found": found, "sources": sources}

    def port_vessels(self, limit=600) -> list:
        """Суда у причалов и на рейде — для галочки «в порту» и бота.

        Сортировка: сначала те, кто у причала, потом ожидающие лоцмана;
        внутри — по названию порта и имени судна.
        """
        result = []
        for vessel in self.related_vessels(limit):
            place = self.port_place(vessel)
            if not place:
                continue
            row = dict(vessel)
            row.update(place)
            result.append(row)
        result.sort(key=lambda item: (0 if item.get("port_km") == 0 else 1,
                                      str(item.get("port_name") or ""),
                                      str(item.get("name") or "")))
        return result

    def traffic_vessels(self, limit=400) -> list:
        """Чужой трафик района: суда в море, не идущие в наши порты.

        Нужен, чтобы вкладка «В море» показывала всю обстановку, а не только
        наши суда: у каждого — расстояние до ближайшего порта наблюдения.
        """
        ports = self.config.get("ports") or []
        try:
            fresh = float(self.config.get("sea_fresh_hours") or 12)
        except (TypeError, ValueError):
            fresh = 12.0
        rows = self.store.sea_traffic(fresh, limit=2000)
        result = []
        for row in rows:
            lat, lon = row.get("lat"), row.get("lon")
            if lat is None or lon is None:
                continue
            if ports and geo.port_at(lat, lon, ports):
                continue
            nearest = None
            distance = None
            for port in ports:
                try:
                    km = geo.haversine_km(float(lat), float(lon),
                                          float(port["lat"]), float(port["lon"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if distance is None or km < distance:
                    nearest, distance = port, km
            row["nearest_port"] = (nearest or {}).get("name")
            row["nearest_km"] = distance
            row["underway"] = (row.get("sog") or 0) > 0.5
            result.append(row)
        result.sort(key=lambda item: (0 if item["underway"] else 1,
                                      item.get("nearest_km") if item.get("nearest_km") is not None else 9e9))
        return result[:limit]

    def purge_unrelated(self, min_age_hours=48.0) -> int:
        """Удаляет из базы суда, у которых нет связи с нашими портами.

        Связь — наш порт в Destination, визит в наш порт или судно в пределах
        `port_watch_km` от порта. Судно, которое в базе дольше `min_age_hours`
        и за это время ничем себя не проявило, считается чужим: его убираем,
        чтобы оно не занимало место во «Все суда» и не висело на карте.
        Новым судам даётся время: их не трогаем, пока не истекли сутки-двое.
        """
        try:
            min_age_hours = float(min_age_hours or 0)
        except (TypeError, ValueError):
            min_age_hours = 48.0
        deadline = (datetime.now() - timedelta(hours=min_age_hours)
                    if min_age_hours > 0 else None)
        removed = 0
        for vessel in self.store.vessels(100000):
            mmsi = vessel.get("mmsi")
            if not mmsi:
                continue
            if self._vessel_related(mmsi, vessel.get("lat"), vessel.get("lon"), vessel):
                self.store.set_tracked(mmsi, True)
                continue
            if deadline is not None:
                seen = str(vessel.get("first_seen") or vessel.get("updated_at") or "")
                try:
                    since = datetime.fromisoformat(seen[:19])
                except ValueError:
                    since = None
                if since is None or since > deadline:
                    continue
            self.store.drop_vessel(mmsi)
            removed += 1
        return removed

    # ------------------------------------------------------------ приём
    def _receive(self, event):
        try:
            self.events.put_nowait(event)
        except queue.Full:
            self.stats["dropped"] += 1

    def _set_service_status(self, key, text):
        """Статус внешнего сервиса: в словарь и, если есть, в интерфейс."""
        self.service_status[key] = text
        callback = getattr(self, "on_service_status", None)
        if callback:
            try:
                callback(key, text)
            except Exception:
                pass

    def _consume(self, stop_event):
        while not stop_event.is_set():
            try:
                event = self.events.get(timeout=0.5)
            except queue.Empty:
                self._housekeeping()
                continue
            try:
                self.process(event)
            except Exception as error:  # одно плохое сообщение не должно ронять поток
                self.log(f"Ошибка обработки сообщения: {net.brief_error(error)}")
            self._housekeeping()

    def reconcile_open_visits(self, stale_hours=24.0) -> int:
        """Закрывает стоянки, которые уже не подтверждаются координатами.

        Судно могло уйти, пока не было связи, или вообще исчезнуть из списка.
        Держать такую стоянку открытой нельзя: карточка показывает «на месте»,
        хотя последняя точка была в море. Временем ухода становится последняя
        точка внутри порта (или последняя известная точка судна).
        """
        ports = [port for port in (self.config.get("ports") or [])
                 if port.get("lat") is not None and port.get("lon") is not None]
        try:
            limit = timedelta(hours=float(stale_hours))
        except (TypeError, ValueError):
            limit = timedelta(hours=24)
        moment = datetime.now()
        closed = 0
        for visit in self.store.open_visits():
            mmsi = str(visit.get("mmsi") or "")
            entered = parse_iso(visit.get("entered_at"))
            if not mmsi or entered is None:
                continue
            vessel = self.store.vessel(mmsi) or {}
            lat, lon = vessel.get("lat"), vessel.get("lon")
            seen = parse_iso(vessel.get("position_at") or vessel.get("updated_at"))
            fresh = bool(lat is not None and lon is not None and seen
                         and moment - seen <= limit)
            if fresh and ports:
                here = geo.port_at(lat, lon, ports)
                if (here and str(here.get("name") or "").upper()
                        == str(visit.get("port") or "").upper()):
                    continue
            # последняя точка, где судно действительно было в этом порту
            last_inside = None
            stop = seen if seen and seen > entered else moment
            try:
                points = self.store.positions_between(mmsi, visit.get("entered_at"), stop)
            except Exception:
                points = []
            for point in points:
                if not ports or point.get("lat") is None:
                    continue
                hit = geo.port_at(point["lat"], point["lon"], ports)
                if (hit and str(hit.get("name") or "").upper()
                        == str(visit.get("port") or "").upper()):
                    last_inside = parse_iso(point.get("ts")) or last_inside
            when = last_inside
            if when is None and fresh:
                when = seen
            if when is None:
                # связи нет дольше суток: подтвердить стоянку нечем
                if moment - entered <= limit:
                    continue
                try:
                    if self.store.delete_visit(visit.get("id")):
                        closed += 1
                except Exception as error:
                    self.log(f"Сверка стоянок: {mmsi} — {net.brief_error(error)}")
                continue
            if when is None or when < entered:
                when = entered
            try:
                if self.store.close_visit_by_id(visit.get("id"), when):
                    closed += 1
            except Exception as error:
                self.log(f"Сверка стоянок: {mmsi} — {net.brief_error(error)}")
        if closed:
            self.log(f"Сверка стоянок: закрыто {closed} без подтверждения координатами.")
        return closed

    def _housekeeping(self):
        now = time.monotonic()
        if now - self._last_housekeeping < 300:
            return
        self._last_housekeeping = now
        try:
            removed = self.store.prune_positions(self.config.get("history_days") or 7)
            if removed:
                self.log(f"История позиций: удалено старых записей {removed}.")
            self.store.prune_sea_traffic(48)
            # служебные объекты AIS (AtoN, базовые станции) — не суда
            stations = [str(row.get("mmsi")) for row in self.store.vessels(3000)
                        if self.is_station_mmsi(row.get("mmsi"))]
            if stations:
                self.store.purge_vessels(stations)
                self.log(f"Убраны служебные объекты AIS: {len(stations)}.")
            try:
                self.reconcile_open_visits()
            except Exception as error:
                self.log(f"Сверка стоянок: {net.brief_error(error)}")
            forgotten = self.store.forget_vessels(self.config.get("forget_vessels_hours") or 24)
            if forgotten:
                self.log(f"Убрано из списка судов без связи: {forgotten}.")
            added = self.sync_expected()
            if added:
                self.log(f"AIS-catcher: в базу добавлено ожидаемых судов {added}.")
            dropped = self.purge_unrelated(48)
            if dropped:
                self.log(f"Убрано судов без связи с портами дольше двух суток: {dropped}.")
        except Exception as error:
            self.log(f"Обслуживание базы: {net.brief_error(error)}")

    def sync_expected(self) -> int:
        """Заносит суда из бесплатного AIS-catcher в базу — без координат.

        Портовые страницы AIS-catcher — единственный источник без ключа,
        который знает наши суда. Координат он не отдаёт, поэтому судно живёт
        в базе с пустой позицией: на карту оно не попадает, зато видно в
        списках приложения и в боте. Возвращает число новых судов.
        """
        try:
            stamp = portcalls.EXPECTED_PATH.stat().st_mtime
        except OSError:
            return 0
        if stamp == getattr(self, "_expected_stamp", None):
            return 0
        rows = portcalls.expected_rows()
        self._expected_stamp = stamp
        added = 0
        for row in rows:
            mmsi = str(row.get("mmsi") or "").strip()
            if not mmsi.isdigit():
                continue
            port = row.get("port") or row.get("locode")
            if not port:
                continue
            known = self.store.vessel(mmsi)
            values = {"destination": port}
            if not known:
                values["name"] = row.get("name") or None
                if row.get("type"):
                    values["type_label"] = row["type"]
                added += 1
            self.store.upsert_static(mmsi, **values)
            self.store.set_tracked(mmsi, True)
        return added

    def process(self, event):
        kind = event.get("kind")
        if kind == "confirmation":
            self.log(f"Подписка AIS подтверждена (сжатие: {'да' if event.get('compression') else 'нет'}).")
            return
        if kind == "static":
            self._process_static(event)
        elif kind == "position":
            self._process_position(event)

    @staticmethod
    def is_station_mmsi(mmsi) -> bool:
        """MMSI служебных объектов AIS, а не судов.

        99xxxxxxx — плавучие предупреждения (AtoN), 111xxxxxx — поисковые
        самолёты, 00xxxxxxx — береговые станции и базовые объекты.
        На карте они выгляели бы как стоящие в порту «суда» с именами
        вроде «OBSTN WITH DEPTH 17».
        """
        text = "".join(ch for ch in str(mmsi or "") if ch.isdigit())
        return (text.startswith("99") or text.startswith("111")
                or text.startswith("00") or text.startswith("000"))

    def _process_static(self, event):
        self.stats["static"] += 1
        mmsi = str(event.get("mmsi") or "")
        if self.is_station_mmsi(mmsi):
            return
        # Фильтр: пропускаем явно тестовые/демонстрационные суда
        name_cand = (event.get("name") or "").upper()
        if any(x in name_cand for x in ["TEST", "DEMO", "EXAMPLE", "SAMPLE"]) or mmsi in LEGACY_DEMO_MMSI:
            return
        before = self.store.vessel(mmsi)
        # Дальние районы (Средиземное море) присылают тысячи чужих судов:
        # сохраняем только те, у которых в Destination наш порт
        lat, lon = event.get("lat"), event.get("lon")
        if (before is None and lat is not None and lon is not None
                and not self._within_area(lat, lon)
                and not self.destination_is_ours(event.get("destination"))):
            return
        # в базу попадают только суда, связанные с нашими портами; но статика
        # приходит без координат, и у судна, уже записанного по позиции,
        # близость к порту здесь не проверить — его не отбрасываем и не удаляем
        if before is None and not self._vessel_related(
                mmsi, event.get("lat"), event.get("lon"), None,
                destination=event.get("destination"), area=True):
            return
        code = event.get("type_code")
        when = event.get("at") or datetime.now()
        source = str(event.get("source") or "")
        incoming = {
            "name": event.get("name") or None,
            "imo": event.get("imo") or None,
            "callsign": event.get("callsign") or None,
            "type_code": code,
            "type_label": ais_feed.type_label(code) if code is not None else None,
            "destination": event.get("destination") or None,
            "draft": event.get("draft"),
            "length_m": event.get("length_m"),
            "beam_m": event.get("beam_m"),
            "eta_declared": event.get("eta_declared") or None,
        }
        # каждое поле хранится со своим временем и источником: имя может быть
        # свежим в AIS, а осадка и размеры — только в карточке Ship Radar 24
        for field, value in incoming.items():
            cleaned = valid_static_field(field, value)
            if cleaned is not None:
                self.store.save_field(mmsi, field, cleaned, when, source)
        # в строку судна идёт самое свежее значение каждого поля, а не то,
        # что пришло последним
        self.store.upsert_static(mmsi, **self.merged_static(mmsi))
        self.store.set_tracked(mmsi, True)
        after = self.store.vessel(mmsi)
        if after and before is not None:
            # капитан правит Destination на ходу: пишем в журнал, чтобы было
            # видно, почему в карточке был один порт, а стал другой
            old_dest = str(before.get("destination") or "").strip()
            new_dest = str(after.get("destination") or "").strip()
            if old_dest and new_dest and old_dest.upper() != new_dest.upper():
                self.log(f"Назначение {after.get('name') or mmsi}: {old_dest} → {new_dest}.")
        if event.get("destination"):
            # сторож смотрит на то, что пришло в AIS, а не на слитое поле в
            # базе: там может остаться более раннее значение из другого канала
            self._watch_vessel(mmsi, None, None,
                               valid_static_field("destination",
                                                  event.get("destination")))
        if after and (before is None or before.get("name") != after.get("name")):
            self.log(f"Новое судно: {after.get('name') or mmsi} "
                     f"({after.get('type_label') or 'тип неизвестен'}), "
                     f"флаг: {flags.flag_text(mmsi)}, "
                     f"назначение: {after.get('destination') or '—'}.")

    def _process_position(self, event):
        self.stats["events"] += 1
        self.stats["last_event"] = event.get("at") or datetime.now()
        mmsi = event["mmsi"]
        if self.is_station_mmsi(mmsi):
            self.stats["skipped"] = self.stats.get("skipped", 0) + 1
            return
        lat, lon = event["lat"], event["lon"]

        port = geo.port_at(lat, lon, self.config.get("ports") or [])
        port_name = port["name"] if port else None
        vessel = self.store.vessel(mmsi)
        # Снимок приходит и из дальних районов (Средиземное море), где
        # тысячи чужих судов. Своё там — только судно с нашим портом
        # в Destination; остальное не трогаем, чтобы не грузить базу.
        if not port and not self._within_area(lat, lon):
            ours = (self.destination_is_ours(event.get("destination"))
                    or self.destination_is_ours((vessel or {}).get("destination")))
            if not ours:
                if vessel is not None and not self._history_related(mmsi):
                    self.store.drop_vessel(mmsi)
                self.stats["skipped"] = self.stats.get("skipped", 0) + 1
                return
        if not self._vessel_related(mmsi, lat, lon, vessel, area=True,
                                    destination=event.get("destination")):
            # чужое судно: в базу не пишем, а ранее записанное — убираем,
            # но позицию сохраняем в трафик района для вкладки «В море»
            if vessel is not None:
                self.store.drop_vessel(mmsi)
            self._record_sea_traffic(mmsi, event, lat, lon, vessel)
            self.stats["skipped"] = self.stats.get("skipped", 0) + 1
            return
        if not vessel or vessel.get("tracked") != 1:
            self.store.set_tracked(mmsi, True)
        moment = event.get("at") or datetime.now()
        source = event.get("source") or "aisstream"
        # служебные значения AIS (102.3 узла, COG -1, heading 511) — это
        # «не передано», а не данные: в карточке они выглядели как курс -1°
        sog, cog, heading = clean_motion(event.get("sog"), event.get("cog"),
                                         event.get("heading"))
        event["sog"], event["cog"], event["heading"] = sog, cog, heading
        stored_at = parse_iso((vessel or {}).get("position_at"))
        allowed = self._position_allowed(mmsi, lat, lon, moment, source)
        if allowed and (stored_at is None or moment >= stored_at):
            # источник, который отвечает медленнее, не должен сдвигать судно
            # назад: точку пишем, только если она не старше уже известной
            self.store.upsert_position(
                mmsi, lat, lon, sog, cog, heading, port_name, moment)
        # позиция каждого источника пишется отдельно: так видно, совпадают
        # ли AISStream, снимок и прямой запрос, а не «одна точка на всех»
        self.store.save_source_position(
            mmsi, source, lat, lon, sog, cog, event.get("at"))
        self._log_source_conflict(mmsi, lat, lon)

        if event.get("name"):
            existing = self.store.vessel(mmsi)
            name = valid_static_field("name", event.get("name"))
            if name and existing and not existing.get("name"):
                self.store.save_field(mmsi, "name", name, moment, source)
                self.store.upsert_static(mmsi, **self.merged_static(mmsi))
        # снимок отдаёт назначение вместе с позицией: без него далёкое судно
        # в базе есть, но в списках не считается «идущим в наш порт»
        if event.get("destination") and not (vessel or {}).get("destination"):
            destination = valid_static_field("destination", event.get("destination"))
            if destination:
                self.store.save_field(mmsi, "destination", destination, moment, source)
                self.store.upsert_static(mmsi, **self.merged_static(mmsi))

        if not allowed:
            # точка-скачок не идёт ни в трек, ни в геозоны: иначе судно
            # «входило» в порт и выходило из него за одну секунду
            self.stats["skipped"] = self.stats.get("skipped", 0) + 1
            return
        if stored_at is not None and moment < stored_at:
            # источник опоздал: точка старая, значит не может ни двигать трек,
            # ни открывать/закрывать стоянку задним числом
            self.stats["skipped"] = self.stats.get("skipped", 0) + 1
            return

        last_stored = self._last_stored.get(mmsi)
        interval = float(self.config.get("position_interval_seconds") or 15)
        now_mono = time.monotonic()
        # Трек пишется часто только для идущих судов: точка нужна, чтобы считать
        # ход по расстоянию. Стоящее судно даёт точку раз в 5 минут — иначе
        # снимок раз в минуту раздувает базу миллионами одинаковых строк.
        due = True
        if last_stored is not None:
            moments, last_lat, last_lon = last_stored
            try:
                moved_km = geo.haversine_km(float(last_lat), float(last_lon),
                                            float(lat), float(lon))
            except (TypeError, ValueError):
                moved_km = 1.0
            age = now_mono - moments
            due = (age >= interval and moved_km >= 0.15) or age >= 300.0
        if due:
            self._last_stored[mmsi] = (now_mono, lat, lon)
            self.store.add_position(mmsi, lat, lon, event.get("sog"), event.get("cog"),
                                    event.get("at"))
            self.stats["positions"] += 1

        self._track_geofence(mmsi, port_name, lat, lon, event.get("at"))
        self._watch_vessel(mmsi, lat, lon, event.get("destination"))
        self._maybe_alert(mmsi)

    def _record_sea_traffic(self, mmsi, event, lat, lon, vessel=None):
        """Копит чужой трафик района для вкладки «В море».

        Пишем не чаще раза в 10 минут на судно: снимок приходит сотнями судов,
        иначе база переписывалась бы на каждое сообщение. Дальние районы
        (Средиземное море) нужны только для наших судов, поэтому чужой трафик
        за пределами `area_radius_km` не записываем — иначе база распухает.
        """
        ports = self.config.get("ports") or []
        if ports:
            radius = self.area_radius_km()
            if radius > 0:
                nearest = None
                for port in ports:
                    try:
                        km = geo.haversine_km(lat, lon, float(port["lat"]),
                                              float(port["lon"]))
                    except (KeyError, TypeError, ValueError):
                        continue
                    if nearest is None or km < nearest:
                        nearest = km
                if nearest is not None and nearest > radius:
                    return
        cache = getattr(self, "_sea_written", None)
        if cache is None:
            cache = self._sea_written = {}
        now = time.monotonic()
        last = cache.get(mmsi)
        if last is not None and now - last < 600:
            return
        if len(cache) > 20000:
            cache.clear()
        cache[mmsi] = now
        when = event.get("at") or datetime.now()
        try:
            stamp = when.isoformat(timespec="seconds")
        except AttributeError:
            stamp = datetime.now().isoformat(timespec="seconds")
        vessel = vessel or {}
        try:
            self.store.save_sea_traffic([{
                "mmsi": mmsi,
                "name": event.get("name") or vessel.get("name"),
                "type_label": event.get("type_label") or vessel.get("type_label"),
                "destination": vessel.get("destination"),
                "sog": event.get("sog"),
                "cog": event.get("cog"),
                "lat": lat, "lon": lon,
                "updated_at": stamp,
            }])
        except Exception as error:
            self.log(f"Трафик района: запись не удалась ({net.brief_error(error)})")

    def _track_geofence(self, mmsi, port_name, lat, lon, when):
        visit = self.store.open_visit(mmsi)
        vessel = self.store.vessel(mmsi)
        name = (vessel or {}).get("name") or mmsi
        draft = (vessel or {}).get("draft")
        kind, _ = cargo.cargo_kind((vessel or {}).get("type_code"))
        if port_name:
            if not visit or visit["port"] != port_name:
                self.store.start_visit(mmsi, port_name, lat, lon, when,
                                       draft=draft, cargo_kind=kind, source="live")
                self.log(f"{name}: вход в порт {port_name}."
                         + (f" Осадка {draft:g} м — груз: {kind}." if draft and kind else ""))
        elif visit:
            entered = parse_iso(visit.get("entered_at"))
            if entered is not None and when < entered:
                # уход раньше входа невозможен: это запоздавшая точка
                return
            if self.store.close_visit(mmsi, when, draft_out=draft):
                self.log(f"{name}: вышел из порта {visit['port']}.")

    # ------------------------------------------------------------- фильтр
    def evaluate(self, mmsi: str):
        """Возвращает цель, если судно проходит фильтр, иначе None."""
        config = self.config
        vessel = self.store.vessel(mmsi)
        if not vessel:
            return None
        if not ais_feed.is_tanker_code(vessel.get("type_code")):
            return None
        destination = vessel.get("destination") or ""
        dest_hit = matched_port(destination, config.get("filter_destinations"))
        if not dest_hit:
            return None

        departure = self.store.last_departure(mmsi, config.get("trip_window_hours") or 96)
        if not departure:
            return None
        if not port_matches(departure["port"], config.get("filter_origins")):
            return None

        sog = vessel.get("sog") or 0
        if sog < float(config.get("min_speed_knots") or 0):
            return None

        # если судно опять стоит в порту отправления или уже пришло в порт назначения,
        # это не «цель в движении»
        current_port = vessel.get("port")
        if current_port:
            if port_matches(current_port, [departure["port"]]):
                return None
            if port_matches(current_port, config.get("filter_destinations")):
                return None

        country, iso2, emoji = flags.flag_for_mmsi(mmsi)
        distance_km = None
        eta_calc = None
        eta_hours = None
        port = geo.port_by_name(dest_hit, config.get("ports") or [])
        if port and sog:
            try:
                distance_km = geo.haversine_km(float(vessel.get("lat")), float(vessel.get("lon")),
                                               float(port["lat"]), float(port["lon"]))
            except (TypeError, ValueError, KeyError):
                distance_km = None
            if distance_km is not None and sog > 0:
                eta_hours = distance_km / (float(sog) * 1.852)
                eta_calc = datetime.now() + timedelta(hours=eta_hours)

        return {
            "mmsi": mmsi,
            "name": vessel.get("name") or mmsi,
            "imo": vessel.get("imo") or "",
            "country": country,
            "flag_iso": iso2,
            "flag_emoji": emoji,
            "eta_declared": vessel.get("eta_declared"),
            "eta_calc": eta_calc,
            "eta_hours": eta_hours,
            "distance_km": distance_km,
            "type_label": vessel.get("type_label") or "танкер",
            "origin": departure["port"],
            "departed_at": departure["left_at"],
            "destination": destination,
            "destination_port": dest_hit,
            "sog": sog,
            "draft": vessel.get("draft"),
            "lat": vessel.get("lat"),
            "lon": vessel.get("lon"),
            "updated_at": vessel.get("updated_at"),
            "position_at": vessel.get("position_at"),
            "key": f"{mmsi}|{departure['port']}|{dest_hit}",
        }

    def stops_anywhere(self, mmsi, radius_km=0.3, min_minutes=30):
        """Стоянки судна в любом месте по треку — даже вне наших портов.

        Опорой считается первая точка серии: пока судно не отошло от неё
        дальше `radius_km`, серия продолжается. Серия засчитывается стоянкой,
        если длится не меньше `min_minutes`. Скорость не используется: у части
        судов AIS не отдаёт SOG, а смещение по координатам есть всегда.
        """
        try:
            days = max(float(self.config.get("history_days") or 7), 30.0)
        except (TypeError, ValueError):
            days = 30.0
        try:
            points = self.store.track(mmsi, days * 24.0)
        except Exception:
            return []
        stops, run, anchor = [], [], None
        for point in points:
            try:
                lat, lon = float(point["lat"]), float(point["lon"])
            except (KeyError, TypeError, ValueError):
                continue
            moment = parse_iso(point.get("ts"))
            if anchor is not None and geo.haversine_km(anchor[0], anchor[1], lat, lon) > radius_km:
                self._add_stop(stops, run, min_minutes)
                run = []
            if not run:
                anchor = (lat, lon)
            run.append((lat, lon, moment))
        self._add_stop(stops, run, min_minutes)
        return stops

    @staticmethod
    def _add_stop(stops, run, min_minutes):
        if len(run) < 2:
            return
        first, last = run[0][2], run[-1][2]
        if not first or not last or (last - first).total_seconds() < min_minutes * 60:
            return
        stops.append({"lat": sum(item[0] for item in run) / len(run),
                      "lon": sum(item[1] for item in run) / len(run),
                      "started": first, "ended": last, "points": len(run)})

    def ensure_quays(self, force=False):
        """Скачивает причалы, краны и верфи вокруг наших портов в базу.

        Выполняется в фоне при запуске: один запрос на порт, результат лежит в
        `quay_places`, поэтому карточка открывается без интернета. Если OSM
        недоступен, участок просто остаётся нескачанным — карточка покажет
        координаты стоянки без названия причала.
        """
        for port in self.config.get("ports") or []:
            try:
                lat, lon = float(port["lat"]), float(port["lon"])
            except (KeyError, TypeError, ValueError):
                continue
            area = f"{lat:.3f},{lon:.3f}"
            if not force and self.store.quay_area_cached(area):
                continue
            try:
                items = places.fetch_quays(lat - 0.12, lon - 0.15,
                                           lat + 0.12, lon + 0.15)
            except Exception as error:
                self.log(f"Причалы {port.get('name')}: {net.brief_error(error)}")
                continue
            if not items:
                continue
            try:
                saved = self.store.save_quay_places(area, items)
            except Exception as error:
                self.log(f"Причалы {port.get('name')}: {net.brief_error(error)}")
                continue
            self.log(f"Причалы {port.get('name')}: сохранено {saved} объектов OSM")

    def berth_place(self, lat, lon):
        """Ближайший причал/кран/верфь к точке стоянки — из скачанного кэша."""
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            return None
        try:
            items = self.store.quay_places(lat - 0.02, lon - 0.03,
                                           lat + 0.02, lon + 0.03)
        except Exception:
            return None
        return places.nearest(items, lat, lon, km=0.8)

    def place_text(self, place):
        """Строка про причал для карточки."""
        return places.describe(place)

    def _fresh_sources(self, mmsi, hours=6.0):
        """Последние точки источников, которым можно верить сейчас.

        Сравнивать свежую позицию с записью суточной давности бессмысленно:
        судно за это время прошло сотни километров, и в журнал попадали
        ложные «источники расходятся».
        """
        try:
            rows = self.store.source_positions(mmsi)
        except Exception:
            return []
        limit = datetime.now() - timedelta(hours=hours)
        fresh = []
        for row in rows:
            try:
                moment = parse_iso(row.get("ts"))
            except (TypeError, ValueError):
                continue
            if moment is None or moment >= limit:
                fresh.append(row)
        if len(fresh) < 2:
            return fresh
        # Сравнивать точки можно только рядом по времени: идущее судно за час
        # уходит на 20 км, и «расхождение» было бы его же ходом. Оставляем
        # записи не старше получаса от самой свежей.
        newest = None
        for row in fresh:
            try:
                moment = parse_iso(row.get("ts"))
            except (TypeError, ValueError):
                continue
            if moment is not None and (newest is None or moment > newest):
                newest = moment
        if newest is not None:
            near = newest - timedelta(minutes=30)
            fresh = [row for row in fresh
                     if (parse_iso(row.get("ts")) or newest) >= near]
        return fresh

    def _log_source_conflict(self, mmsi, lat, lon, threshold_km=5.0, quiet_minutes=60):
        """Пишет в журнал, если источники разошлись сильнее порога.

        Молча выбирать «самый свежий» нельзя: при ошибке в источнике судно
        уезжает на десятки километров, и это должно быть видно в журнале.
        """
        rows = self._fresh_sources(mmsi)
        if len(rows) < 2:
            return
        worst = 0.0
        for row in rows[:4]:
            try:
                km = geo.haversine_km(float(lat), float(lon),
                                      float(row["lat"]), float(row["lon"]))
            except (KeyError, TypeError, ValueError):
                continue
            worst = max(worst, km)
        if worst < threshold_km:
            return
        now_mono = time.monotonic()
        last = self._source_conflict.get(mmsi, 0.0)
        if now_mono - last < quiet_minutes * 60:
            return
        self._source_conflict[mmsi] = now_mono
        name = (self.store.vessel(mmsi) or {}).get("name") or mmsi
        self.log(f"Источники расходятся: {name} — до {worst:.1f} км "
                 f"между {len(rows[:4])} источниками.")

    # Поля паспорта, для которых ведётся послойная свежесть.
    STATIC_FIELDS = ("name", "imo", "callsign", "type_code", "type_label",
                     "destination", "draft", "length_m", "beam_m", "eta_declared")
    # Числовые поля: из базы они приходят строкой, обратно нужны числами.
    NUMERIC_FIELDS = ("type_code", "draft", "length_m", "beam_m")

    def merged_static(self, mmsi) -> dict:
        """Самое свежее значение каждого поля паспорта — из любого источника."""
        try:
            fields = self.store.fields(mmsi)
        except Exception:
            return {}
        result = {}
        for field, record in fields.items():
            if field not in self.STATIC_FIELDS:
                continue
            value = record.get("value")
            cleaned = valid_static_field(field, value)
            if cleaned is None:
                continue
            value = cleaned
            if field in self.NUMERIC_FIELDS:
                try:
                    value = float(value)
                    value = int(value) if field == "type_code" else value
                except (TypeError, ValueError):
                    continue
            result[field] = value
        return result

    def field_sources_text(self, mmsi, max_groups=3) -> str:
        """«Имя, тип — AISStream 10:12; осадка — карточка 09:09» для карточки.

        Показывает, откуда взялось каждое поле: видно, что паспорт собран из
        нескольких источников, а не из одного случайного.
        """
        try:
            fields = self.store.fields(mmsi)
        except Exception:
            return ""
        if not fields:
            return ""
        names = {"name": "имя", "imo": "IMO", "callsign": "позывной",
                 "type_code": "тип", "type_label": "тип", "destination": "назначение",
                 "draft": "осадка", "length_m": "длина", "beam_m": "ширина",
                 "eta_declared": "ETA"}
        labels = {"aisstream": "AISStream", "openwaters": "Open Waters",
                  "snapshot": "снимок района", "goradar": "Goradar",
                  "mlive": "MarineTraffic.live", "srd": "карточка Ship Radar 24",
                  "marinetraffic": "MarineTraffic", "myshiptracking": "MyShipTracking",
                  "vesselfinder": "VesselFinder", "datalastic": "Datalastic"}
        groups = {}
        for field, record in fields.items():
            if field not in names:
                continue
            source = str(record.get("source") or "AIS")
            stamp = str(record.get("ts") or "")[:16]
            item = groups.setdefault(source, {"ts": stamp, "fields": []})
            item["ts"] = max(item["ts"], stamp)
            item["fields"].append(names[field])
        if len(groups) < 2:
            return ""
        parts = []
        ordered = sorted(groups.items(), key=lambda pair: pair[1]["ts"], reverse=True)
        for source, info in ordered[:max_groups]:
            label = labels.get(source, source)
            stamp = info.get("ts") or ""
            when = stamp[11:16] if len(stamp) >= 16 else ""
            parts.append(f"{', '.join(info['fields'][:4])} — {label}"
                         + (f" {when}" if when else ""))
        return "Поля паспорта: " + "; ".join(parts)

    def sources_text(self, mmsi, max_rows=4):
        """Сверка источников по судну: кто что прислал и насколько расходится.

        Возвращает строку для карточки или пустую строку, если источник один:
        незачем писать «сверено», когда сверять нечего.
        """
        rows = self._fresh_sources(mmsi)[:max_rows]
        if len(rows) < 2:
            return ""
        names = {"aisstream": "AISStream", "openwaters": "Open Waters",
                 "snapshot": "снимок района", "vesselfinder": "VesselFinder",
                 "myshiptracking": "MyShipTracking"}
        parts = []
        worst = 0.0
        base = rows[0]
        for row in rows:
            label = names.get(str(row.get("source")), str(row.get("source")))
            try:
                km = geo.haversine_km(float(base["lat"]), float(base["lon"]),
                                      float(row["lat"]), float(row["lon"]))
            except (KeyError, TypeError, ValueError):
                km = 0.0
            worst = max(worst, km)
            stamp = str(row.get("ts") or "")[11:16]
            parts.append(f"{label} {stamp} ({float(row['lat']):.4f}, "
                         f"{float(row['lon']):.4f})")
        text = "Сверка источников: " + "; ".join(parts)
        if worst * 1000 >= 200:
            text += f" — ⚠ расхождение {worst:.1f} км"
        else:
            text += f" — расхождение {worst * 1000:.0f} м"
        return text

    def berth_info(self, mmsi):
        """Всё о стоянках судна для карточки: частый причал и последняя стоянка.

        Возвращает {berth, last_stop, since, points}. `berth` — причал у наших
        портов (или None), `last_stop` — последняя стоянка в любом месте, если
        заходов к нам в истории нет: так по судну, которое ещё только идёт к
        нам, видно хотя бы, где оно стояло в последний раз.
        """
        berth = self.usual_berth(mmsi)
        try:
            days = max(float(self.config.get("history_days") or 7), 30.0)
        except (TypeError, ValueError):
            days = 30.0
        try:
            track = self.store.track(mmsi, days * 24.0)
        except Exception:
            track = []
        since = track[0].get("ts") if track else None
        last_stop = None
        if not berth:
            stops = self.stops_anywhere(mmsi)
            if stops:
                stop = stops[-1]
                nearest = None
                for port in self.config.get("ports") or []:
                    try:
                        km = geo.haversine_km(stop["lat"], stop["lon"],
                                              float(port["lat"]), float(port["lon"]))
                    except (KeyError, TypeError, ValueError):
                        continue
                    if nearest is None or km < nearest[1]:
                        nearest = (port.get("name"), km)
                last_stop = dict(stop, port=nearest[0] if nearest else None,
                                 km=nearest[1] if nearest else None)
        return {"berth": berth, "last_stop": last_stop,
                "since": since, "points": len(track)}

    def usual_berth(self, mmsi, cluster_km=0.4):
        """Частый причал: сначала по записанным визитам, потом по своему треку."""
        berth = self._berth_from_visits(mmsi, cluster_km)
        if berth:
            return berth
        return self._berth_from_track(mmsi, cluster_km)

    def _berth_from_track(self, mmsi, cluster_km=0.4, port_km=6.0):
        """Причал по собственным позициям судна, когда визитов в базе нет.

        Стоянкой считается серия точек с ходом не больше 0,5 уз не дальше
        `port_km` от нашего порта; серия прерывается, если судно прошло
        больше 0,5 уз или в AIS был пропуск больше получаса. Стоянки ближе
        `cluster_km` считаются одним причалом.
        """
        try:
            days = float(self.config.get("history_days") or 7)
        except (TypeError, ValueError):
            days = 7.0
        # берём всю накопленную историю (но не больше месяца): стоянки бывают
        # редко, и недельного окна часто не хватает, чтобы причал нашёлся
        days = max(days, 30.0)
        try:
            points = self.store.track(mmsi, days * 24.0)
        except Exception:
            return None
        ports = self.config.get("ports") or []
        stops, current, previous = [], [], None
        for point in points:
            try:
                sog = float(point.get("sog") or 0)
                lat, lon = float(point["lat"]), float(point["lon"])
            except (KeyError, TypeError, ValueError):
                continue
            if sog > 0.5:
                current, previous = [], None
                continue
            near = None
            for port in ports:
                try:
                    km = geo.haversine_km(lat, lon, float(port["lat"]), float(port["lon"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if km <= port_km and (near is None or km < near[0]):
                    near = (km, port)
            if not near:
                current, previous = [], None
                continue
            moment = parse_iso(point.get("ts"))
            if not current or (previous and moment and
                               (moment - previous).total_seconds() > 1800):
                current = []
                stops.append(current)
            current.append((lat, lon, near[1]))
            previous = moment
        clusters = []
        for stop in stops:
            if not stop:
                continue
            lat = sum(item[0] for item in stop) / len(stop)
            lon = sum(item[1] for item in stop) / len(stop)
            port = stop[0][2]
            for cluster in clusters:
                if geo.haversine_km(lat, lon, cluster["lat"], cluster["lon"]) <= cluster_km:
                    n = cluster["n"] + 1
                    cluster["lat"] = (cluster["lat"] * cluster["n"] + lat) / n
                    cluster["lon"] = (cluster["lon"] * cluster["n"] + lon) / n
                    cluster["n"] = n
                    cluster["points"].append((lat, lon))
                    break
            else:
                clusters.append({"port": port.get("name"), "lat": lat, "lon": lon,
                                 "n": 1, "points": [(lat, lon)]})
        if not clusters:
            return None
        best = max(clusters, key=lambda cluster: cluster["n"])
        spread = max((geo.haversine_km(best["lat"], best["lon"], lat, lon) * 1000.0
                      for lat, lon in best["points"]), default=0.0)
        return {"port": best["port"], "lat": best["lat"], "lon": best["lon"],
                "visits": best["n"], "spread_m": spread, "source": "трек"}

    def _berth_from_visits(self, mmsi, cluster_km=0.4):
        """Причал, где судно стояло чаще всего — с его координатами.

        По каждому визиту берутся свои позиции за время стоянки (ход не больше
        0.5 уз), считается их центр; центры ближе `cluster_km` объединяются
        в один причал. Возвращается причал с наибольшим числом стоянок:
        {port, lat, lon, visits, spread_m}. Это координаты стоянки, а не
        центра порта: у Измаила причалы разнесены на километры.
        """
        try:
            visits = self.store.visits(60, mmsi=mmsi)
        except Exception:
            return None
        clusters = []
        for visit in visits:
            started = visit.get("entered_at")
            if not started:
                continue
            left = visit.get("left_at") or "9999-12-31T00:00:00"
            try:
                points = self.store.positions_between(mmsi, started, left)
            except Exception:
                points = []
            still = []
            for point in points:
                try:
                    sog = float(point.get("sog") or 0)
                except (TypeError, ValueError):
                    sog = 0.0
                if sog <= 0.5 and point.get("lat") is not None and point.get("lon") is not None:
                    still.append(point)
            if not still:
                # стоянка из истории трека: своих точек нет, берём место визита
                if visit.get("lat") is None or visit.get("lon") is None:
                    continue
                still = [{"lat": visit["lat"], "lon": visit["lon"]}]
            lat = sum(float(p["lat"]) for p in still) / len(still)
            lon = sum(float(p["lon"]) for p in still) / len(still)
            for cluster in clusters:
                if geo.haversine_km(lat, lon, cluster["lat"], cluster["lon"]) <= cluster_km:
                    n = cluster["n"] + 1
                    cluster["lat"] = (cluster["lat"] * cluster["n"] + lat) / n
                    cluster["lon"] = (cluster["lon"] * cluster["n"] + lon) / n
                    cluster["n"] = n
                    cluster["points"].append((lat, lon))
                    break
            else:
                clusters.append({"port": visit.get("port"), "lat": lat, "lon": lon,
                                 "n": 1, "points": [(lat, lon)]})
        if not clusters:
            return None
        best = max(clusters, key=lambda cluster: cluster["n"])
        spread = max((geo.haversine_km(best["lat"], best["lon"], lat, lon) * 1000.0
                      for lat, lon in best["points"]), default=0.0)
        return {"port": best["port"], "lat": best["lat"], "lon": best["lon"],
                "visits": best["n"], "spread_m": spread}

    def port_by_name(self, name):
        """Наш порт из настроек по имени или подписи (для координат в карточке)."""
        wanted = str(name or "").strip().upper()
        if not wanted:
            return None
        for port in self.config.get("ports") or []:
            if (str(port.get("name") or "").upper() == wanted
                    or str(port.get("label") or "").upper() == wanted):
                return port
        return None

    def destination_port(self, vessel):
        """Порт назначения судна из AIS — любой известный порт, не только фильтр."""
        destination = (vessel or {}).get("destination") or ""
        if not destination:
            return None
        for port in self.config.get("ports") or []:
            if port_matches(destination, [port.get("name")]):
                if not port.get("label"):
                    # в настройках порт может быть сохранён без подписи
                    for default in geo.DEFAULT_PORTS:
                        if default["name"] == port.get("name"):
                            port = dict(port, label=default["label"])
                            break
                return port
        return None

    def destination_analysis(self, vessel) -> dict:
        """Куда судно идёт на самом деле: заявка, история заходов и курс.

        Заявленный Destination не всегда правдив («FOR ORDERS», чужой порт),
        поэтому он сверяется с историей порт-заходов GFW: там у каждого
        захода указан конечный порт. Если и истории нет — остаётся расчёт
        по курсу и скорости (forecast.guess_target).
        """
        vessel = vessel or {}
        mmsi = str(vessel.get("mmsi") or "")
        ports = self.config.get("ports") or []
        declared = str(vessel.get("destination") or "").strip()
        try:
            declared_port = forecast.target_port(vessel, ports)
        except Exception:
            declared_port = None
        entry = {}
        try:
            entry = portcalls.gfw_vessel(None, mmsi) or {}
        except Exception:
            entry = {}
        history = entry.get("port_visits") or {}
        moment = datetime.now()

        def plausible(item):
            """Заход с уходом раньше входа или из будущего не показываем."""
            if not isinstance(item, dict):
                return False
            if not str(item.get("port") or "").strip():
                return False
            start = parse_iso(item.get("start") or item.get("entered_at"))
            end = parse_iso(item.get("end") or item.get("left_at"))
            if start and start > moment + timedelta(hours=1):
                return False
            if start and end and end < start:
                return False
            return True

        visits = []
        for visit in history.get("visits") or []:
            if plausible(visit):
                visits.append(dict(visit, port=str(visit.get("port")).strip()))
        history_source = "GFW"
        if not visits:
            cached = self.portcalls_history(mmsi)
            visits = [dict(item, port=str(item.get("port")).strip())
                      for item in (cached.get("visits") or [])
                      if plausible(item)]
            if visits:
                history_source = "MarineTraffic.live"
        counts = {}
        for visit in visits:
            counts[visit["port"]] = counts.get(visit["port"], 0) + 1
        usual = max(counts.items(), key=lambda pair: pair[1]) if counts else None
        guess = None
        if declared_port is None:
            try:
                guess = forecast.guess_target(vessel, ports)
            except Exception:
                guess = None
            if guess and usual and (guess["port"].get("name") or "").upper() == usual[0].upper():
                # расчёт по курсу совпал с фактической историей — это сильнее
                guess = dict(guess, confirmed_by_history=True)
        return {"declared": declared, "declared_port": declared_port,
                "usual": usual, "visits": visits, "guess": guess,
                "next_port": history.get("next_port"),
                "checked": history.get("checked"),
                "history_source": history_source,
                "error": entry.get("port_visits_error") or ""}

    def voyage(self, vessel):
        """Сколько судну ещё идти до порта назначения.

        Возвращает словарь с портом, расстоянием по прямой, оставшимися часами
        и временем прибытия; None — если порт неизвестен или нет координат.
        """
        if not vessel:
            return None
        port = self.destination_port(vessel)
        if not port:
            return None
        lat, lon = vessel.get("lat"), vessel.get("lon")
        if lat is None or lon is None:
            return None
        try:
            distance = geo.haversine_km(float(lat), float(lon),
                                        float(port["lat"]), float(port["lon"]))
        except (KeyError, TypeError, ValueError):
            return None
        sog = vessel.get("sog") or 0
        hours = None
        eta = None
        if sog and float(sog) > 0.5:
            hours = distance / (float(sog) * 1.852)
            eta = datetime.now() + timedelta(hours=hours)
        in_port = bool(vessel.get("port")) and port_matches(
            vessel.get("port"), [port.get("name")])
        return {
            "port": port.get("name"),
            "port_label": port.get("label"),
            "distance_km": distance,
            "hours": hours,
            "eta": eta,
            "in_port": in_port,
        }

    def median_speed(self, minutes=30, limit=3000):
        """Средний ход судов района за последние минуты — для расчёта пути.

        Нужен, когда судно не передаёт SOG: берём медиану ходов соседей
        по тем же водам, а не «8 узлов из головы». Возвращаем (узлы, число
        судов); если данных меньше трёх — (None, 0).
        """
        moment = time.monotonic()
        hit = getattr(self, "_speed_cache", None)
        if hit and moment - hit[0] < 60.0:
            return hit[1]
        try:
            rows = self.store.vessels(limit)
        except Exception:
            return None, 0
        speeds = []
        for row in rows:
            age = position_age_hours(row)
            try:
                value = float(row.get("sog"))
            except (TypeError, ValueError):
                continue
            if age is None or age > minutes / 60.0 or not (0.5 <= value <= 40):
                continue
            speeds.append(value)
            if len(speeds) >= 300:
                break
        if len(speeds) < 3:
            result = (None, 0)
        else:
            speeds.sort()
            result = (round(speeds[len(speeds) // 2], 2), len(speeds))
        self._speed_cache = (moment, result)
        return result

    def typical_stay(self, type_label=None):
        """Медианная стоянка: сначала по типу судна, потом по всем портам.

        Нужна там, где у судна и у порта ещё нет своей истории. Считается
        по нашим же завершённым визитам — это расчёт по фактам, а не цифра
        с потолка.
        """
        moment = time.monotonic()
        hit = getattr(self, "_stay_cache", None)
        if hit and moment - hit[0] < 900.0:
            table = hit[1]
        else:
            table = {}
            try:
                rows = self.store.stays_by_type()
            except Exception:
                rows = []
            for row in rows:
                started = parse_iso(row.get("entered_at"))
                ended = parse_iso(row.get("left_at"))
                if not started or not ended or ended <= started:
                    continue
                hours = (ended - started).total_seconds() / 3600.0
                if not 0.2 <= hours <= 24 * 14:
                    continue
                label = str(row.get("type_label") or "").strip() or "все"
                table.setdefault(label, []).append(hours)
                table.setdefault("все", []).append(hours)
            self._stay_cache = (moment, table)
        if not table:
            return forecast.DEFAULT_STAY_HOURS, 0, "норматив"
        label = str(type_label or "").strip()
        lengths = table.get(label) or []
        if len(lengths) >= 3:
            scope = "тип"
        else:
            lengths, scope = table.get("все") or [], "все порты"
        if not lengths:
            return forecast.DEFAULT_STAY_HOURS, 0, "норматив"
        lengths = sorted(lengths)
        return lengths[len(lengths) // 2], len(lengths), scope

    def port_stay(self, vessel, port=None):
        """Сколько судно стоит (и будет стоять) в своём порту назначения.

        Время стоянки AIS не передаёт, поэтому считаем по своим наблюдениям:
        сколько уже стоит (открытый визит) и сколько обычно стоит — сначала
        по истории этого судна, а если её нет — по истории всех судов в порту.
        Порт можно передать явно: у стоящего в порту судна Destination часто
        пустой, и без подсказки стоянка не считается.
        """
        if not vessel:
            return None
        port = port or self.destination_port(vessel)
        if not port:
            return None
        port_name = port.get("name")
        if not port_name:
            return None
        now = datetime.now()

        current_hours = None
        visit = self.store.open_visit(vessel["mmsi"])
        if visit and visit.get("port") == port_name:
            entered = parse_iso(visit.get("entered_at"))
            if entered:
                current_hours = max(0.0, (now - entered).total_seconds() / 3600)

        def average(rows):
            lengths = []
            for row in rows:
                started = parse_iso(row.get("entered_at"))
                ended = parse_iso(row.get("left_at"))
                if started and ended and ended > started:
                    lengths.append((ended - started).total_seconds() / 3600)
            if not lengths:
                return None, 0
            return sum(lengths) / len(lengths), len(lengths)

        own_average, own_count = average(
            self.store.ended_visits(port_name, mmsi=vessel["mmsi"]))
        port_average, port_count = average(self.store.ended_visits(port_name))
        if own_count:
            typical, visits, scope = own_average, own_count, "судно"
        elif port_count:
            typical, visits, scope = port_average, port_count, "порт"
        else:
            # ни у судна, ни у порта нет своей истории — считаем по судам
            # того же типа во всех наших портах, а если и их нет — по всем
            typical, visits, scope = self.typical_stay(vessel.get("type_label"))

        remaining = None
        if current_hours is not None and typical:
            remaining = max(0.0, typical - current_hours)

        return {
            "port": port_name,
            "port_label": port.get("label"),
            "current_hours": current_hours,
            "typical_hours": typical,
            "visits": visits,
            "scope": scope,
            "remaining_hours": remaining,
        }

    def pilot_wait(self, port, hours_before=12.0) -> dict:
        """Сколько суда обычно ждут лоцмана у этого порта — по нашим визитам.

        AIS не передаёт ни лоцманское время, ни очередь на причал, поэтому
        оцениваем косвенно: берём визиты порта за хранимую историю, смотрим
        трек за `hours_before` часов до входа в геозону и измеряем последний
        отрезок с ходом меньше 1.5 уз в пределах 25 км от порта — именно так
        суда стоят на рейде в ожидании лоцмана. Возвращаем медиану и число
        наблюдений; если наблюдений мало — hours=None, без выдумок.
        """
        if isinstance(port, dict):
            name = port.get("name")
        else:
            name = port
        if not name:
            return None
        cache = getattr(self, "_pilot_cache", None)
        if cache is None:
            cache = self._pilot_cache = {}
        moment = time.monotonic()
        hit = cache.get(name)
        if hit and moment - hit[0] < 600.0:
            return hit[1]

        try:
            port = port if isinstance(port, dict) else geo.port_by_name(
                name, self.config.get("ports") or [])
            lat, lon = float(port["lat"]), float(port["lon"])
        except (KeyError, TypeError, ValueError):
            return None
        try:
            window_days = int(self.config.get("history_days") or 7)
        except (TypeError, ValueError):
            window_days = 7

        samples = self._pilot_samples(name, lat, lon, window_days, hours_before)
        scope = name
        if len(samples) < 2:
            # у порта своих наблюдений мало — считаем по всем портам сразу:
            # ожидание лоцмана в Дунае и в Одессе устроено одинаково, и это
            # подтверждённый расчёт по сотням своих визитов, а не догадка
            shared = self._pilot_samples_all(window_days, hours_before)
            if len(shared) >= 2:
                samples, scope = shared, "все порты"

        samples.sort()
        if len(samples) >= 2:
            result = {"port": name, "hours": round(samples[len(samples) // 2], 2),
                      "samples": len(samples), "window_days": window_days,
                      "scope": scope,
                      "min_hours": round(samples[0], 2),
                      "max_hours": round(samples[-1], 2)}
        else:
            result = {"port": name, "hours": None, "samples": len(samples),
                      "window_days": window_days, "scope": scope}
        cache[name] = (moment, result)
        return result

    def _pilot_samples(self, name, lat, lon, window_days, hours_before=12.0) -> list:
        """Часы ожидания лоцмана у одного порта — по его визитам."""
        cutoff = datetime.now() - timedelta(days=window_days)
        try:
            visits = self.store.visits(600, port=name)
        except Exception:
            visits = []
        samples = []
        for visit in visits:
            entered = parse_iso(visit.get("entered_at"))
            if not entered or entered < cutoff:
                continue
            try:
                points = self.store.track_between(
                    str(visit.get("mmsi")), entered - timedelta(hours=hours_before), entered)
            except Exception:
                continue
            wait_start = None
            for point in reversed(points):
                try:
                    near = geo.haversine_km(float(point["lat"]), float(point["lon"]),
                                            lat, lon) <= 25.0
                    speed = float(point.get("sog") or 0)
                except (TypeError, ValueError, KeyError):
                    break
                if near and speed < 1.5:
                    wait_start = parse_iso(point.get("ts"))
                    continue
                break
            if not wait_start:
                continue
            hours = (entered - wait_start).total_seconds() / 3600.0
            if 0.1 <= hours <= 24.0:
                samples.append(hours)
            if len(samples) >= 40:
                break
        return samples

    def _pilot_samples_all(self, window_days, hours_before=12.0) -> list:
        """Те же наблюдения, но по всем нашим портам — запасной расчёт."""
        cache = getattr(self, "_pilot_shared", None)
        moment = time.monotonic()
        if (cache and moment - cache[0] < 900.0
                and cache[1].get("window") == window_days):
            return cache[1]["samples"]
        samples = []
        for port in self.config.get("ports") or []:
            try:
                samples += self._pilot_samples(str(port["name"]), float(port["lat"]),
                                               float(port["lon"]), window_days,
                                               hours_before)
            except (KeyError, TypeError, ValueError):
                continue
        samples.sort()
        self._pilot_shared = (moment, {"window": window_days, "samples": samples})
        return samples

    def history_stays(self, mmsi) -> list:
        """Стоянки в наших портах из всех доступных источников за прошлое.

        1) трек Open Waters — последние сутки, бесплатно и без ключа;
        2) наши собственные позиции — сколько дней хранится история;
        побеждает более полный вариант, дубликаты склеиваются по входу в порт.
        """
        ports = self.config.get("ports") or []
        stays = []
        try:
            points = ais_feed.fetch_track(mmsi)
            stays = ais_feed.stays_from_track(points, ports)
        except Exception:
            stays = []
        known = {(stay["port"], stay["entered_at"].isoformat(timespec="minutes"))
                 for stay in stays}
        for stay in self.local_stays(mmsi):
            key = (stay["port"], stay["entered_at"].isoformat(timespec="minutes"))
            if key in known:
                continue
            stays.append(stay)
            known.add(key)
        stays.sort(key=lambda stay: stay["entered_at"])
        return stays

    def local_stays(self, mmsi) -> list:
        """Стоянки по нашим позициям: работает дольше, чем суточный трек.

        Позиции пишутся каждые `position_interval_seconds`, поэтому по ним
        видно вход и выход из геозоны даже за несколько дней назад.
        """
        hours = float(self.config.get("history_days") or 7) * 24
        points = []
        for row in self.store.track(mmsi, hours):
            moment = parse_iso(row.get("ts"))
            if moment is None or row.get("lat") is None or row.get("lon") is None:
                continue
            points.append({"lat": row["lat"], "lon": row["lon"], "at": moment})
        return ais_feed.stays_from_track(points, self.config.get("ports") or [])

    def port_bbox(self, margin=0.25):
        """Прямоугольник вокруг всех портов: выборка точек трека из базы."""
        ports = self.config.get("ports") or []
        lats = [float(port["lat"]) for port in ports if port.get("lat") is not None]
        lons = [float(port["lon"]) for port in ports if port.get("lon") is not None]
        if not lats or not lons:
            return None
        return (min(lats) - margin, min(lons) - margin,
                max(lats) + margin, max(lons) + margin)

    def backfill_visits(self, days=None) -> dict:
        """Собирает стоянки в наших портах по своим позициям за последние дни.

        Так в историю попадают все суда, которые были у причала или на рейде,
        даже если программа не видела момент входа: точки остаются в базе
        `history_days` дней, а окно сборки — `visits_backfill_days` (4 дня).
        Повторный запуск ничего не дублирует: визит склеивается по времени.
        """
        try:
            span = float(self.config.get("visits_backfill_days") or 4)
        except (TypeError, ValueError):
            span = 4.0
        if days is not None:
            try:
                span = float(days)
            except (TypeError, ValueError):
                pass
        try:
            keep = float(self.config.get("history_days") or 7)
        except (TypeError, ValueError):
            keep = 7.0
        span = max(0.1, min(keep, span))
        ports = self.config.get("ports") or []
        box = self.port_bbox()
        if not ports or not box:
            return {"points": 0, "vessels": 0, "imported": 0, "days": span}
        rows = self.store.positions_bbox(*box, hours=span * 24)
        grouped = {}
        for mmsi, stamp, lat, lon in rows:
            moment = parse_iso(stamp)
            if moment is None:
                continue
            grouped.setdefault(mmsi, []).append({"lat": lat, "lon": lon, "at": moment})
        types = {}
        latest = {}
        try:
            for vessel in self.store.vessels(4000):
                key = str(vessel.get("mmsi") or "")
                types[key] = vessel.get("type_code")
                latest[key] = vessel
        except Exception:
            types = {}

        def still_in_port(mmsi):
            """Последняя позиция судна ещё внутри геозоны: оно не ушло."""
            vessel = latest.get(mmsi) or {}
            if vessel.get("lat") is None or vessel.get("lon") is None:
                return True
            return bool(geo.port_at(vessel["lat"], vessel["lon"], ports))
        try:
            opened = {str(row.get("mmsi")): row for row in self.store.open_visits()}
        except Exception:
            opened = {}
        known = {}
        try:
            for row in self.store.visits(100000):
                key = (str(row.get("mmsi")), str(row.get("port") or "").upper())
                known.setdefault(key, []).append(
                    (parse_iso(row.get("entered_at")), parse_iso(row.get("left_at"))))
        except Exception:
            known = {}

        def already_recorded(mmsi, port, start, end):
            """Стоянка уже есть в истории (или перекрывается с ней) — не дублируем."""
            moment = datetime.now()
            finish = end or moment
            for was_start, was_end in known.get((mmsi, str(port).upper()), []):
                if was_start is None:
                    continue
                if was_start <= finish and start <= (was_end or moment):
                    return True
            return False

        imported = closed = 0
        for mmsi, points in grouped.items():
            try:
                stays = ais_feed.stays_from_track(points, ports)
            except Exception:
                continue
            kind, _ = cargo.cargo_kind(types.get(mmsi))
            for stay in stays:
                current = opened.get(mmsi)
                same_port = (current is not None
                             and str(current.get("port") or "").upper()
                             == str(stay["port"]).upper())
                # «живой» визит мог остаться открытым, если программа не видела уход:
                # он и стоянка из трека — один и тот же заход, если интервалы
                # пересекаются по времени
                opened_at = parse_iso(current.get("entered_at")) if same_port else None
                overlaps = bool(opened_at and (stay.get("left_at") is None
                                               or stay["left_at"] >= opened_at))
                if overlaps:
                    # закрываем только если судно действительно вышло из геозоны:
                    # иначе это разрыв в данных, а не уход из порта
                    if (stay.get("left_at") and not still_in_port(mmsi)
                            and self.store.close_visit_by_id(
                                current.get("id"), stay["left_at"])):
                        closed += 1
                        opened.pop(mmsi, None)
                    continue
                if already_recorded(mmsi, stay["port"], stay["entered_at"],
                                    stay.get("left_at")):
                    continue
                if self.store.import_visit(mmsi, stay["port"], stay["entered_at"],
                                           stay["left_at"], cargo_kind=kind,
                                           source="track"):
                    imported += 1
                    known.setdefault((mmsi, str(stay["port"]).upper()), []).append(
                        (stay["entered_at"], stay.get("left_at")))
        return {"points": len(rows), "vessels": len(grouped), "imported": imported,
                "closed": closed, "days": span}

    def import_history_stays(self, limit=25, pause=0.4) -> dict:
        """Подтягивает стоянки из истории трека для судов в базе.

        Так появляются визиты, которые программа не видела сама: до её запуска
        или пока не было связи с потоком.
        """
        vessels = self.related_vessels(limit)
        checked = imported = failed = 0
        for vessel in vessels:
            stop = getattr(self, "stop_event", None)
            if stop is not None and stop.is_set():
                break
            mmsi = vessel.get("mmsi")
            if not mmsi:
                continue
            checked += 1
            try:
                stays = self.history_stays(mmsi)
            except Exception as error:
                failed += 1
                if failed == 1:
                    self.log(f"История стоянок: сервис ответил ошибкой ({net.brief_error(error)}).")
                continue
            kind, _ = cargo.cargo_kind(vessel.get("type_code"))
            for stay in stays:
                if self.store.import_visit(
                        mmsi, stay["port"], stay["entered_at"], stay["left_at"],
                        cargo_kind=kind, source="track"):
                    imported += 1
                    name = vessel.get("name") or mmsi
                    self.log(f"История: {name} стоял в {stay['port']} "
                             f"{duration_text(stay['hours'])}"
                             + (" и стоит сейчас." if stay.get("ongoing") else "."))
            if pause:
                time.sleep(pause)
        return {"checked": checked, "imported": imported, "failed": failed}

    def vessel_signals(self, vessel) -> list:
        """Признаки судна по наблюдениям: флаг, тёмные периоды, рейд, цикл.

        Считается в analysis.py по нашим позициям и визитам. Список может быть
        пустым: признаков нет или данных ещё мало.
        """
        if not vessel:
            return []
        mmsi = vessel.get("mmsi")
        if not mmsi:
            return []
        days = float(self.config.get("history_days") or 7)
        try:
            track = self.store.track(mmsi, days * 24)
            visits = self.store.visits(200, mmsi=mmsi)
        except Exception:
            return [analysis.flag_note(mmsi)] if analysis.flag_note(mmsi) else []
        return analysis.signals(vessel, track, visits,
                                self.config.get("ports") or [], days)

    def stale_hours(self) -> float:
        """Через сколько часов без AIS данные судна считаются устаревшими."""
        try:
            minutes = float(self.config.get("stale_minutes") or 0)
        except (TypeError, ValueError):
            minutes = 15.0
        return max(0.0, minutes) / 60.0

    def vessel_math(self, vessel) -> list:
        """Расчёты по судну: расстояния, скорости, корпус, стоянка, AIS, ETA.

        Всё считается в metrics.py по нашим позициям, визитам и статике судна;
        недостающие данные не додумываются — об этом пишется отдельной строкой.
        """
        if not vessel or not vessel.get("mmsi"):
            return []
        mmsi = vessel["mmsi"]
        days = float(self.config.get("history_days") or 7)
        try:
            track = self.store.track(mmsi, days * 24)
            visits = self.store.visits(200, mmsi=mmsi)
        except Exception:
            track, visits = [], []
        try:
            stay = self.port_stay(vessel)
        except Exception:
            stay = None
        try:
            voyage = self.voyage(vessel)
        except Exception:
            voyage = None
        return metrics.report(vessel, track, visits, stay, voyage, days * 24)

    def cargo_estimate(self, vessel):
        """Оценка груза по осадке и габаритам корпуса — см. cargo.py."""
        if not vessel:
            return None
        draft = vessel.get("draft")
        length = vessel.get("length_m")
        beam = vessel.get("beam_m")
        if not draft or not length:
            return None
        if not beam:
            # ширину корпуса AIS часто не передаёт: берём типичную для этой длины
            beam = self.store.beam_reference(length)
            if not beam:
                return None
            estimate = cargo.estimate(length, beam, draft,
                                     draft_max=vessel.get("draft_max"),
                                     reference_max=self.store.draft_reference(length),
                                     type_code=vessel.get("type_code"))
            if estimate:
                estimate["beam_source"] = "типичная ширина для такой длины"
            return estimate
        return cargo.estimate(length, beam, draft,
                              draft_max=vessel.get("draft_max"),
                              reference_max=self.store.draft_reference(length),
                              type_code=vessel.get("type_code"))

    def targets(self) -> list:
        """Цели: танкеры, идущие из наших портов в наши порты — без лимита района.

        Расстояние не важно: цель может идти через всё Чёрное море или из
        Средиземного, поэтому просматриваем всю базу, а не первые 1000 строк.
        """
        result = []
        for vessel in self.store.vessels(20000):
            target = self.evaluate(vessel["mmsi"])
            if target:
                result.append(target)
        result.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
        return result

    def _telegram_ready(self) -> bool:
        return bool((self.config.get("telegram_token") or "").strip()
                    and parse_chat_ids(self.config.get("telegram_chat_id")))

    # ---------------------------------------------------------- сторож
    def _watch_vessel(self, mmsi, lat=None, lon=None, destination=None):
        """Проверяет правила сторожа по очередному сообщению судна.

        Вызывается из разбора позиции и статики. Правила не зависят от
        общего фильтра алертов: сторожат любое судно, даже не танкер и не
        следующее из наших портов.
        """
        rule = watch.rule_for(getattr(self, "watch_rules", ()), mmsi)
        if not rule:
            return
        vessel = self.store.vessel(mmsi) or {}
        if lat is not None and lon is not None:
            vessel["lat"], vessel["lon"] = lat, lon
        if destination is not None:
            vessel["destination"] = destination
        try:
            alerts = watch.check_position(rule, vessel, self.config.get("ports") or [],
                                          self.watch_state)
        except Exception as error:
            self.log(f"Сторож {mmsi}: {net.brief_error(error)}")
            return
        if not alerts:
            return
        for kind, message in alerts:
            self._watch_notify(rule, kind, message)
        try:
            watch.save_state(self.watch_state)
        except Exception:
            pass

    def _check_watch_silence(self) -> int:
        """Проверяет «пропасть дольше N часов» по всем правилам."""
        rules = [rule for rule in getattr(self, "watch_rules", ())
                 if (rule.get("silent_hours") or 0) > 0]
        if not rules:
            return 0
        sent = 0
        for rule in rules:
            vessel = self.store.vessel(rule["mmsi"])
            if not vessel:
                continue
            for kind, message in watch.check_silence(rule, vessel, self.watch_state):
                self._watch_notify(rule, kind, message)
                sent += 1
        if sent:
            try:
                watch.save_state(self.watch_state)
            except Exception:
                pass
        return sent

    def _watch_notify(self, rule, kind, message):
        """Сообщение сторожа: в Telegram и журнал, мимо общего фильтра."""
        mmsi = str(rule.get("mmsi") or "")
        vessel = self.store.vessel(mmsi) or {}
        name = vessel.get("name") or rule.get("name") or mmsi
        short = watch.KINDS.get(kind, kind)
        key = f"watch|{mmsi}|{kind}"
        target = {"key": key, "mmsi": mmsi, "name": name,
                  "origin": "сторож", "destination": short}
        text = f"🔔 {name} (MMSI {mmsi}): {message}."
        if not self.alerts_enabled:
            self.store.log_alert(key, mmsi, name, "сторож", short, False,
                                 "алерты выключены (/mute)", text)
            self.log(f"Сторож: {name} — {message} (алерты выключены).")
            return
        if not self._telegram_ready():
            self.store.log_alert(key, mmsi, name, "сторож", short, False,
                                 "только в окне: Telegram не настроен", text)
            self.log(f"Сторож: {name} — {message} (Telegram не настроен — сообщение в окне).")
            self.on_alert({**target, "ok": False,
                           "error": "только в окне: Telegram не настроен", "text": text})
            return
        # отправка — в потоке алертов: приём AIS не ждёт ответа Telegram
        self._alert_queue.put((target, text))

    def _maybe_alert(self, mmsi):
        if not self.alerts_enabled:
            return
        target = self.evaluate(mmsi)
        if not target:
            return
        key = target["key"]
        cooldown = float(self.config.get("alert_cooldown_hours") or 0)
        if self.store.alert_recent(key, cooldown):
            return
        # не повторяем ни алерт, ни ошибку отправки чаще, чем раз в паузу
        guard = max(300.0, (cooldown if cooldown > 0 else 1) * 3600)
        last_try = self._local_alerts.get(key)
        if last_try and time.monotonic() - last_try < guard:
            return

        text = build_alert_text(target)
        if not self._telegram_ready():
            self._local_alerts[key] = time.monotonic()
            self.store.log_alert(key, target["mmsi"], target["name"], target["origin"],
                                 target["destination"], False,
                                 "только в окне: Telegram не настроен", text)
            self.stats["alerts"] += 1
            self.log(f"ЦЕЛЬ: {target['name']} {target['origin']} → {target['destination']} "
                     f"(Telegram не настроен — алерт показан в окне).")
            self.on_alert({**target, "ok": False, "error": "только в окне: Telegram не настроен",
                           "text": text})
            return

        # отправка — в отдельном потоке: приём AIS не ждёт ответа Telegram
        self._local_alerts[key] = time.monotonic()
        self._alert_queue.put((target, text))

    def _send_alert(self, target, text):
        key = target["key"]
        # Алерт уходит во все чаты из настроек — по одному на устройство.
        token = self.config.get("telegram_token")
        chats = parse_chat_ids(self.config.get("telegram_chat_id"))
        errors = []
        sent = 0
        for chat in chats or [""]:
            try:
                send_telegram(token, chat, text)
                sent += 1
            except AppError as error:
                errors.append(str(error))
        if not sent:
            error_text = errors[0] if errors else "не задан chat_id"
            self.store.log_alert(key, target["mmsi"], target["name"], target["origin"],
                                 target["destination"], False, error_text, text)
            self.log(f"Алерт по {target['name']} не отправлен: {error_text}")
            self.on_alert({**target, "ok": False, "error": error_text, "text": text})
            return

        self.store.log_alert(key, target["mmsi"], target["name"], target["origin"],
                             target["destination"], True, None, text)
        self.stats["alerts"] += 1
        self.log(f"Алерт отправлен: {target['name']} {target['origin']} → {target['destination']} "
                 f"(чатов: {sent}).")
        self.on_alert({**target, "ok": True, "error": "; ".join(errors), "text": text})

    # ------------------------------------------------------------- отчёты
    def status_text(self) -> str:
        state = self.feed_state()
        if not state["running"]:
            status = "остановлено"
        elif state["connected"]:
            status = "на связи"
        else:
            status = "переподключение"
        counts = self.store.counts()
        targets = self.targets()
        config = self.config
        last_event = self.stats.get("last_event")
        last_text = f"{last_event:%d.%m.%Y %H:%M:%S}" if last_event else "—"
        return "\n".join([
            "📡 Ship Tracker",
            f"Состояние: {status}, источник: живой AISStream (реальные суда)",
            f"Судов в базе: {counts['vessels']}, целей сейчас: {len(targets)}",
            f"Алертов в Telegram сегодня: {self.store.alerts_count_today()}",
            f"Алертов поднято за сеанс: {self.stats['alerts']}",
            f"Фильтр: танкер {'/'.join(config.get('filter_origins') or [])} → "
            f"{'/'.join(config.get('filter_destinations') or [])}",
            f"Последнее сообщение AIS: {last_text}",
        ])


# ------------------------------------------------------------- команды в боте

COMMAND_HELP = (
    "Команды Ship Tracker:\n"
    "/status — состояние и статистика\n"
    "/last — последние алерты\n"
    "/mute — не присылать алерты\n"
    "/unmute — снова присылать алерты\n"
    "/id — узнать chat_id этого чата"
)


def _claim_lock(path: Path):
    """Неблокирующая блокировка файла: None, если её уже держит другой процесс."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a+")
    except OSError:
        return None
    try:
        try:
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except ImportError:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def claim_telegram_lock(store: Store):
    """Занимает data/bot.lock: два поллера на один токен Telegram не работают."""
    return _claim_lock(Path(store.path).parent / "bot.lock")


def claim_feed_lock(store: Store):
    """Занимает data/feed.lock: AIS-поток должен принимать один процесс."""
    return _claim_lock(Path(store.path).parent / "feed.lock")


def claim_app_lock(store: Store):
    """Занимает data/app.lock: второе окно программы не открывается.

    Два окна на одну базу — это две копии AIS-потока: одно окно замирает,
    а виноватым выглядит приём данных. Поэтому второе окно сразу выходит
    с понятным сообщением.
    """
    return _claim_lock(Path(store.path).parent / "app.lock")


class BotCommander(threading.Thread):
    """Слушает Telegram и выполняет команды владельца."""

    def __init__(self, config: dict, store: Store, core: RadarCore, log=None):
        super().__init__(daemon=True, name="tg-commands")
        self.config = config
        self.store = store
        self.core = core
        self.log = log or (lambda message: None)
        self.stop_event = threading.Event()
        self.offset = int(store.kv_get("tg_offset", "0") or 0)
        self._lock = None

    def reply(self, chat_id, text: str):
        """Ответ в чат: ошибки только пишем в журнал, поток команд не должен умирать."""
        token = (self.config.get("telegram_token") or "").strip()
        try:
            send_telegram(token, chat_id, text)
        except AppError as error:
            self.log(f"Команды Telegram: ответ не отправлен: {net.brief_error(error)}")

    def run(self):
        self._lock = claim_telegram_lock(self.store)
        if self._lock is None:
            self.log("Команды в Telegram: уже работает отдельный бот — в приложении "
                     "опрос выключен (бот отвечает на команды и порты).")
            return
        self.log("Команды в Telegram включены.")
        while not self.stop_event.is_set():
            token = (self.config.get("telegram_token") or "").strip()
            if not token:
                self.stop_event.wait(5)
                continue
            try:
                updates = telegram_call(token, "getUpdates",
                                        params={"offset": self.offset, "timeout": 25},
                                        timeout=40) or []
            except AppError as error:
                if self.stop_event.is_set():
                    break
                self.log(f"Команды Telegram: {net.brief_error(error)}")
                self.stop_event.wait(15)
                continue
            except Exception as error:
                if self.stop_event.is_set():
                    break
                self.log(f"Команды Telegram: {error.__class__.__name__}: {net.brief_error(error)}")
                self.stop_event.wait(30)
                continue
            for update in updates:
                self.offset = max(self.offset, int(update.get("update_id", 0)) + 1)
                self.store.kv_set("tg_offset", self.offset)
                try:
                    self.handle(update)
                except AppError as error:
                    self.log(f"Команды Telegram: {net.brief_error(error)}")
                except Exception as error:
                    self.log(f"Команды Telegram: сбой обработки "
                             f"({error.__class__.__name__}: {net.brief_error(error)})")

    def handle(self, update):
        message = update.get("message") or update.get("edited_message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        text = (message.get("text") or "").strip()
        if not chat_id or not text.startswith("/"):
            return
        command = text.split()[0].split("@")[0].lower()

        if command in ("/id", "/chatid"):
            self.reply(chat_id, f"chat_id этого чата: {chat_id}")
            return

        owners = parse_chat_ids(self.config.get("telegram_chat_id"))
        if owners and str(chat_id) not in owners:
            self.reply(chat_id, "Доступ запрещён: этот чат не указан в настройках.")
            return

        if command in ("/start", "/help"):
            self.reply(chat_id, COMMAND_HELP)
        elif command == "/status":
            self.reply(chat_id, self.core.status_text())
        elif command == "/last":
            rows = self.store.alerts(10)
            if not rows:
                self.reply(chat_id, "Алертов пока нет.")
                return
            lines = ["Последние алерты:"]
            for row in rows:
                mark = "✅" if row["ok"] else "⚠️"
                lines.append(f"{mark} {row['sent_at'][11:16]} {row['name']} — "
                             f"{row['origin']} → {row['destination']}")
            self.reply(chat_id, "\n".join(lines))
        elif command == "/mute":
            self.core.alerts_enabled = False
            self.reply(chat_id, "Алерты выключены. /unmute — включить.")
        elif command == "/unmute":
            self.core.alerts_enabled = True
            self.reply(chat_id, "Алерты включены.")
        else:
            self.reply(chat_id, COMMAND_HELP)
