"""Поток данных AIS: живой веб-сокет AISStream, разбор сообщений и тестовый фид.

Живой режим: wss://stream.aisstream.io/v0/stream
  * ключ берётся в личном кабинете aisstream.io (регистрация через GitHub);
  * подписка отправляется одним JSON в течение 3 секунд после подключения;
  * сервер присылает бинарные кадры UTF-8 JSON;
  * тип судна приходит в ShipStaticData (Type: 80–89 — танкеры).

Тестовый режим повторяет тот же формат сообщений, поэтому вся цепочка
(разбор → геозоны → фильтр → алерты) проверяется без ключа и без интернета.
"""

import json
import math
import random
import re
import threading
import time
from datetime import datetime

import geo
import net

STREAM_URL = "wss://stream.aisstream.io/v0/stream"
# Снимок всех известных судов района через REST (ключ не нужен).
# В отличие от живого потока отдаёт и те суда, которые давно не передавали,
# поэтому карта наполняется сразу после запуска и не пустует при обрывах.
SNAPSHOT_URL = "https://ais.openwaters.io/v1/vessels"
OPENWATERS_URL = "wss://ais.openwaters.io/v0/stream"
# Второго адреса (stream.openwaters.io) не существует: DNS отвечает NXDOMAIN,
# поэтому отдельный поток на него не поднимаем — он давал только ошибки в логе.

# --- общий бюджет запросов к Open Waters -----------------------------------
# Сайт разрешает 120 запросов в минуту на адрес и считает их вместе: снимок
# района, карточки судов, треки и проверки. Когда координаты качались по одному
# запросу на судно (200 судов за проход), бюджет выбирался за секунды — и сайт
# отвечал «rate limited» всем подряд, включая снимок района. Отсюда и брались
# «не работающие подключения» и старые данные в карточках.
# Теперь все запросы идут через одну очередь: не больше 110 в минуту, позиции
# берутся пачками до 10 MMSI за запрос, а после отказа сайта — пауза.
OPENWATERS_UA = "ShipTracker/2026.12.74 (Ship Tracker; shiptracker@example.org)"
OPENWATERS_PER_MINUTE = 90
# первые полторы минуты после запуска — мягче: прошлый сеанс мог оставить
# в окне лимита свои запросы, и старт не должен сразу получать отказ
OPENWATERS_WARMUP_SECONDS = 90.0
OPENWATERS_WARMUP_PER_MINUTE = 45
OPENWATERS_GAP_SECONDS = 0.3
OPENWATERS_BATCH = 10          # до 10 MMSI за один запрос (анонимный тариф)
OPENWATERS_COOLDOWN = 60.0     # пауза после ответа «rate limited»

_ow_lock = threading.Lock()
_ow_sent = []
_ow_started = time.monotonic()
_ow_cooldown_until = 0.0
_ow_note_at = 0.0
_ow_log = None


def set_openwaters_log(log) -> None:
    """Куда писать сообщение о лимите: окно передаёт сюда свой журнал."""
    global _ow_log
    _ow_log = log


def _openwaters_note(text) -> None:
    """Одно сообщение о лимите в журнал, не чаще раза в 5 минут."""
    global _ow_note_at
    moment = time.monotonic()
    if moment - _ow_note_at < 300:
        return
    _ow_note_at = moment
    if _ow_log:
        try:
            _ow_log(text)
        except Exception:
            pass


def _openwaters_slot() -> None:
    """Ждёт свободного места в бюджете Open Waters и занимает его."""
    while True:
        with _ow_lock:
            now = time.monotonic()
            left = _ow_cooldown_until - now
            if left > 0:
                delay = min(left, 5.0)
            else:
                while _ow_sent and now - _ow_sent[0] >= 60.0:
                    _ow_sent.pop(0)
                limit = (OPENWATERS_WARMUP_PER_MINUTE
                         if now - _ow_started < OPENWATERS_WARMUP_SECONDS
                         else OPENWATERS_PER_MINUTE)
                if len(_ow_sent) < limit:
                    gap = (0.0 if not _ow_sent
                           else OPENWATERS_GAP_SECONDS - (now - _ow_sent[-1]))
                    if gap <= 0:
                        _ow_sent.append(now)
                        return
                    delay = gap
                else:
                    # бюджет выбран: ждём, пока самый старый запрос выйдет из окна
                    delay = max(0.5, 60.0 - (now - _ow_sent[0]))
        time.sleep(min(max(delay, 0.05), 5.0))


def _openwaters_cooldown(reason) -> None:
    global _ow_cooldown_until
    _ow_cooldown_until = max(_ow_cooldown_until,
                             time.monotonic() + OPENWATERS_COOLDOWN)
    _openwaters_note(f"Open Waters: {reason} — запросы к сайту приостановлены на "
                     f"{OPENWATERS_COOLDOWN:.0f} с, данные идут из других каналов.")


def openwaters_get(url, params=None, timeout=25, headers=None):
    """GET к Open Waters через общий бюджет: 120 запросов в минуту на адрес.

    Один запрос за раз из всего приложения плюс обязательный User-Agent —
    без него сайт отвечает «rate limited» даже при единичном обращении.
    """
    import requests

    merged = {"User-Agent": OPENWATERS_UA}
    merged.update(headers or {})
    response = None
    for _attempt in range(2):
        _openwaters_slot()
        response = requests.get(url, params=params, headers=merged, timeout=timeout)
        if response.status_code != 429:
            return response
        response.close()
        _openwaters_cooldown("сайт ограничил частоту запросов (HTTP 429)")
    return response

POSITION_TYPES = ("PositionReport", "ExtendedClassBPositionReport", "StandardClassBPositionReport")
STATIC_TYPES = ("ShipStaticData", "StaticDataReport")
TANKER_CODES = range(80, 90)

# Полная таблица типов судов AIS (ITU-R M.1371, поле Ship type 0–99).
TYPE_DETAIL = {
    0: "тип не указан",
    20: "судно на воздушной подушке",
    30: "рыболовное",
    31: "буксир (тяга)",
    32: "буксир (тяга, большой)",
    33: "земснаряд",
    34: "водолазные работы",
    35: "военное",
    36: "парусное",
    37: "прогулочное",
    40: "высокоскоростное",
    50: "лоцманское",
    51: "спасательное",
    52: "буксир",
    53: "портовая служба",
    54: "противопожарное / против загрязнения",
    55: "полицейское",
    58: "медицинское",
    59: "невоенное (Res. 18)",
    60: "пассажирское",
    70: "грузовое",
    80: "танкер",
    81: "танкер (опасные грузы A)",
    82: "танкер (опасные грузы B)",
    83: "танкер (опасные грузы C)",
    84: "танкер (опасные грузы D)",
    89: "танкер (прочее)",
    90: "прочее",
}

# Короткие подписи для таблиц (полный текст — в карточке судна).
TYPE_LABELS = {
    0: "не указан", 20: "СВП", 30: "рыболовное", 31: "буксир", 32: "буксир",
    33: "земснаряд", 34: "водолазное", 35: "военное", 36: "парусное", 37: "прогулочное",
    40: "скоростное", 50: "лоцман", 51: "спасательное", 52: "буксир",
    53: "портовая служба", 54: "противозагрязнение", 55: "полицейское",
    58: "медицинское", 59: "невоенное", 60: "пассажирское", 70: "грузовое",
    80: "танкер", 90: "прочее",
}


def type_detail(code) -> str:
    """Подробный тип судна по коду AIS (для карточки судна)."""
    try:
        code = int(code)
    except (TypeError, ValueError):
        return "тип не указан"
    if code in TYPE_DETAIL:
        return TYPE_DETAIL[code]
    if 20 <= code <= 29:
        return "судно на воздушной подушке"
    if 40 <= code <= 49:
        return "высокоскоростное"
    if 60 <= code <= 69:
        return "пассажирское"
    if 70 <= code <= 79:
        return "грузовое"
    if 80 <= code <= 89:
        return "танкер"
    if 90 <= code <= 99:
        return "прочее"
    return "тип не указан"


def type_label(code) -> str:
    try:
        code = int(code)
    except (TypeError, ValueError):
        return "не указан"
    if code in TYPE_LABELS:
        return TYPE_LABELS[code]
    for low, label in ((80, "танкер"), (70, "грузовое"), (60, "пассажирское"),
                       (40, "скоростное"), (30, "служебное"), (20, "СВП")):
        if low <= code < low + 10:
            return label
    return "прочее"


# Обратное сопоставление: тип с чужих карт («Inland, Motor Freighter»,
# «Motor Tanker», «Tug») → код AIS. Нужно, чтобы у судов из Goradar и
# MarineTraffic.live в базе был наш стандартный тип, а не только текст источника.
TYPE_BY_KEYWORD = (
    ("tanker", 80), ("танкер", 80), ("tank", 80), ("tankschiff", 80),
    ("passenger", 60), ("пассажир", 60), ("fahrgast", 60), ("ferry", 60), ("fähre", 60),
    ("tug", 52), ("буксир", 52), ("schlepper", 52), ("pusher", 31), ("schub", 31),
    ("fishing", 30), ("рыболов", 30), ("fischer", 30),
    ("dredger", 33), ("bagger", 33), ("земснаряд", 33),
    ("pilot", 50), ("лоцман", 50), ("lotse", 50),
    ("anti-pollution", 54), ("oil recovery", 54), ("schadstoff", 54),
    ("противозагряз", 54), ("pollution", 54), ("oil spill", 54),
    ("police", 55), ("polizei", 55), ("полиц", 55), ("customs", 55),
    ("rescue", 51), ("rettung", 51), ("спасат", 51),
    ("sailing", 36), ("segel", 36), ("парусн", 36),
    ("pleasure", 37), ("yacht", 37), ("прогулоч", 37),
    ("military", 35), ("navy", 35), ("военн", 35),
    ("diver", 34), ("водолаз", 34),
    ("cargo", 70), ("грузов", 70), ("freighter", 70), ("frachter", 70),
    ("frachtschiff", 70), ("bulk", 70), ("container", 70), ("general", 70),
    ("barge", 70), ("ponton", 70), ("шут", 70),
)


def type_code_for_label(text):
    """Код AIS по текстовому типу судна; None, если тип не распознан."""
    value = str(text or "").strip().lower()
    if not value or value in ("—", "-", "unknown", "неизвестно", "other", "прочее"):
        return None
    for keyword, code in TYPE_BY_KEYWORD:
        if keyword in value:
            return code
    return None


def is_tanker_code(code) -> bool:
    try:
        return int(code) in TANKER_CODES
    except (TypeError, ValueError):
        return False


def clean_text(value) -> str:
    """AIS дополняет строки символами @ и пробелами — убираем их."""
    if value is None:
        return ""
    return str(value).replace("@", " ").strip()


def to_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_dimensions(value):
    """Габариты корпуса из Dimension (A — до носа, B — до кормы, C/D — полуширина).

    Возвращает (длина, ширина) в метрах или (None, None), если данные
    не переданы или выглядят недостоверно.
    """
    if not isinstance(value, dict):
        return None, None
    try:
        to_bow = float(value.get("A") or 0)
        to_stern = float(value.get("B") or 0)
        to_port = float(value.get("C") or 0)
        to_starboard = float(value.get("D") or 0)
    except (TypeError, ValueError):
        return None, None
    length = to_bow + to_stern
    beam = to_port + to_starboard
    if not 5.0 <= length <= 500.0:
        length = None
    if not 2.0 <= beam <= 90.0:
        beam = None
    return length, beam


def _eta_iso(month, day, hour, minute):
    """ISO-время из полей AIS: года в сообщении нет, берём текущий.

    Если дата ушла больше чем на полгода в прошлое — значит, речь о следующем
    годе. По спецификации AIS время указано в UTC.
    """
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    now = datetime.now()
    try:
        moment = datetime(now.year, month, day, hour, minute)
    except ValueError:
        return None
    if (now - moment).days > 180:
        try:
            moment = moment.replace(year=now.year + 1)
        except ValueError:
            return None
    return moment.isoformat(timespec="minutes")


_ETA_TEXT = re.compile(r"^(\d{1,2})[-.\s](\d{1,2})\s+(\d{1,2}):(\d{2})$")


def parse_eta(value):
    """Срок прибытия судна -> ISO-время (в источнике года нет).

    AISStream передаёт поля Month/Day/Hour/Minute словарём, а Open Waters
    и ShipFinder — строкой «MM-DD HH:MM». Раньше такая строка сохранялась
    как есть, и карточка писала «капитан не передавал», хотя ETA было.
    """
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text).isoformat(timespec="minutes")
        except ValueError:
            pass
        match = _ETA_TEXT.match(text)
        if not match:
            return None
        month, day, hour, minute = (int(part) for part in match.groups())
        return _eta_iso(month, day, hour, minute)
    if not isinstance(value, dict):
        return None
    try:
        month = int(value.get("Month") or 0)
        day = int(value.get("Day") or 0)
        hour = int(value.get("Hour") or 0)
        minute = int(value.get("Minute") or 0)
    except (TypeError, ValueError):
        return None
    return _eta_iso(month, day, hour, minute)


def first_set(*values):
    """Первое значение, отличное от None: ноль — валидные данные, а не «пусто»."""
    for value in values:
        if value is not None:
            return value
    return None


def parse_message(raw):
    """Приводит сообщение AISStream к простому словарю события."""
    if not isinstance(raw, dict):
        return None
    message_type = raw.get("MessageType") or raw.get("messageType") or raw.get("type")
    message = raw.get("Message") or raw.get("message") or {}
    meta = raw.get("MetaData") or raw.get("metaData") or raw.get("Meta") or {}

    if message_type == "SubscriptionConfirmation" or raw.get("event") == "subscribed":
        enabled = message.get("CompressionEnabled") if isinstance(message, dict) else message
        return {"kind": "confirmation", "compression": bool(enabled)}

    body = None
    if isinstance(message, dict):
        body = message.get(message_type) or message.get(str(message_type)) if message_type else None
    if not isinstance(body, dict) and isinstance(message, dict):
        body = message
    if not isinstance(body, dict):
        body = raw.get("data") if isinstance(raw.get("data"), dict) else {}

    mmsi = meta.get("MMSI") or meta.get("mmsi") or body.get("UserID") or body.get("userId") or raw.get("mmsi")
    if not mmsi:
        return None
    mmsi = str(mmsi).strip().zfill(9)

    if message_type in POSITION_TYPES or raw.get("class") == "position" or (isinstance(body, dict) and ("Latitude" in body or "latitude" in body)):
        lat = to_float(body.get("Latitude") or body.get("latitude") or meta.get("Latitude") or meta.get("latitude"))
        lon = to_float(body.get("Longitude") or body.get("longitude") or meta.get("Longitude") or meta.get("longitude"))
        if lat is None or lon is None:
            return None
        if not (-90 <= lat <= 90) or not (-180 <= lon <= 180) or (abs(lat) < 0.001 and abs(lon) < 0.001):
            return None
        heading = first_set(body.get("TrueHeading"), body.get("trueHeading"),
                            body.get("Heading"))
        try:
            heading = int(heading)
        except (TypeError, ValueError):
            heading = None
        if heading is not None and not 0 <= heading <= 359:
            heading = None
        return {
            "kind": "position",
            "mmsi": mmsi,
            "lat": lat,
            "lon": lon,
            "sog": to_float(first_set(body.get("Sog"), body.get("sog"),
                                     body.get("SpeedOverGround"))),
            "cog": to_float(first_set(body.get("Cog"), body.get("cog"))),
            "heading": heading,
            "name": clean_text(meta.get("ShipName") or meta.get("shipName") or body.get("ShipName")),
            "at": datetime.now(),
        }

    if message_type in STATIC_TYPES or raw.get("class") == "static" or (isinstance(body, dict) and ("Destination" in body or "destination" in body or "Name" in body)):
        code = first_set(body.get("Type"), body.get("ShipType"), body.get("type"),
                         body.get("shipType"))
        try:
            code = int(code)
        except (TypeError, ValueError):
            code = None
        length, beam = parse_dimensions(body.get("Dimension") or body.get("dimension"))
        return {
            "kind": "static",
            "mmsi": mmsi,
            "name": clean_text(body.get("Name") or body.get("ShipName") or meta.get("ShipName") or meta.get("shipName")),
            "imo": clean_text(body.get("ImoNumber") or body.get("IMO") or body.get("imo")),
            "callsign": clean_text(body.get("CallSign") or body.get("callsign")),
            "type_code": code,
            "destination": clean_text(body.get("Destination") or body.get("destination")),
            "draft": to_float(body.get("MaximumStaticDraught") or body.get("Draft") or body.get("draft")),
            "length_m": length,
            "beam_m": beam,
            "eta_declared": parse_eta(body.get("Eta") or body.get("eta")),
            "at": datetime.now(),
        }

    return None


def http_status(error):
    """HTTP-код отказа рукопожатия (AISStream отвечает 401/403/429)."""
    response = getattr(error, "response", None)
    for candidate in (getattr(response, "status_code", None),
                      getattr(response, "status", None)):
        if isinstance(candidate, int):
            return candidate
    return None


def describe_error(error) -> tuple:
    """Возвращает (текст для пользователя, код HTTP или None).

    Сервер AISStream отклоняет само рукопожатие:
      401 — ключ неверный или отключён;
      429 — превышен лимит подключений (3 на аккаунт и 3 на IP-адрес),
            ключ при этом может быть совершенно правильный.
    """
    status = http_status(error)
    if status == 401:
        return ("ключ не принят (HTTP 401): проверьте, что скопирован весь ключ "
                "и он не отключён на aisstream.io", status)
    if status == 403:
        return "доступ запрещён (HTTP 403)", status
    if status == 429:
        return ("слишком много подключений (HTTP 429). Лимит AISStream: 3 подключения "
                "на аккаунт и 3 на IP. Закройте другие копии программы, подождите "
                "1–2 минуты — и поток поднимется сам"), status
    if status:
        return f"сервер AISStream ответил HTTP {status}", status
    text = str(error) or error.__class__.__name__
    if "handshake" in text.lower():
        # сервер под нагрузкой отвечает на рукопожатие дольше обычного:
        # это не отказ ключа — соединение просто повторяется
        return ("сервер медленно отвечает на подключение — повторяю", None)
    return text, None


def open_stream(url):
    """Подключение к AISStream с запасным вариантом для старых websockets.

    В websockets 14+ интервалы пинга — параметры connect(), а в 13 и старше их
    там нет (они уходят в socket.create_connection и падают с TypeError).
    В старых версиях пинг включён по умолчанию, поэтому просто не передаём их.
    """
    from websockets.sync.client import connect

    # Рукопожатие AISStream под нагрузкой занимает до 20 секунд, а три
    # соединения на аккаунт конкурируют друг с другом — ждём с запасом.
    options = dict(compression="deflate", open_timeout=45, max_size=8 * 1024 * 1024)
    try:
        return connect(url, ping_interval=20, ping_timeout=20, **options)
    except TypeError:
        return connect(url, **options)


class AISStreamFeed(threading.Thread):
    """Живой фид AISStream с переподключением и экспоненциальной паузой."""

    feed_title = "AISStream (основной поток)"
    # соединение может «зависнуть» без ошибки: если кадров нет столько
    # времени, сокет пересоздаём — иначе поток просто спит и данные не идут
    idle_reconnect_seconds = 600.0

    def __init__(self, api_key, bboxes, message_types, on_event, log, stop_event,
                 stream_url=None, name="ais-feed"):
        super().__init__(daemon=True, name=name)
        self.api_key = (api_key or "").strip()
        self.bboxes = bboxes
        self.message_types = list(message_types)
        self.on_event = on_event
        self.log = log or (lambda message: None)
        self.stop_event = stop_event
        self.stream_url = stream_url or STREAM_URL
        self.feed_title = ("Open Waters AIS (доп. поток)"
                           if "openwaters" in self.stream_url.lower()
                           else "AISStream (основной поток)")
        self.connected = False
        self.events = 0
        self.dropped = 0
        self.last_error = ""
        self.connected_since = None

    def source_name(self) -> str:
        """Короткое имя источника: aisstream или openwaters."""
        url = (getattr(self, "stream_url", "") or "").lower()
        if "openwaters" in url:
            return "openwaters"
        if "aisstream" in url:
            return "aisstream"
        return getattr(self, "key", "") or "ais"

    def subscription(self) -> dict:
        url = getattr(self, "stream_url", "") or ""
        if "openwaters" in url.lower():
            # Попробуем несколько вариантов совместимости с Open Waters
            if self.bboxes:
                return {
                    "APIKey": self.api_key,
                    "BoundingBoxes": self.bboxes,
                    "FilterMessageTypes": self.message_types,
                }
            return {
                "APIKey": self.api_key,
                "FilterMessageTypes": self.message_types,
            }
        return {
            "APIKey": self.api_key,
            "BoundingBoxes": self.bboxes,
            "FilterMessageTypes": self.message_types,
        }

    def recv_timeout(self) -> float:
        """Сколько ждать кадр, прежде чем проверить свои дела.

        Слежение по MMSI сокращает ожидание, чтобы обновить подписку точно
        по расписанию, а не через полминуты после следующего кадра.
        """
        return 30.0

    def maybe_resubscribe(self, socket):
        """Хук: обновление подписки прямо на живом соединении.

        Базовому потоку не нужно — у него фиксированные прямоугольники.
        Слежение по MMSI переопределяет: список судов со временем меняется.
        """
        return

    def run(self):
        if not self.api_key:
            self.last_error = "не задан API-ключ потока"
            self.log(f"Нет API-ключа для {self.stream_url} — живой поток не запустить.")
            return

        try:
            import websockets.sync.client  # noqa: F401
        except ImportError:
            self.last_error = "не установлена библиотека websockets"
            self.log("Не установлена библиотека websockets — выполните pip install -r requirements.txt")
            return

        backoff = 2.0
        # Три соединения на аккаунт стартуют одновременно, и сервер не всегда
        # успевает завершить все рукопожатия: разводим старты во времени.
        if self.stop_event.wait(random.uniform(0.0, 3.0)):
            return
        while not self.stop_event.is_set():
            opened_at = time.monotonic()
            events_before = self.events
            try:
                with open_stream(self.stream_url) as socket:
                    try:
                        payload = self.subscription()
                        if not payload:
                            self.last_error = "нет судов для слежения по MMSI"
                            self.log(f"{self.feed_title}: пока нет судов в базе — "
                                     f"подписка не отправлена.")
                            return
                        socket.send(json.dumps(payload))
                        self.log(f"Подключено к {self.stream_url}, подписка отправлена.")
                    except Exception as sub_error:
                        if "openwaters" in (self.stream_url or "").lower():
                            self.log(f"Open Waters: попытка подписки не удалась ({sub_error}), слушаем без явной подписки...")
                        else:
                            raise
                    self.connected = True
                    self.connected_since = datetime.now()
                    self.last_error = ""
                    self.last_frame_at = time.monotonic()
                    while not self.stop_event.is_set():
                        try:
                            frame = socket.recv(timeout=self.recv_timeout())
                        except TimeoutError:
                            quiet = time.monotonic() - self.last_frame_at
                            if quiet >= self.idle_reconnect_seconds:
                                self.log(f"{self.feed_title}: сообщений нет "
                                         f"{quiet / 60:.0f} мин — переподключаюсь.")
                                break
                            self.maybe_resubscribe(socket)
                            continue
                        self.last_frame_at = time.monotonic()
                        self.handle_frame(frame)
                        self.maybe_resubscribe(socket)
            except Exception as error:  # сеть, ключ, лимиты — всё лечится переподключением
                text, status = describe_error(error)
                if text != self.last_error:
                    self.last_error = text
                    if not self.stop_event.is_set():
                        self.log(f"Поток AIS прерван: {text}")
                if status == 429:
                    # повторять сразу нельзя: сервер только усилит отказ
                    backoff = max(backoff * 2, 45.0)
                elif status in (401, 403):
                    backoff = max(backoff, 60.0)
            finally:
                self.connected = False

            uptime = time.monotonic() - opened_at
            if uptime < 5 and self.events == events_before and self.last_error == "":
                self.log("Соединение закрылось без ошибки — сервер закрыл поток.")
            # долгое соединение — начинаем паузу заново, короткие сбои — наращиваем
            if uptime > 120:
                backoff = 2.0
            elif uptime >= 5:
                backoff = min(backoff * 2, 60.0)
            if self.stop_event.wait(backoff + random.uniform(0, 1.5)):
                break
        self.connected = False

    def handle_frame(self, frame):
        try:
            text = frame.decode("utf-8") if isinstance(frame, (bytes, bytearray)) else frame
            event = parse_message(json.loads(text))
        except (ValueError, UnicodeDecodeError):
            return
        if not event:
            return
        self.events += 1
        # помечаем, откуда пришла точка: разные сети дают разные позиции,
        # и в карточке видно, совпадают ли они
        event = dict(event)
        event.setdefault("source", self.source_name())
        self.on_event(event)


class MmsiWatchFeed(AISStreamFeed):
    """Слежение за нашими судами по MMSI в любой точке мира.

    Обычные подписки ограничены районом портов, поэтому судно, которое уже
    ушло в Средиземное море, из кадра пропадает. AISStream умеет фильтр
    FiltersShipMMSI: подписка без прямоугольников присылает сообщения только
    по перечисленным судам, где бы они ни находились. Список берётся из базы
    и обновляется при каждом переподключении.
    """

    feed_title = "AISStream — слежение по MMSI (весь мир)"

    def __init__(self, api_key, mmsis, message_types, on_event, log, stop_event,
                 stream_url=None, name="ais-feed-mmsi", part=0, parts=1,
                 resubscribe_seconds=600.0, world_box=False):
        super().__init__(api_key, [], message_types, on_event, log, stop_event,
                         stream_url=stream_url, name=name)
        self.mmsi_source = mmsis if callable(mmsis) else (lambda: list(mmsis or []))
        # В подписке AISStream не больше 200 MMSI, а соединений на аккаунт — три.
        # Поэтому список один, а каждое соединение берёт свою долю: part из parts.
        self.part = max(0, int(part))
        self.parts = max(1, int(parts))
        # Список судов меняется: пока судно идёт к нам, оно важнее стоящего
        # вдали. AISStream разрешает обновлять подписку на живом соединении
        # (не чаще раза в секунду) — пересобираем список раз в `resubscribe_seconds`.
        self.resubscribe_seconds = float(resubscribe_seconds or 600.0)
        # Open Waters требует BoundingBoxes в подписке, но при списке MMSI
        # площадь не считается — поэтому шлём мир целиком, а не район.
        self.world_box = bool(world_box)
        self._sent_mmsis = None
        self._next_resub = 0.0
        provider = "Open Waters" if self.world_box else "AISStream"
        if self.parts > 1:
            self.feed_title = (f"{provider} — слежение по MMSI, соединение "
                               f"{self.part + 1} из {self.parts}")
        else:
            self.feed_title = f"{provider} — слежение по MMSI (весь мир)"

    def mmsis(self) -> list:
        try:
            values = self.mmsi_source() or []
        except Exception:
            return []
        result, seen = [], set()
        for value in values:
            text = str(value or "").strip()
            if text.isdigit() and text not in seen:
                seen.add(text)
                result.append(text)
        # Сервер AISStream принимает не больше 50 MMSI в FiltersShipMMSI
        # (в токене это поле `mmsis`). На 190 судах соединение открывалось
        # и тут же закрывалось без причины, поэтому список жёстко ограничен.
        return result[:50]

    def subscription(self) -> dict:
        mmsis = self.mmsis()
        if not mmsis:
            return {}
        payload = {"APIKey": self.api_key, "FiltersShipMMSI": mmsis,
                   "FilterMessageTypes": self.message_types}
        if self.world_box:
            # Open Waters: прямоугольник обязателен, но при списке MMSI
            # в лимит площади не идёт.
            payload["BoundingBoxes"] = [[[-90.0, -180.0], [90.0, 180.0]]]
        return payload

    def recv_timeout(self) -> float:
        """Ждём кадр не дольше, чем осталось до пересборки списка."""
        if self._next_resub <= 0:
            return 30.0
        left = self._next_resub - time.monotonic()
        return max(1.0, min(30.0, left))

    def maybe_resubscribe(self, socket):
        """Пересылает подписку, когда список судов изменился.

        Например, судно встало у причала, а другое вышло в море и теперь идёт
        к нашему порту — такие суда поднимаются в списке, и слежение тратит
        слоты на актуальные. Отправка редкая (раз в `resubscribe_seconds`),
        лимит сервиса — одно обновление в секунду на соединение.
        """
        now = time.monotonic()
        if now < self._next_resub:
            return
        self._next_resub = now + self.resubscribe_seconds
        try:
            payload = self.subscription()
        except Exception as error:
            self.log(f"{self.feed_title}: не удалось пересобрать список ({net.brief_error(error)})")
            return
        mmsis = set(payload.get("FiltersShipMMSI") or [])
        if not mmsis:
            return
        if self._sent_mmsis is None:
            # Первая проверка после подключения: подписка уже ушла из run().
            self._sent_mmsis = mmsis
            return
        if mmsis == self._sent_mmsis:
            return
        try:
            socket.send(json.dumps(payload))
        except Exception as error:
            self.log(f"{self.feed_title}: обновление подписки не отправлено ({net.brief_error(error)})")
            return
        added = len(mmsis - self._sent_mmsis)
        dropped = len(self._sent_mmsis - mmsis)
        self._sent_mmsis = mmsis
        self.log(f"{self.feed_title}: список обновлён — {len(mmsis)} судов "
                 f"(+{added}, −{dropped}).")


# --------------------------------------------------------------- снимок района

def ports_bbox(ports, margin=0.35, max_area=95.0):
    """Прямоугольник вокруг портов наблюдения: (юг, запад, север, восток).

    Анонимный доступ Open Waters ограничен 100 кв. градусами, поэтому район
    снимка считается именно по портам, а не по всей акватории подписки.
    """
    lats, lons = [], []
    for port in ports or []:
        try:
            lats.append(float(port["lat"]))
            lons.append(float(port["lon"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not lats:
        return None
    south, north = min(lats) - margin, max(lats) + margin
    west, east = min(lons) - margin, max(lons) + margin
    height = north - south
    width = east - west
    if height * width > max_area and height > 0:
        # слишком большой район — сужаем, чтобы запрос не был отклонён
        scale = (max_area / (height * width)) ** 0.5
        center_lat, center_lon = (south + north) / 2, (west + east) / 2
        south, north = center_lat - height * scale / 2, center_lat + height * scale / 2
        west, east = center_lon - width * scale / 2, center_lon + width * scale / 2
    return (round(south, 3), round(west, 3), round(north, 3), round(east, 3))


def tile_boxes(boxes, max_area=90.0):
    """Делит районы подписки на части ≤ max_area кв. градусов.

    Анонимный доступ Open Waters отказывает в районе больше 100 кв. градусов,
    поэтому большой район нарезается на полосы и запрашивается по частям.
    """
    tiles = []
    for box in boxes or []:
        try:
            (lat1, lon1), (lat2, lon2) = box
            south, north = sorted((float(lat1), float(lat2)))
            west, east = sorted((float(lon1), float(lon2)))
        except (TypeError, ValueError):
            continue
        height, width = north - south, east - west
        if height <= 0 or width <= 0:
            continue
        parts = max(1, math.ceil((height * width) / float(max_area)))
        if width >= height:
            step = width / parts
            for index in range(parts):
                tiles.append((south, west + index * step, north, west + (index + 1) * step))
        else:
            step = height / parts
            for index in range(parts):
                tiles.append((south + index * step, west, south + (index + 1) * step, east))
    return tiles


def parse_seen(value):
    """Время последнего сообщения из снимка: «2026-10-31T13:17:49Z» или ISO."""
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    return moment


def snapshot_event(feature, max_age_hours=6.0):
    """GeoJSON-объект снимка → событие позиции (или None, если данные устарели)."""
    if not isinstance(feature, dict):
        return None
    props = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    coords = geometry.get("coordinates") or []
    if len(coords) < 2:
        return None
    try:
        lon, lat = float(coords[0]), float(coords[1])
    except (TypeError, ValueError):
        return None
    mmsi = props.get("mmsi") or feature.get("id")
    if not mmsi:
        return None
    moment = parse_seen(props.get("seen") or props.get("timestamp"))
    if moment is None:
        return None
    if max_age_hours and (datetime.now() - moment).total_seconds() > float(max_age_hours) * 3600:
        return None
    heading = props.get("heading")
    try:
        heading = int(heading)
    except (TypeError, ValueError):
        heading = None
    if heading is not None and not 0 <= heading <= 359:
        heading = None
    # Снимок отдаёт не только точку: в свойствах есть назначение, IMO,
    # позывной, тип и размеры — это те же поля, что приходят в статике AIS.
    # Раньше они выбрасывались, и дальние суда оставались безымянными.
    type_code = props.get("type")
    try:
        type_code = int(type_code)
    except (TypeError, ValueError):
        type_code = None
    event = {
        "kind": "position",
        "mmsi": str(mmsi).strip().zfill(9),
        "lat": lat,
        "lon": lon,
        "sog": to_float(props.get("sog")),
        "cog": to_float(props.get("cog")),
        "heading": heading,
        "name": clean_text(props.get("name") or props.get("shipname")),
        "destination": clean_text(props.get("destination")),
        "at": moment,
        "source": "snapshot",
    }
    # паспорт из того же ответа — отдельным событием, чтобы база дополнилась
    static = {
        "kind": "static",
        "mmsi": event["mmsi"],
        "lat": lat,
        "lon": lon,
        "name": event["name"],
        "destination": event["destination"],
        "imo": clean_text(props.get("imo")),
        "callsign": clean_text(props.get("callsign")),
        "type_code": type_code,
        "length_m": to_float(props.get("length")),
        "beam_m": to_float(props.get("beam")),
        "draft": to_float(props.get("draught")),
        "source": "snapshot",
    }
    if static["name"] or static["destination"] or static["imo"] or type_code is not None:
        event["static"] = static
    return event


class SnapshotFeed(threading.Thread):
    """Периодический снимок всех известных судов района (REST, без ключа).

    Живой веб-сокет присылает только свежие сообщения: судно, стоящее в порту
    и передающее раз в несколько минут, может не попасть в кадр, а после обрыва
    связи карта пустеет. Снимок закрывает оба случая — он отдаёт последнюю
    известную позицию каждого судна района.
    """

    feed_title = "Снимок района (REST, без ключа)"

    def __init__(self, bboxes, on_event, log, stop_event, interval_minutes=10,
                 max_age_hours=6.0, name="ais-snapshot"):
        super().__init__(daemon=True, name=name)
        if isinstance(bboxes, tuple) and len(bboxes) == 4:
            bboxes = [bboxes]
        self.bboxes = list(bboxes or [])
        self.on_event = on_event
        self.log = log or (lambda message: None)
        self.stop_event = stop_event
        self.interval_minutes = max(1.0, float(interval_minutes or 10))
        self.max_age_hours = float(max_age_hours or 6.0)
        self.connected = False
        self.events = 0
        self.last_error = ""
        self.connected_since = None
        self.last_ships = 0
        self.last_stale = 0
        # первый ответ и внеочередное обновление — для обновления при открытии
        self.first_done = threading.Event()
        self._wake = threading.Event()

    def wake(self):
        """Взять свежий снимок района сейчас, не дожидаясь интервала."""
        self._wake.set()

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.fetch_once()
            finally:
                self.first_done.set()
            self._wake.wait(self.interval_minutes * 60)
            self._wake.clear()
            if self.stop_event.is_set():
                break
        self.connected = False

    def fetch_once(self) -> int:
        if not self.bboxes:
            self.last_error = "не задан район наблюдения"
            return 0
        try:
            import requests  # noqa: F401  (проверка наличия библиотеки)
        except ImportError:
            self.last_error = "не установлена библиотека requests"
            self.log("Снимок района: не установлена requests — выполните pip install -r requirements.txt")
            return 0

        ships = stale = 0
        failed = None
        for box in self.bboxes:
            query = ",".join(f"{value:.3f}" for value in box)
            try:
                response = openwaters_get(SNAPSHOT_URL, params={"bbox": query},
                                          timeout=25)
                if response.status_code == 429:
                    failed = ("снимок района: Open Waters ограничил частоту "
                              "запросов (HTTP 429), ждём")
                    continue
                response.raise_for_status()
                data = response.json()
            except Exception as error:  # сеть, лимит, формат — просто ждём следующий цикл
                failed = f"снимок района недоступен: {net.brief_error(error)}"
                continue
            features = data.get("features") if isinstance(data, dict) else None
            if not isinstance(features, list):
                failed = "снимок района: неожиданный ответ сервера"
                continue
            for feature in features:
                event = snapshot_event(feature, self.max_age_hours)
                if not event:
                    stale += 1
                    continue
                ships += 1
                self.events += 1
                static = event.pop("static", None)
                self.on_event(event)
                # паспорт из того же ответа: назначение, IMO, тип, размеры
                if static:
                    self.on_event(static)

        if failed and not ships:
            self.connected = False
            if failed != self.last_error:
                self.last_error = failed
                if not self.stop_event.is_set():
                    self.log(failed)
            return 0

        self.connected = True
        self.connected_since = self.connected_since or datetime.now()
        self.last_error = failed or ""
        self.last_ships = ships
        self.last_stale = stale
        tail = f", устаревших пропущено {stale}" if stale else ""
        if len(self.bboxes) <= 2:
            boxes_text = " + ".join(", ".join(f"{value:.2f}" for value in box)
                                    for box in self.bboxes)
        else:
            boxes_text = f"{len(self.bboxes)} прямоугольников, включая дальние районы"
        self.log(f"Снимок района ({boxes_text}): судов {ships}{tail}.")
        return ships


# ---------------------------------------------------- история трека и стоянки

TRACK_URL = "https://ais.openwaters.io/v1/vessels/{mmsi}/track"


def parse_track(data) -> list:
    """GeoJSON-трек (LineString + times/sog) → список точек с временем."""
    if not isinstance(data, dict):
        return []
    coords = (data.get("geometry") or {}).get("coordinates") or []
    props = data.get("properties") or {}
    times = props.get("times") or []
    sogs = props.get("sog") or []
    points = []
    for index, coord in enumerate(coords):
        if not isinstance(coord, (list, tuple)) or len(coord) < 2:
            continue
        try:
            lon, lat = float(coord[0]), float(coord[1])
        except (TypeError, ValueError):
            continue
        moment = parse_seen(times[index]) if index < len(times) else None
        if moment is None:
            continue
        sog = to_float(sogs[index]) if index < len(sogs) else None
        points.append({"at": moment, "lat": lat, "lon": lon, "sog": sog})
    points.sort(key=lambda point: point["at"])
    return points


def snapshot_near(lat, lon, delta=2.0, timeout=25, max_age_hours=6.0):
    """Свежие позиции Open Waters в маленьком прямоугольнике вокруг точки.

    Для принудительного обновления одного судна: полный снимок района
    большой, а точечный запрос отдаёт только округу и отвечает быстро.
    """
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return []
    box = (lat - delta, lon - delta, lat + delta, lon + delta)
    query = ",".join(f"{value:.3f}" for value in box)
    try:
        response = openwaters_get(SNAPSHOT_URL, params={"bbox": query},
                                  timeout=timeout)
        response.raise_for_status()
        data = response.json()
    except Exception:
        return []
    features = data.get("features") if isinstance(data, dict) else None
    events = []
    for feature in features or []:
        event = snapshot_event(feature, max_age_hours)
        if event:
            events.append(event)
    return events


VESSEL_URL = "https://ais.openwaters.io/v1/vessels/{mmsi}"


def vessel_payload(feature) -> dict | None:
    """Одна запись GeoJSON от Open Waters → позиция и паспорт судна."""
    if not isinstance(feature, dict):
        return None
    props = feature.get("properties") or {}
    coords = (feature.get("geometry") or {}).get("coordinates") or []
    if len(coords) < 2:
        return None
    try:
        lat, lon = float(coords[1]), float(coords[0])
    except (TypeError, ValueError):
        return None
    mmsi = str(props.get("mmsi") or props.get("MMSI") or feature.get("id") or "").strip()
    return {"mmsi": mmsi,
            "lat": lat, "lon": lon,
            "sog": props.get("sog"), "cog": props.get("cog"),
            "seen": props.get("seen"), "near": props.get("near"),
            "name": props.get("name"), "destination": props.get("destination"),
            "eta": props.get("eta"), "draught": props.get("draught"),
            "imo": props.get("imo"), "callsign": props.get("callsign"),
            "length": props.get("length"), "beam": props.get("beam")}


def fetch_vessel(mmsi, timeout=20) -> dict | None:
    """Последняя известная позиция и паспорт судна — Open Waters, без ключа.

    Возвращает {lat, lon, sog, cog, seen, near, name, destination, eta,
    draught, imo, callsign, length, beam} либо None, если судна нет в базе
    источника (404) или он недоступен.
    """
    try:
        response = openwaters_get(VESSEL_URL.format(mmsi=mmsi), timeout=timeout)
    except Exception:
        return None
    if response.status_code != 200:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    found = vessel_payload(body)
    if not found:
        return None
    found.pop("mmsi", None)
    return found


def fetch_vessels(mmsis, timeout=25) -> list:
    """Позиции и паспорта пачки судов одним запросом: до 10 MMSI за раз.

    Один запрос на десять судов вместо десяти запросов — так координаты
    обновляются у всех сразу и не выбирают лимит сайта (120 в минуту).
    """
    ids = [str(m).strip() for m in (mmsis or []) if str(m or "").strip().isdigit()]
    if not ids:
        return []
    try:
        response = openwaters_get(SNAPSHOT_URL,
                                  params={"mmsi": ",".join(ids[:OPENWATERS_BATCH])},
                                  timeout=timeout)
    except Exception:
        return []
    if response.status_code != 200:
        return []
    try:
        data = response.json()
    except ValueError:
        return []
    features = data.get("features") if isinstance(data, dict) else None
    result = []
    for feature in features or []:
        found = vessel_payload(feature)
        if found and found.get("mmsi"):
            result.append(found)
    return result


def fetch_track(mmsi, timeout=25) -> list:
    """История трека судна за сутки — Open Waters, без ключа."""
    response = openwaters_get(TRACK_URL.format(mmsi=mmsi), timeout=timeout)
    response.raise_for_status()
    return parse_track(response.json())


def stays_from_track(points, ports, min_hours=0.25, gap_minutes=180):
    """Стоянки судна в наших портах по истории трека.

    Точки трека, попавшие в геозону порта, складываются в визит: время входа —
    первая такая точка, время выхода — последняя. Пропуск в данных больше
    gap_minutes закрывает визит, чтобы «дырка» в треке не превращалась
    в многодневную стоянку.
    """
    if not points or not ports:
        return []
    stays = []
    current = None
    for point in points:
        port = geo.port_at(point["lat"], point["lon"], ports)
        name = port["name"] if port else None
        if current and name == current["port"]:
            if (point["at"] - current["last"]).total_seconds() > gap_minutes * 60:
                stays.append(current)
                current = None
            else:
                current["last"] = point["at"]
                continue
        if current:
            stays.append(current)
            current = None
        if name:
            current = {"port": name, "first": point["at"], "last": point["at"]}
    if current:
        stays.append(current)

    now = datetime.now()
    result = []
    for stay in stays:
        hours = (stay["last"] - stay["first"]).total_seconds() / 3600
        if hours < min_hours:
            continue
        # «стоит сейчас», только если последняя точка совсем свежая
        ongoing = (now - stay["last"]).total_seconds() < 90 * 60
        result.append({
            "port": stay["port"],
            "entered_at": stay["first"],
            "left_at": None if ongoing else stay["last"],
            "hours": hours,
            "ongoing": ongoing,
        })
    return result
