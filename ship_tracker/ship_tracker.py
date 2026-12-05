"""Ship Tracker — рабочее приложение наблюдения за судами по живому AIS.

Данные: AISStream (бесплатный ключ, регистрация через GitHub) в районе
северо-западного Причерноморья, Дуная и Днестровско-Днепровского лимана:
Измаил, Вилково, Затока, Черноморск, Одесса, Южный, Очаков.

Что делает:
  * принимает поток AIS по веб-сокету и складывает суда, позиции и визиты в SQLite;
  * сам определяет порт отправления по геозонам портов (AIS его не передаёт);
  * считает целью танкер (AIS Type 80–89), который идёт в наш порт
    и вышел из одного из портов отправления из настроек;
  * присылает алерт в Telegram и показывает его в окне;
  * рисует радар: порты, суда, курс, трек выбранного судна.

Запуск с окном:
    python ship_tracker.py

Без окна (фоном, без интерфейса):
    python ship_tracker.py --headless --minutes 60

Настройки: data/config.json, база: data/ship_tracker.db.
"""

import argparse
import concurrent.futures
import math
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path

APP_DIR = (Path(sys.executable).resolve().parent
           if getattr(sys, "frozen", False) else Path(__file__).resolve().parent)
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# Версия видна в заголовке окна и на вкладке «Подключение»: так сразу ясно,
# запущена ли текущая копия или где-то лежит старая сборка.
APP_VERSION = "2026.12.90"
# Открытая карточка сама перезапрашивает источники по своему судну: не чаще.
AUTO_REFRESH_SECONDS = 60.0

import ais_feed
import analysis
import cargo
import core as core_module
import flags
import forecast
import geo
import metrics
import net
import photos
import portcalls
import services_feed
import watch
from core import (AppError, CONFIG_PATH, DATA_DIR, DB_PATH, RadarCore,
                  duration_text, fmt_moment, fmt_number, fmt_tons, load_config, span_text,
                  norm, parse_chat_ids, port_matches, save_config, send_telegram, split_list,
                  telegram_call)
from store import Store, parse_iso

# Все HTTP-запросы повторяются при обрывах DNS и TLS: разовый сбой сети
# больше не выглядит как отказ сервиса и не даёт ложную «ошибку».
net.install()

AIRSTREAM_SITE = "https://aisstream.io"

# Кэш фото судов: скачивается один раз и остаётся на диске.
PHOTO_DIR = DATA_DIR / "photos"

# Подпись «любой порт» в сторожевом правиле: следить за ближайшим из наших.
WATCH_ANY_PORT = "любой порт"

# Поля с ключами API тех сервисов, которым они нужны.
SERVICE_KEY_FIELDS = {"vf": "var_vf_key", "vfa": "var_vf_key",
                      "mt": "var_mt_key", "mst": "var_mst_key",
                      "gfw": "var_gfw_token", "dat": "var_dat_key",
                      "aishub": "var_aishub_key", "sn": "var_sn_key"}

# Дополнительные подключения: название, ключ настройки, описание и сайт с ключом.
SERVICE_BLOCKS = [
    ("VesselFinder", "vf", "API по ключу: LiveData — только по подписке"),
    ("VesselFinder: ожидаемые прибытия", "vfa",
     "суда с нашим портом в Destination — по кредитам, 5 за запись"),
    ("MarineTraffic", "mt", "живой API по ключу, район задаётся в кабинете"),
    ("MyShipTracking", "mst", "триал 2000 кредитов: расширенные данные по нашим судам"),
    ("Digitraffic", "dt", "открытые данные Финляндии, только Балтика"),
    ("Goradar", "gor", "бесплатно, без ключа: карта судов района"),
    ("MarineTraffic.live", "mlive", "бесплатно, без ключа: карта судов района"),
    ("Ship Radar 24: карточки", "srd",
     "бесплатно, без ключа: тип, осадка, размеры и назначение судов"),
    ("ShipFinder: координаты в моменте", "sfp",
     "бесплатно, без ключа: позиция, курс и рейс по MMSI"),
    ("AIS-catcher: ожидаемые прибытия", "aci",
     "бесплатно, без ключа: суда, идущие в наши порты"),
    ("Global Fishing Watch", "gfw",
     "бесплатный токен: профиль, разрывы AIS и порты заходов"),
    ("Datalastic", "dat",
     "API по ключу: позиция и рейс по MMSI, 1 кредит за судно"),
    ("AISHub", "aishub",
     "логин участника: позиции района, доступ за свой поток NMEA"),
    ("Maritime Optima: карточки", "mo",
     "бесплатно, без ключа: флаг, тип, постройка, размеры, осадка, позывной"),
    ("ShipAtlas: рейс судна", "sa",
     "бесплатно, без ключа: куда идёт, район, статус и свежесть AIS"),
    ("MarineLink: справочник", "mlink",
     "бесплатно, без ключа: тип судна по спискам справочника"),
    ("ShipNext: каталог судов", "sn",
     "токен аккаунта shipnext.com: каталог судов и их данные"),
]

# Все подключения, с которыми работает программа, по группам: на вкладке
# «Подключение» они идут в этом порядке, чтобы платные и бесплатные не путались.
CONNECTION_SECTIONS = (
    ("Сервисы по ключу API",
     "включаются галочкой: без ключа сервис не отвечает, ключ вводится в его блоке",
     ("vf", "vfa", "mt", "mst", "dat", "aishub", "gfw", "sn")),
    ("Бесплатные сервисы без ключа",
     "работают сразу после включения галочки, ключ не нужен",
     ("srd", "mlive", "gor", "aci", "dt", "sfp", "mo", "sa", "mlink")),
)

SERVICE_SITES = {
    "vf": ("vesselfinder.com", "https://www.vesselfinder.com/"),
    "vfa": ("API VesselFinder", "https://api.vesselfinder.com/expectedarrivals.html"),
    "mt": ("marinetraffic.com", "https://www.marinetraffic.com/"),
    "mst": ("myshiptracking.com", "https://www.myshiptracking.com/"),
    "dt": ("digitraffic.fi", "https://www.digitraffic.fi/en/marine-traffic/"),
    "gor": ("goradar.ru", "https://goradar.ru/"),
    "mlive": ("marinetraffic.live", "https://marinetraffic.live/"),
    "srd": ("карточки судов marinetraffic.live", "https://marinetraffic.live/"),
    "sfp": ("shipfinder.com", "https://www.shipfinder.com/"),
    "aci": ("AIS-catcher", "https://www.aiscatcher.org/port/UAIZM?tab=expected"),
    "gfw": ("Global Fishing Watch API", "https://globalfishingwatch.org/our-apis/"),
    "dat": ("Datalastic API", "https://datalastic.com/ais-data-api/"),
    "aishub": ("AISHub", "https://www.aishub.net/join-us"),
    "mo": ("maritimeoptima.com", "https://maritimeoptima.com/public/"),
    "sa": ("ShipAtlas (Maritime Optima)", "https://maritimeoptima.com/public/"),
    "mlink": ("справочник судов marinelink",
              "http://directory.marinelink.com/ships/"),
    "sn": ("shipnext.com", "https://shipnext.com/"),
}


def service_key_var(app, key):
    """Переменная Tk с ключом API сервиса или None, если ключ не нужен."""
    name = SERVICE_KEY_FIELDS.get(key)
    return getattr(app, name, None) if name else None


def service_key_value(app, key) -> str:
    """Значение ключа сервиса с учётом общих ключей (у vfa ключ от vf)."""
    var = service_key_var(app, key)
    value = (var.get() or "").strip() if var is not None else ""
    if not value and key == "vfa":
        vf = getattr(app, "var_vf_key", None)
        value = (vf.get() or "").strip() if vf is not None else ""
    return value


# --------------------------------------------------------------------- утилиты

def console_log(message: str):
    line = f"[{datetime.now():%H:%M:%S}] {message}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        print(line.encode(encoding, "replace").decode(encoding, "replace"), flush=True)


def open_folder(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(str(path))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def clean_key(text) -> str:
    """Ключ из буфера обмена: без пробелов, переводов строк и невидимых символов.

    Копирование со страницы часто тянет за собой пробел, перевод строки или
    невидимый символ — из-за них ключ выглядит правильным, но не принимается.
    """
    if not text:
        return ""
    parts = [part for part in str(text).split() if part.strip()]
    if not parts:
        return ""
    candidate = max(parts, key=len)
    cleaned = "".join(ch for ch in candidate if ch.isprintable() and not ch.isspace())
    return cleaned[:200]


def parse_bboxes(text: str) -> list:
    """«44.05, 27.55, 45.95, 29.35; ...» → [[[s, w], [n, e]], ...] для AISStream."""
    boxes = []
    for chunk in (text or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = [part for part in chunk.replace(",", " ").split() if part]
        if len(parts) != 4:
            raise AppError("Район задаётся четырьмя числами: юг, запад, север, восток.")
        try:
            south, west, north, east = (float(part) for part in parts)
        except ValueError:
            raise AppError(f"В районе «{chunk}» не числа.")
        if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
            raise AppError(f"Район «{chunk}»: нужно юг < север и запад < восток.")
        boxes.append([[south, west], [north, east]])
    if not boxes:
        raise AppError("Не задан район подписки.")
    return boxes


def format_bboxes(boxes) -> str:
    chunks = []
    for box in boxes or []:
        try:
            (south, west), (north, east) = box
        except (ValueError, TypeError):
            continue
        chunks.append(f"{south:g}, {west:g}, {north:g}, {east:g}")
    return "; ".join(chunks)


def parse_ports(text: str) -> list:
    """Строки «ГАЛАЦ; 45.4353; 28.0081; 7» → список геозон."""
    ports = []
    for number, line in enumerate((text or "").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.replace(",", ";").split(";") if part.strip()]
        if len(parts) < 4:
            raise AppError(f"Строка {number}: нужно «ИМЯ; широта; долгота; радиус_км».")
        try:
            lat, lon, radius = float(parts[1]), float(parts[2]), float(parts[3])
        except ValueError:
            raise AppError(f"Строка {number}: широта, долгота и радиус должны быть числами.")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180) or radius <= 0:
            raise AppError(f"Строка {number}: проверьте координаты и радиус.")
        ports.append({
            "name": norm(parts[0]),
            "label": parts[0],
            "lat": lat,
            "lon": lon,
            "radius_km": radius,
        })
    if not ports:
        raise AppError("Нужен хотя бы один порт с геозоной.")
    return ports


def format_ports(ports) -> str:
    lines = []
    for port in ports or []:
        lines.append(f"{port.get('name')}; {port.get('lat')}; {port.get('lon')}; "
                     f"{port.get('radius_km')}")
    return "\n".join(lines)


# ---------------------------------------------------------------- холст радара

class RadarCanvas:
    def __init__(self, tk, parent, config, on_select, request_redraw, store=None):
        self.tk = tk
        self.config = config
        self.on_select = on_select
        self.request_redraw = request_redraw
        self.store = store
        self.canvas = tk.Canvas(parent, bg="#061018", highlightthickness=0,
                                width=800, height=560)
        self.center_lat, self.center_lon, self.span = self._initial_view()
        self.selected = None
        self.show_tracks = True
        self.show_forecast = True
        # Устаревшие позиции по умолчанию не рисуются: точки, которым больше
        # stale_minutes, кучкой висят у причалов и на рейдах и мешают смотреть
        # свежую обстановку. Включить их можно галочкой «устаревшие».
        self.show_stale = False
        self.targets_only = False
        self.schematic_view = False
        self.track = []
        self._forecast_cache = {}
        self._hits = []
        self._press = None
        self._press_geo = None

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_motion)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-4>", lambda event: self.zoom(1.2))
        self.canvas.bind("<Button-5>", lambda event: self.zoom(1 / 1.2))
        self.canvas.bind("<Configure>", lambda event: self.request_redraw())
        self.canvas.bind("<Double-Button-1>", lambda event: self.fit_all())

    # -- вид
    def _initial_view(self):
        """Стартовый вид — по нашим портам, а не по всему району AIS.

        В настройках район может быть задан широко (вся акватория Чёрного
        моря), и тогда масштаб выходил в 17–18°: вместо портов на экране была
        почти вся карта, а суда — горсткой точек в углу. Считаем рамку по
        портам наблюдения: Измаил, Вилково, Затока, Черноморск, Одесса,
        Южный, Очаков.
        """
        points = []
        for port in self.config.get("ports") or []:
            try:
                points.append((float(port["lat"]), float(port["lon"])))
            except (KeyError, TypeError, ValueError):
                continue
        if points:
            lats = [lat for lat, _ in points]
            lons = [lon for _, lon in points]
            # снизу запас больше: суда у Измаила и Вилково стоят ниже портов
            lat_lo, lat_hi = min(lats) - 0.38, max(lats) + 0.15
            lon_lo, lon_hi = min(lons) - 0.45, max(lons) + 0.45
            center_lat = (lat_lo + lat_hi) / 2
            center_lon = (lon_lo + lon_hi) / 2
            cos_lat = max(0.05, math.cos(math.radians(center_lat)))
            # ширина в градусах; по высоте помещается span * height / (width * cos)
            span = max(lon_hi - lon_lo,
                       (lat_hi - lat_lo) * 900 / (575 * cos_lat))
            return center_lat, center_lon, max(0.4, min(25.0, span))
        boxes = self.config.get("bounding_boxes") or geo.DEFAULT_BOUNDING_BOXES
        try:
            (south, west), (north, east) = boxes[0]
        except (ValueError, TypeError, IndexError):
            south, west, north, east = 44.05, 27.55, 45.95, 29.35
        span = max(0.2, (east - west) * 1.12)
        return (south + north) / 2, (west + east) / 2, span

    def fit_all(self):
        self.center_lat, self.center_lon, self.span = self._initial_view()
        # следующий кадр уточнит вид по реальному размеру холста
        self._view_ready = False
        self.request_redraw()

    def fit_ports(self, width, height):
        """Вид по портам наблюдения с точным учётом размера холста.

        Ширина задаётся в градусах долготы, а по высоте помещается
        `span * height / (width * cos широты)` градусов широты — поэтому
        запас по широте считается отдельно, иначе суда у Измаила (они южнее
        порта) обрезались нижним краем карты.
        """
        points = []
        for port in self.config.get("ports") or []:
            try:
                points.append((float(port["lat"]), float(port["lon"])))
            except (KeyError, TypeError, ValueError):
                continue
        if not points:
            return
        lats = [lat for lat, _ in points]
        lons = [lon for _, lon in points]
        lat_lo, lat_hi = min(lats) - 0.38, max(lats) + 0.15
        lon_lo, lon_hi = min(lons) - 0.45, max(lons) + 0.45
        self.center_lat = (lat_lo + lat_hi) / 2
        self.center_lon = (lon_lo + lon_hi) / 2
        cos_lat = max(0.05, math.cos(math.radians(self.center_lat)))
        self.span = max(lon_hi - lon_lo,
                        (lat_hi - lat_lo) * max(1.0, width) /
                        max(1.0, height * cos_lat))
        self.span = max(0.4, min(25.0, self.span))

    def zoom(self, factor):
        self.span = max(0.04, min(25.0, self.span / factor))
        self.request_redraw()

    def projector(self):
        width = self.canvas.winfo_width() or 900
        height = self.canvas.winfo_height() or 560
        return geo.Projector(width, height, self.center_lat, self.center_lon, self.span)

    def select(self, mmsi):
        self.selected = mmsi
        self.request_redraw()

    def focus_on(self, lat, lon):
        """Центрирует карту на судне, если оно сейчас вне видимой области.

        Так судно, выбранное в любой вкладке (в том числе далеко у Босфора),
        сразу оказывается в кадре, а не «выбрано, но не видно».
        """
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            return
        width = self.canvas.winfo_width() or 900
        height = self.canvas.winfo_height() or 560
        try:
            x, y = self.projector().to_screen(lat, lon)
        except Exception:
            x, y = None, None
        inside = (x is not None and 40 <= x <= width - 40
                  and 40 <= y <= height - 40)
        if not inside:
            self.center_lat, self.center_lon = lat, lon

    # -- мышь
    def _on_press(self, event):
        self._press = (event.x, event.y)
        self._press_geo = self.projector().to_geo(event.x, event.y)

    def _on_motion(self, event):
        if not self._press or not self._press_geo:
            return
        if abs(event.x - self._press[0]) < 3 and abs(event.y - self._press[1]) < 3:
            return
        width = self.canvas.winfo_width() or 900
        height = self.canvas.winfo_height() or 560
        projector = self.projector()
        lat_g, lon_g = self._press_geo
        self.center_lon = lon_g - (event.x - width / 2) / projector.px_per_km / (
            111.32 * projector.cos_lat)
        self.center_lat = lat_g + (event.y - height / 2) / projector.px_per_km / 111.32
        self.center_lat = max(-85.0, min(85.0, self.center_lat))
        self.center_lon = max(-180.0, min(180.0, self.center_lon))
        self.request_redraw()

    def _on_release(self, event):
        moved = self._press and (abs(event.x - self._press[0]) > 3
                                 or abs(event.y - self._press[1]) > 3)
        if not moved:
            mmsi = self.pick(event.x, event.y)
            self.selected = mmsi
            self.on_select(mmsi)
            self.request_redraw()
        self._press = None
        self._press_geo = None

    def _on_wheel(self, event):
        self.zoom(1.2 if event.delta > 0 else 1 / 1.2)

    def pick(self, x, y):
        best = None
        for hit_x, hit_y, mmsi in self._hits:
            distance = ((hit_x - x) ** 2 + (hit_y - y) ** 2) ** 0.5
            if distance <= 14 and (best is None or distance < best[0]):
                best = (distance, mmsi)
        return best[1] if best else None

    def fit_vessels(self, vessels, margin=1.25):
        """Показать сразу весь список судов — даже самых далёких.

        В режиме «только цели» важны и те цели, что идут к нам через всё
        Чёрное и Средиземное море: без общего масштаба они оставались за краем
        экрана и выпадали из вида.
        """
        lats, lons = [], []
        for vessel in vessels or []:
            lat, lon = vessel.get("lat"), vessel.get("lon")
            if lat is None or lon is None:
                continue
            try:
                lats.append(float(lat))
                lons.append(float(lon))
            except (TypeError, ValueError):
                continue
        if not lats:
            return
        self.center_lat = (min(lats) + max(lats)) / 2
        self.center_lon = (min(lons) + max(lons)) / 2
        cos_lat = max(0.05, math.cos(math.radians(self.center_lat)))
        width_deg = (max(lons) - min(lons)) * margin
        height_deg = (max(lats) - min(lats)) * margin
        # больше 8° показывать смысла нет: суда превращаются в точку у порта
        self.span = max(0.04, min(8.0, max(width_deg, height_deg / cos_lat)))
        self.request_redraw()

    # -- отрисовка
    def draw(self, vessels, target_mmsi, traffic=None, allowed_mmsi=None,
             approach_mmsi=None):
        canvas = self.canvas
        canvas.delete("all")
        # Get canvas size; if 1x1 (before window mapping), use default
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width <= 1:
            width = 800
        if height <= 1:
            height = 560
        if width < 20 or height < 20:
            return
        if not getattr(self, "_view_ready", False):
            # первый кадр после запуска: вид по портам под реальный размер окна
            self._view_ready = True
            self.fit_ports(width, height)
        projector = geo.Projector(width, height, self.center_lat, self.center_lon, self.span)
        self._draw_grid(projector, width, height)
        # легенда живёт внизу слева: фон рисуем сразу, чтобы подписи судов
        # и портов на него не заезжали
        boxes = [self._draw_legend_background(width, height)]
        self._draw_ports(projector, width, height, boxes)
        self._draw_forecasts(projector, vessels)
        self._draw_track(projector)
        self._hits = []
        now = datetime.now()
        drawn = 0
        faded = 0
        stale_count = 0
        stale_drawn = 0
        stale_hidden = 0
        for vessel in vessels:
            lat, lon = vessel.get("lat"), vessel.get("lon")
            # На карту попадают только суда с реальной позицией. Суда без
            # координат (список AIS-catcher) видны в таблицах и карточке,
            # но точкой у порта их не рисуем — иначе вокруг порта клубок.
            if lat is None or lon is None:
                continue
            is_target = vessel["mmsi"] in target_mmsi
            is_selected = vessel["mmsi"] == self.selected
            # «Только цели»: на карте остаются лишь суда, связанные с нашими
            # портами (на любом расстоянии) — список приходит из App.
            # Выбранное вручную судно показываем всегда.
            if (self.targets_only and allowed_mmsi is not None
                    and vessel["mmsi"] not in allowed_mmsi and not is_selected):
                continue
            # Возраст — по времени последней ПОЗИЦИИ: паспорт может обновиться
            # сегодня, а точка на карте остаться трёхдневной.
            updated = parse_iso(core_module.position_stamp(vessel))
            age = (now - updated).total_seconds() if updated else None
            # Порог свой у каждого судна: идущему — `stale_minutes`, стоящему
            # в порту или на рейде — `berth_stale_hours` (оно не двигается).
            limit = core_module.stale_hours(vessel, self.config) * 3600.0
            fresh = age is not None and age <= self.stale_seconds()
            stale = age is None or age > limit
            if stale:
                # своих судов немного, и у украинских берегов AIS редкий:
                # давнюю точку рисуем бледной с возрастом, но не выбрасываем
                stale_count += 1
                stale_drawn += 1
            if not fresh:
                # сигнал старый, но судно стоит — точка приглушённая, с возрастом
                faded += 1
            x, y = projector.to_screen(lat, lon)
            if not (-20 <= x <= width + 20 and -20 <= y <= height + 20):
                continue
            drawn += 1
            self._hits.append((x, y, vessel["mmsi"]))
            # Цвета в зависимости от типа и схемatical режима
            is_approach = bool(approach_mmsi and vessel["mmsi"] in approach_mmsi)
            if is_target:
                color, radius = "#ff3b30", 5
            elif is_approach:
                # идёт к нам по курсу, но порта в AIS нет — отдельный цвет
                color, radius = "#39d3ff", 4
            elif ais_feed.is_tanker_code(vessel.get("type_code")):
                color, radius = "#ffd166", 4
            else:
                color, radius = "#7fa8bf", 3
            if self.schematic_view:
                # Схемatical view: более насыщенные, упрощенные цвета
                if color == "#ff3b30": color = "#c62828"
                elif color == "#ffd166": color = "#fb8c00"
                elif color == "#7fa8bf": color = "#42a5f5"
            if not fresh:
                color = "#5d7786"
            if is_selected:
                canvas.create_oval(x - 11, y - 11, x + 11, y + 11, outline="#ffffff", width=2)
            course = vessel.get("cog")
            if course is None:
                course = vessel.get("heading")
            if course is not None:
                angle = math.radians(float(course))
                dx, dy = math.sin(angle), -math.cos(angle)
                canvas.create_line(x, y, x + dx * 14, y + dy * 14, fill=color,
                                   width=1, tags=("vessel",))
            canvas.create_oval(x - radius, y - radius, x + radius, y + radius,
                               fill=color, outline="", tags=("vessel",))
            if not fresh and age is not None:
                canvas.create_text(x + 7, y + 8, anchor="w", fill="#5d7786",
                                   font=("Consolas", 6),
                                   text=f"{age / 3600.0:.0f} ч назад")
            elif is_approach:
                canvas.create_text(x + 7, y + 8, anchor="w", fill="#39d3ff",
                                   font=("Consolas", 6), text="≈ к нам")
            if is_selected:
                # у выбранного судна на карте всегда есть подпись с данными
                self._draw_selected_label(canvas, x, y, vessel, age, fresh)
            elif vessel.get("name") and not self.schematic_view:
                self._draw_vessel_label(canvas, x, y, vessel["name"], stale, boxes)
        # Весь остальной трафик района: мелкие точки, чтобы на карте были все суда.
        shown_traffic = 0
        traffic_hidden = 0
        if traffic:
            known = {str(vessel.get("mmsi")) for vessel in vessels if vessel.get("mmsi")}
            for vessel in traffic:
                mmsi = str(vessel.get("mmsi") or "")
                if not mmsi or mmsi in known:
                    continue
                lat, lon = vessel.get("lat"), vessel.get("lon")
                if lat is None or lon is None:
                    continue
                updated = parse_iso(core_module.position_stamp(vessel))
                if (not self.show_stale and mmsi != self.selected
                        and (not updated
                             or (now - updated).total_seconds() > self.stale_seconds())):
                    traffic_hidden += 1
                    continue
                x, y = projector.to_screen(lat, lon)
                if not (0 <= x <= width and 0 <= y <= height):
                    continue
                color = "#3f6f88" if (vessel.get("sog") or 0) > 0.5 else "#4a4f52"
                canvas.create_oval(x - 1.5, y - 1.5, x + 1.5, y + 1.5,
                                   fill=color, outline="", tags=("traffic",))
                shown_traffic += 1
        targets_count = len(allowed_mmsi) if allowed_mmsi is not None else len(target_mmsi)
        ages = [core_module.position_age_hours(v) for v in vessels if v.get("lat") is not None]
        ages = [age for age in ages if age is not None]
        self._draw_legend(width, height, len(vessels), targets_count, drawn, stale_drawn,
                          len([v for v in vessels if v.get("lat") is None]),
                          traffic=shown_traffic, stale_hidden=stale_hidden,
                          traffic_hidden=traffic_hidden, faded=faded,
                          newest=min(ages) if ages else None,
                          approach=len(approach_mmsi or ()))

    def _draw_selected_label(self, canvas, x, y, vessel, age, fresh):
        """Подпись выбранного судна: имя, ход, назначение, свежесть точки."""
        parts = [str(vessel.get("name") or vessel.get("mmsi") or "")]
        sog = vessel.get("sog")
        if sog is not None:
            try:
                parts.append(f"{float(sog):.1f} уз")
            except (TypeError, ValueError):
                pass
        destination = str(vessel.get("destination") or "").strip()
        if destination:
            parts.append(destination)
        canvas.create_text(x + 9, y - 9, anchor="w", text=" · ".join(parts),
                           fill="#ffffff", font=("Consolas", 8, "bold"))
        if age is not None and not fresh:
            canvas.create_text(x + 9, y + 20, anchor="w",
                               text=f"позиция {age / 3600.0:.1f} ч назад",
                               fill="#ffd166", font=("Consolas", 7))

    def _draw_grid(self, projector, width, height):
        canvas = self.canvas
        # Схемatical view: simpler grid with fewer labels
        if self.schematic_view:
            step = 5.0
            color = "#304050"
            label_color = "#607080"
            font_size = 6
        else:
            step = 0.5
            color = "#0f2430"
            label_color = "#2f5b6e"
            font_size = 7
        for candidate in (5.0, 1.0, 0.5, 0.25, 0.1):
            if self.span / candidate <= 12:
                step = candidate
                break
        lat_top, lon_left = projector.to_geo(0, 0)
        lat_bottom, lon_right = projector.to_geo(width, height)
        start_lat = int(lat_bottom / step) * step
        lat = start_lat
        while lat <= lat_top + step:
            y = projector.to_screen(lat, projector.center_lon)[1]
            if 0 <= y <= height:
                canvas.create_line(0, y, width, y, fill=color)
                if not self.schematic_view or lat % 5 == 0:
                    canvas.create_text(4, y + 6, text=f"{lat:.1f}", anchor="w",
                                       fill=label_color, font=("Consolas", font_size))
            lat += step
        start_lon = int(lon_left / step) * step
        lon = start_lon
        while lon <= lon_right + step:
            x = projector.to_screen(projector.center_lat, lon)[0]
            if 0 <= x <= width:
                canvas.create_line(x, 0, x, height, fill=color)
                if not self.schematic_view or lon % 5 == 0:
                    canvas.create_text(x + 3, height - 10, text=f"{lon:.1f}", anchor="w",
                                       fill=label_color, font=("Consolas", font_size))
            lon += step

    @staticmethod
    def _free_space(x, y, w, h, boxes) -> bool:
        """Не занято ли место под подпись: подписи не должны наезжать друг на друга."""
        for left, top, box_w, box_h in boxes:
            if x < left + box_w and x + w > left and y < top + box_h and y + h > top:
                return False
        return True

    def _draw_vessel_label(self, canvas, x, y, name, stale, boxes):
        """Подпись судна — только если рядом нет другой подписи.

        У причалов Измаила суда стоят вплотную, и раньше имена ложились друг
        на друга нечитаемым клубком.
        """
        text = str(name)[:18]
        width = max(18, len(text) * 5 + 4)
        left, top = x + 7, y - 13
        if not self._free_space(left, top, width, 12, boxes):
            return
        boxes.append((left, top, width, 12))
        canvas.create_text(left, y - 7, text=text, anchor="w",
                           fill="#d7e6ee" if not stale else "#5d7280",
                           font=("Consolas", 7))

    LEGEND_WIDTH = 430
    LEGEND_HEIGHT = 100

    def _legend_rect(self, width, height):
        """Рамка легенды — в левом верхнем углу.

        Там почти всегда пустая вода и суша к северо-западу от Одессы, а внизу
        слева стоят суда у Измаила и Вилково: легенда их закрывала.
        """
        w = min(self.LEGEND_WIDTH, max(200, width - 20))
        h = min(self.LEGEND_HEIGHT, max(60, height - 40))
        return (10, 10, 10 + w, 10 + h)

    def _draw_legend_background(self, width, height):
        left, top, right, bottom = self._legend_rect(width, height)
        self.canvas.create_rectangle(left, top, right, bottom, fill="#0a1a24",
                                     outline="#1d3d4f", tags=("legend",))
        return (left, top, right - left, bottom - top)

    def _draw_ports(self, projector, width=None, height=None, boxes=None):
        canvas = self.canvas
        width = width or (self.canvas.winfo_width() or 800)
        height = height or (self.canvas.winfo_height() or 560)
        for port in self.config.get("ports") or []:
            try:
                x, y = projector.to_screen(port["lat"], port["lon"])
            except (KeyError, TypeError, ValueError):
                continue
            # порт за краем экрана не подписываем: раньше его имя висело
            # в воздухе у границы карты
            if not (-10 <= x <= width + 10 and -10 <= y <= height + 10):
                continue
            radius = max(4.0, projector.km_to_px(float(port.get("radius_km") or 5)))
            label = port.get("name") or ""
            label_w = max(20, len(label) * 6)
            if self.schematic_view:
                canvas.create_oval(x - radius, y - radius, x + radius, y + radius,
                                   outline="#1c6b42", width=2)
                label_x, label_y = x - label_w / 2, y + radius + 1
                if boxes is not None:
                    if not self._free_space(label_x, label_y, label_w, 10, boxes):
                        continue
                    boxes.append((label_x, label_y, label_w, 10))
                canvas.create_text(x, y + radius + 6, text=label,
                                   fill="#607080", font=("Consolas", 6, "bold"))
            else:
                canvas.create_oval(x - radius, y - radius, x + radius, y + radius,
                                   outline="#1f7a52", dash=(3, 3))
                canvas.create_oval(x - 2, y - 2, x + 2, y + 2, fill="#35d08a", outline="")
                label_x, label_y = x - label_w / 2, y - radius - 18
                if boxes is not None:
                    if not self._free_space(label_x, label_y, label_w, 12, boxes):
                        continue
                    boxes.append((label_x, label_y, label_w, 12))
                canvas.create_text(x, y - radius - 8, text=label,
                                   fill="#7fe0b3", font=("Consolas", 8, "bold"))

    def _draw_track(self, projector):
        if not self.show_tracks or len(self.track) < 2:
            return
        points = []
        for point in self.track:
            points.extend(projector.to_screen(point["lat"], point["lon"]))
        if len(points) >= 4:
            self.canvas.create_line(*points, fill="#c8a24a", width=1, smooth=False)

    def _forecast_for(self, vessel):
        """Прогноз маршрута с кэшем: пересчёт только при новых данных AIS."""
        ports = self.config.get("ports") or []
        key = (core_module.position_stamp(vessel), vessel.get("sog"), vessel.get("cog"),
               vessel.get("heading"), vessel.get("destination"),
               forecast.MAX_DAYS, tuple(sorted((p.get("name") or "") for p in ports)))
        mmsi = vessel.get("mmsi")
        cached = self._forecast_cache.get(mmsi)
        if cached and cached[0] == key:
            return cached[1]
        try:
            points = forecast.route(vessel, ports)
        except Exception:
            points = []
        if len(self._forecast_cache) > 5000:
            self._forecast_cache.clear()
        self._forecast_cache[mmsi] = (key, points)
        return points

    def _forecast_ready(self, vessel, allow_stale=False):
        """Стоит ли строить прогноз: судно актуально, в море и куда-то идёт.

        allow_stale — для выбранного судна: раз пользователь кликнул именно по
        нему, прогноз по последним известным данным полезнее, чем ничего.
        """
        if vessel.get("lat") is None or vessel.get("lon") is None:
            return False
        age = core_module.position_age_hours(vessel)
        if not allow_stale and age is not None and age * 3600 > self.stale_seconds():
            return False
        ports = self.config.get("ports") or []
        if ports and geo.port_at(vessel.get("lat"), vessel.get("lon"), ports):
            return False
        try:
            sog = float(vessel.get("sog") or 0)
        except (TypeError, ValueError):
            return False
        if not (forecast.MIN_SPEED_KNOTS <= sog <= 40):
            return False
        if forecast.target_port(vessel, ports) is not None:
            return True
        # нашего порта в назначении нет — строим линию по курсу, но без курса
        # она бессмысленна (стоящее судно и так видно на карте)
        _speed, course, _source = forecast.estimates(vessel)
        return course is not None

    def _draw_forecasts(self, projector, vessels):
        """Прогноз пути до нашего порта — только для выбранного судна.

        Линии у всех судов сразу превращали карту в паутину, поэтому прогноз
        рисуется по клику: выбрали судно — видите его маршрут и время прибытия.
        """
        if not self.show_forecast or not self.selected:
            return
        vessel = next((item for item in vessels
                       if str(item.get("mmsi")) == str(self.selected)), None)
        if not vessel or not self._forecast_ready(vessel, allow_stale=True):
            return
        points = self._forecast_for(vessel)
        if len(points) < 2:
            return
        canvas = self.canvas
        coords = []
        for point in points:
            x, y = projector.to_screen(point["lat"], point["lon"])
            coords.extend((x, y))
        if len(coords) < 4:
            return
        # в наш порт — голубая, по курсу — жёлтая: видно, где прогноз твёрдый,
        # а где это просто продолжение текущего курса
        ports = self.config.get("ports") or []
        to_port = forecast.target_port(vessel, ports) is not None
        color = "#39d3ff" if to_port else "#ffc247"
        text_color = "#8fe6ff" if to_port else "#ffdf9a"
        canvas.create_line(*coords, fill=color, dash=(4, 3), width=2)
        for point in forecast.daily_points(points):
            x, y = projector.to_screen(point["lat"], point["lon"])
            canvas.create_oval(x - 3, y - 3, x + 3, y + 3, outline=color, width=1)
            canvas.create_text(x + 6, y - 6, text=point["label"], anchor="w",
                               fill=text_color, font=("Consolas", 7))
        last = points[-1]
        x, y = projector.to_screen(last["lat"], last["lon"])
        if last.get("arrived"):
            canvas.create_text(x + 8, y + 10,
                               text=f"{last.get('port') or ''} {last['at']:%d.%m %H:%M}",
                               anchor="w", fill=text_color, font=("Consolas", 7))
        else:
            canvas.create_text(x + 8, y + 10,
                               text=f"{last['at']:%d.%m %H:%M} · курс "
                                    f"{forecast.course_text(last.get('course'))}",
                               anchor="w", fill=text_color, font=("Consolas", 7))

    def stale_seconds(self):
        """Через сколько секунд без сообщений судно считается устаревшим."""
        try:
            minutes = float(self.config.get("stale_minutes") or 0)
        except (TypeError, ValueError):
            minutes = 15.0
        if minutes <= 0:
            return float("inf")
        return minutes * 60

    def _draw_legend(self, width, height, vessels, targets, drawn, stale, without_position=0,
                     traffic=0, stale_hidden=0, traffic_hidden=0, faded=0, newest=None,
                     approach=0):
        """Легенда внизу слева, на своей подложке.

        Раньше семь строк мелкого текста лежали прямо на карте в левом верхнем
        углу и закрывали как раз район Измаила с судами.
        """
        left, top, right, bottom = self._legend_rect(width, height)
        fresh = max(0, drawn - faded)
        berth = core_module.berth_stale_hours(self.config)
        limit = self._stale_label() + (f" / {berth:g} ч в порту" if berth else "")
        hidden = stale_hidden + traffic_hidden
        text = (f"на экране: {drawn} из {vessels} · целей: {targets}\n"
                f"свежих: {fresh} · приглушены (старый сигнал): {faded}"
                + (f" · не показано старых: {hidden}" if hidden else "") + "\n")
        if approach:
            text += f"идут к нашим портам по курсу: {approach}\n"
        if newest is not None:
            text += ("последний сигнал AIS в районе: "
                     + (f"{newest * 60:.0f} мин назад" if newest < 1.0 else
                        f"{newest:.1f} ч назад — живых приёмников у наших портов "
                        f"в открытых сетях нет")
                     + "\n")
        if without_position:
            text += f"без позиции (только в списках): {without_position}\n"
        if traffic:
            text += f"трафик района (точки): {traffic}\n"
        text += (f"порог свежести: {limit} · масштаб: {self.span:.2f}° · "
                 f"район: {self.center_lat:.2f}, {self.center_lon:.2f}")
        self.canvas.create_text(left + 8, top + 7, anchor="nw", text=text,
                                fill="#9fc4d6", font=("Consolas", 8))

    def _stale_label(self):
        seconds = self.stale_seconds()
        if seconds == float("inf"):
            return "—"
        return f"{int(round(seconds / 60))} мин"

    def max_age_seconds(self):
        """Сколько позиция ещё считается пригодной для карты.

        Свежие (до `stale_minutes`) рисуются обычными цветами, более старые —
        приглушённо, пока не выйдут за `sea_fresh_hours`; дальше это уже
        «устаревшие», и без галочки их не видно.
        """
        try:
            hours = float(self.config.get("sea_fresh_hours") or 12)
        except (TypeError, ValueError):
            hours = 12.0
        return max(self.stale_seconds(), hours * 3600.0)

    def _age_label(self):
        seconds = self.max_age_seconds()
        if seconds == float("inf"):
            return "—"
        hours = seconds / 3600.0
        return f"{hours:.0f} ч" if hours >= 1 else f"{int(round(seconds / 60))} мин"


# ------------------------------------------------------------------ приложение

class App:
    def __init__(self, tk, ttk, messagebox, root, config, store, config_path):
        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.root = root
        self.config = config
        self.store = store
        self.config_path = Path(config_path)
        self.events = queue.Queue()
        self.selected = None
        self.core = RadarCore(config, store, log=self.log, on_alert=self.on_alert)
        self.core.on_service_status = self._on_service_status
        # когда источники ответили на стартовое обновление — обновить экран
        self.core.on_refresh = lambda: self.events.put(("refresh", None))
        # бот Telegram — отдельный процесс telegram_bot/bot.py, поднимается при старте
        self.bot_process = None
        self._targets = {}
        self._banner_job = None
        self._key_checking = False
        self._photo_image = None
        self._photo_for = None

        self.root.title(f"Ship Tracker — версия {APP_VERSION}")
        self.root.geometry("1240x820")
        self.root.minsize(1000, 680)

        self.build()
        self.enable_clipboard()
        self.core.start()
        self.start_photos_auto()
        self.start_bot()
        self.root.after(250, self.drain)
        self.root.after(600, self.fast_tick)
        self.root.after(2500, self.slow_tick)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        # Ошибка в обработчике кнопки не должна молча убивать окно:
        # раньше приложение просто исчезало, а в журнале не было причины.
        self.root.report_callback_exception = self._log_callback_exception
        if not (config.get("api_key") or "").strip():
            self.log("Ключ AISStream не задан: откройте вкладку «Подключение» и вставьте ключ "
                     "(бесплатно на aisstream.io).")

    # -- журнал и события из фоновых потоков
    def log(self, message):
        self.events.put(("log", message))

    def on_alert(self, alert):
        self.events.put(("alert", alert))

    def drain(self):
        self.drain_once()
        self.root.after(250, self.drain)

    def drain_once(self):
        """Забирает сообщения из очереди (в главном потоке)."""
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self.append_log(payload)
                elif kind == "alert":
                    self.show_banner(payload)
                elif kind == "photo":
                    self.show_photo(*payload)
                elif kind == "action":
                    self.action_var.set(payload)
                elif kind == "refresh":
                    self._slow_tick()
        except queue.Empty:
            pass

    def append_log(self, message):
        stamp = f"[{datetime.now():%H:%M:%S}] {message}"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", stamp + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        # тот же журнал — в файл: окно закрывается, а причину надо увидеть
        try:
            path = DATA_DIR / "app.log"
            if path.exists() and path.stat().st_size > 2_000_000:
                path.replace(DATA_DIR / "app.log.1")
            with path.open("a", encoding="utf-8") as handle:
                handle.write(f"{datetime.now():%Y-%m-%d} {stamp}\n")
        except OSError:
            pass

    def _log_callback_exception(self, exc, value, tb):
        """Ошибка в обработчике Tk: пишем в файл и в журнал, окно не теряем."""
        text = "".join(traceback.format_exception(exc, value, tb))
        try:
            with (DATA_DIR / "errors.log").open("a", encoding="utf-8") as handle:
                handle.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] Ошибка в окне:\n{text}\n")
        except OSError:
            pass
        try:
            self.log(f"Ошибка в окне: {value}")
        except Exception:
            pass

    def show_banner(self, alert):
        self.banner.configure(
            text=f"🚨 {alert.get('name')}: {alert.get('origin')} → {alert.get('destination')} · "
                 f"{fmt_number(alert.get('sog'))} уз")
        self.banner.pack(fill="x", padx=10, pady=(0, 4), before=self.notebook)
        try:
            self.root.bell()
        except Exception:
            pass
        if self._banner_job:
            self.root.after_cancel(self._banner_job)
        self._banner_job = self.root.after(25000, self.hide_banner)

    def hide_banner(self):
        self._banner_job = None
        self.banner.pack_forget()

    # -- построение окна
    def build(self):
        tk, ttk = self.tk, self.ttk
        header = ttk.Frame(self.root)
        header.pack(fill="x", padx=10, pady=(8, 2))
        ttk.Label(header, text="Ship Tracker", font=("Segoe UI", 16, "bold")).pack(side="left")
        self.conn_var = tk.StringVar(value="поток: —")
        ttk.Label(header, textvariable=self.conn_var, foreground="#555").pack(side="right")

        self.banner = ttk.Label(self.root, text="", background="#b3261e", foreground="#ffffff",
                                font=("Segoe UI", 11, "bold"), anchor="center", padding=6)
        self.banner.pack(fill="x", padx=10, pady=(0, 4))
        self.banner.pack_forget()

        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=10, pady=4)
        self.notebook = notebook

        self.tab_radar = ttk.Frame(notebook)
        self.tab_sea = ttk.Frame(notebook)
        self.tab_traffic = ttk.Frame(notebook)
        self.tab_forecast = ttk.Frame(notebook)
        self.tab_forecast_all = ttk.Frame(notebook)
        self.tab_alerts = ttk.Frame(notebook)
        self.tab_visits = ttk.Frame(notebook)
        self.tab_visit_history = ttk.Frame(notebook)
        self.tab_expected = ttk.Frame(notebook)
        self.tab_connection = ttk.Frame(notebook)
        self.tab_filters = ttk.Frame(notebook)
        self.tab_telegram = ttk.Frame(notebook)
        self.tab_services = ttk.Frame(notebook)
        self.tab_log = ttk.Frame(notebook)
        for tab, title in ((self.tab_radar, "Радар"),
                           (self.tab_sea, "В море"),
                           (self.tab_traffic, "Трафик района"),
                           (self.tab_forecast, "Прогноз 4 дня"),
                           (self.tab_forecast_all, "Прогноз всех судов"),
                           (self.tab_visits, "Стоянки"),
                           (self.tab_visit_history, "История стоянок"),
                           (self.tab_expected, "Ожидаемые"),
                           (self.tab_alerts, "Алерты"),
                           (self.tab_connection, "Подключение"), (self.tab_filters, "Фильтры"),
                           (self.tab_telegram, "Telegram"), (self.tab_services, "Сервисы"),
                           (self.tab_log, "Журнал")):
            notebook.add(tab, text=title)

        self.notebook.bind("<<NotebookTabChanged>>", self.on_tab_changed)

        self.build_radar()
        self.build_sea()
        self.build_traffic()
        self.build_forecast()
        self.build_forecast_all()
        self.build_visits()
        self.build_visit_history()
        self.build_expected()
        self.build_alerts()
        self.build_connection()
        self.build_filters()
        self.build_telegram()
        self.build_services()
        self.build_log()

        bar = ttk.Frame(self.root)
        bar.pack(fill="x", padx=10, pady=(2, 8))
        ttk.Button(bar, text="▶ Запустить поток", command=self.start_core).pack(side="left")
        ttk.Button(bar, text="■ Остановить", command=self.stop_core).pack(side="left", padx=(6, 0))
        self.stats_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.stats_var, foreground="#555").pack(side="left", padx=16)
        # подтверждение нажатий «Обновить»: сразу видно, что кнопка сработала
        self.action_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.action_var, foreground="#1b5e20",
                  wraplength=520).pack(side="right", padx=(0, 12))
        ttk.Button(bar, text="Открыть папку данных",
                   command=lambda: open_folder(DATA_DIR)).pack(side="right")

    def build_radar(self):
        tk, ttk = self.tk, self.ttk
        frame = self.tab_radar

        toolbar = ttk.Frame(frame)
        toolbar.pack(fill="x", pady=(6, 2))
        self.canvas_holder = ttk.PanedWindow(frame, orient="horizontal")
        self.canvas_holder.pack(fill="both", expand=True, padx=2, pady=(0, 4))
        canvas_frame = ttk.Frame(self.canvas_holder)
        panel = ttk.Frame(self.canvas_holder, width=310)
        self.canvas_holder.add(canvas_frame, weight=4)
        self.canvas_holder.add(panel, weight=1)

        self.radar = RadarCanvas(tk, canvas_frame, self.config, self.select_vessel,
                                 self.redraw_map, self.store)
        self.radar.canvas.pack(fill="both", expand=True)

        # Force geometry update so canvas gets proper size
        self.canvas_holder.update_idletasks()
        canvas_frame.update_idletasks()
        self.radar.canvas.update_idletasks()

        ttk.Button(toolbar, text="−", width=3,
                   command=lambda: self.radar.zoom(1 / 1.3)).pack(side="left")
        ttk.Button(toolbar, text="+", width=3,
                   command=lambda: self.radar.zoom(1.3)).pack(side="left", padx=(2, 0))
        ttk.Button(toolbar, text="Наши суда",
                   command=self.fit_focus).pack(side="left", padx=(6, 6))
        # На радаре только наши суда — те, что идут в наш порт, стоят в нём
        # или ждут лоцмана/перевалки на рейде. Чужой трафик не рисуется.
        self.var_targets_only = tk.BooleanVar(value=False)
        ttk.Checkbutton(toolbar, text="только цели", variable=self.var_targets_only,
                        command=self.toggle_targets_only).pack(side="left", padx=(12, 0))
        # Фильтр «в порту»: только суда у причала и на рейде (ждут лоцмана)
        self.var_port_only = tk.BooleanVar(value=False)
        ttk.Checkbutton(toolbar, text="в порту / ждёт лоцмана", variable=self.var_port_only,
                        command=self.redraw_map).pack(side="left", padx=(8, 0))
        self.var_tracks = tk.BooleanVar(value=True)
        ttk.Checkbutton(toolbar, text="трек", variable=self.var_tracks,
                        command=self.toggle_tracks).pack(side="left", padx=(8, 0))
        self.var_forecast = tk.BooleanVar(value=True)
        ttk.Checkbutton(toolbar, text="прогноз 3 дня", variable=self.var_forecast,
                        command=self.toggle_forecast).pack(side="left", padx=(8, 0))
        self.var_schematic = tk.BooleanVar(value=False)
        ttk.Checkbutton(toolbar, text="схематический вид", variable=self.var_schematic,
                        command=self.toggle_schematic).pack(side="left", padx=(8, 0))
        ttk.Label(toolbar, text="колесо — масштаб, перетаскивание — сдвиг, клик — карточка судна",
                  foreground="#777").pack(side="left", padx=12)
        ttk.Button(toolbar, text="Обновить",
                   command=lambda: self.refresh_now(self.tab_radar)).pack(side="right")

        self.photo_label = tk.Label(panel, text="фото судна", background="#eef2f4",
                                    foreground="#777", height=9, width=34,
                                    relief="flat", anchor="center")
        self.photo_label.pack(fill="x", padx=(8, 0), pady=(0, 4))
        self.photo_note = ttk.Label(panel, text="", foreground="#777", wraplength=300)
        self.photo_note.pack(fill="x", padx=(8, 0))

        detail_bar = ttk.Frame(panel)
        detail_bar.pack(fill="x", padx=(8, 0), pady=(4, 2))
        ttk.Button(detail_bar, text="Обновить карточку",
                   command=self.refresh_card_click).pack(side="left")
        self.card_note_var = tk.StringVar(value="ShipFinder, Open Waters, карточка сайта")
        ttk.Label(detail_bar, textvariable=self.card_note_var,
                  foreground="#555", wraplength=300).pack(side="left", padx=8)

        self.build_watch(panel)

        detail_box = ttk.Frame(panel)
        detail_box.pack(fill="both", expand=True, padx=(8, 0), pady=0)
        self.detail_text = tk.Text(detail_box, width=36, height=16, wrap="word",
                                   state="disabled", font=("Consolas", 9),
                                   background="#f7f9fa")
        self.detail_scroll = ttk.Scrollbar(detail_box, orient="vertical",
                                           command=self.detail_text.yview)
        self.detail_text.configure(yscrollcommand=self.detail_scroll.set)
        self.detail_text.pack(side="left", fill="both", expand=True)
        self.detail_scroll.pack(side="right", fill="y")
        # Содержимое карточки обновляется каждые 3 с; прокрутка при этом
        # сохраняется, иначе окно прыгало бы наверх каждый раз.
        self._detail_cache = None
        self.detail_text.bind("<MouseWheel>", self.scroll_detail)

    def build_watch(self, panel):
        """Сторож за выбранным судном — прямо в карточке.

        Правила (войти в N км от порта, сменить Destination, пропасть из AIS)
        хранятся по MMSI и работают мимо общего фильтра алертов: стеречь можно
        любое судно, а не только танкер из наших портов.
        """
        ttk = self.ttk
        box = ttk.LabelFrame(panel, text="Сторож за судном")
        box.pack(fill="x", padx=(8, 0), pady=(4, 4))
        self.watch_box = box

        row = ttk.Frame(box)
        row.pack(fill="x", padx=6, pady=(4, 0))
        self.watch_enter_on = self.tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="войти в", variable=self.watch_enter_on).pack(side="left")
        self.watch_enter_km = self.tk.StringVar(value=f"{watch.DEFAULT_ENTER_KM:g}")
        ttk.Entry(row, textvariable=self.watch_enter_km, width=5).pack(side="left", padx=2)
        ttk.Label(row, text="км от").pack(side="left")
        self.watch_port = self.tk.StringVar(value=WATCH_ANY_PORT)
        labels = [WATCH_ANY_PORT] + [str(port.get("label") or port.get("name") or "")
                                     for port in self.config.get("ports") or []
                                     if port.get("name")]
        ttk.Combobox(row, textvariable=self.watch_port, values=labels, width=11,
                     state="readonly").pack(side="left", padx=(3, 0))

        row2 = ttk.Frame(box)
        row2.pack(fill="x", padx=6, pady=(3, 0))
        self.watch_dest_on = self.tk.BooleanVar(value=False)
        ttk.Checkbutton(row2, text="сообщить о смене Destination",
                        variable=self.watch_dest_on).pack(side="left")

        row3 = ttk.Frame(box)
        row3.pack(fill="x", padx=6, pady=(3, 0))
        self.watch_silent_on = self.tk.BooleanVar(value=False)
        ttk.Checkbutton(row3, text="пропасть из AIS на",
                        variable=self.watch_silent_on).pack(side="left")
        self.watch_silent_hours = self.tk.StringVar(value=f"{watch.DEFAULT_SILENT_HOURS:g}")
        ttk.Entry(row3, textvariable=self.watch_silent_hours, width=5).pack(side="left", padx=2)
        ttk.Label(row3, text="ч").pack(side="left")

        row4 = ttk.Frame(box)
        row4.pack(fill="x", padx=6, pady=(5, 5))
        ttk.Button(row4, text="Сохранить", command=self.apply_watch_rule).pack(side="left")
        ttk.Button(row4, text="Убрать", command=self.remove_watch_rule).pack(side="left", padx=4)
        self.watch_note = self.tk.StringVar(value="судно не выбрано")
        ttk.Label(box, textvariable=self.watch_note, foreground="#555",
                  wraplength=290, justify="left").pack(fill="x", padx=6, pady=(0, 5))

    def load_watch_rule(self, mmsi):
        """Показывает в панели правило выбранного судна."""
        if not hasattr(self, "watch_note"):
            return
        mmsi = str(mmsi or "")
        rule = next((item for item in self.config.get("watch_rules") or []
                     if str(item.get("mmsi")) == mmsi), None)
        if not mmsi:
            self.watch_note.set("судно не выбрано")
            return
        if not rule:
            self.watch_enter_on.set(False)
            self.watch_dest_on.set(False)
            self.watch_silent_on.set(False)
            self.watch_enter_km.set(f"{watch.DEFAULT_ENTER_KM:g}")
            self.watch_silent_hours.set(f"{watch.DEFAULT_SILENT_HOURS:g}")
            self.watch_port.set(WATCH_ANY_PORT)
            self.watch_note.set("правила нет — включите, что нужно сообщить")
            return
        self.watch_enter_on.set(bool(rule.get("enter_km")))
        self.watch_enter_km.set(f"{(rule.get('enter_km') or watch.DEFAULT_ENTER_KM):g}")
        self.watch_dest_on.set(bool(rule.get("destination")))
        self.watch_silent_on.set(bool(rule.get("silent_hours")))
        self.watch_silent_hours.set(f"{(rule.get('silent_hours') or watch.DEFAULT_SILENT_HOURS):g}")
        port = str(rule.get("port") or "").upper()
        label = WATCH_ANY_PORT
        for item in self.config.get("ports") or []:
            if str(item.get("name") or "").upper() == port:
                label = str(item.get("label") or item.get("name") or "")
                break
        self.watch_port.set(label)
        self.watch_note.set("Слежу: " + watch.rule_text(watch.clean_rule(rule, self.config.get("ports"))))

    def _watch_port_name(self) -> str:
        """Название порта по подписи в выпадающем списке."""
        chosen = str(self.watch_port.get() or "").strip()
        if not chosen or chosen == WATCH_ANY_PORT:
            return ""
        for port in self.config.get("ports") or []:
            if str(port.get("label") or port.get("name") or "") == chosen:
                return str(port.get("name") or "").upper()
        return ""

    def apply_watch_rule(self):
        """Сохраняет правило сторожа для выбранного судна."""
        mmsi = str(self.selected or "").strip()
        if not mmsi.isdigit():
            self.watch_note.set("сначала выберите судно на карте или в списке")
            return
        try:
            enter_km = float(str(self.watch_enter_km.get()).replace(",", ".") or 0)
            silent_hours = float(str(self.watch_silent_hours.get()).replace(",", ".") or 0)
        except ValueError:
            self.watch_note.set("километры и часы — числа: например 50 и 6")
            return
        rule = watch.clean_rule({
            "mmsi": mmsi,
            "name": (self.store.vessel(mmsi) or {}).get("name") or "",
            "port": self._watch_port_name(),
            "enter_km": enter_km if self.watch_enter_on.get() else 0,
            "destination": bool(self.watch_dest_on.get()),
            "silent_hours": silent_hours if self.watch_silent_on.get() else 0,
        }, self.config.get("ports"))
        if not rule:
            self.watch_note.set("нечего сообщать: включите хотя бы одно условие")
            return
        rules = [item for item in self.config.get("watch_rules") or []
                 if str(item.get("mmsi")) != mmsi]
        rules.append(rule)
        self.config["watch_rules"] = rules
        try:
            save_config(self.config, self.config_path)
        except OSError as error:
            self.watch_note.set("не удалось записать настройки: " + net.brief_error(error))
            return
        try:
            self.core.set_watch_rules(rules)
        except Exception as error:
            self.log(f"Сторож: правило не применилось — {net.brief_error(error)}")
        self.load_watch_rule(mmsi)
        self.log(f"Сторож {rule.get('name') or mmsi}: {watch.rule_text(rule)}.")

    def remove_watch_rule(self):
        """Убирает правило сторожа у выбранного судна."""
        mmsi = str(self.selected or "").strip()
        if not mmsi:
            self.watch_note.set("судно не выбрано")
            return
        rules = [item for item in self.config.get("watch_rules") or []
                 if str(item.get("mmsi")) != mmsi]
        if len(rules) == len(self.config.get("watch_rules") or []):
            self.watch_note.set("у этого судна правила нет")
            return
        self.config["watch_rules"] = rules
        try:
            save_config(self.config, self.config_path)
        except OSError as error:
            self.watch_note.set("не удалось записать настройки: " + net.brief_error(error))
            return
        try:
            self.core.set_watch_rules(rules)
        except Exception as error:
            self.log(f"Сторож: правило не снялось — {net.brief_error(error)}")
        self.load_watch_rule(mmsi)
        self.log(f"Сторож: правило для {mmsi} убрано.")

    def build_sea(self):
        """Вкладка «В море»: суда с позицией вне портов и без статики AIS."""
        tk, ttk = self.tk, self.ttk
        frame = self.tab_sea
        ttk.Label(frame, text="Судна в море, связанные с нашими портами: в Destination стоит "
                              "наш порт (идут в него), судно вышло из нашего порта за "
                              "последние дни или находится рядом с ним. Судно с нашим портом "
                              "в назначении остаётся в списке на любой дистанции — в том "
                              "числе из Средиземного моря за 1000 км. Расстояние и прибытие — "
                              "по прямой и текущей скорости; заявленный капитаном ETA — "
                              "в карточке.",
                  foreground="#555", wraplength=1100, justify="left").pack(
            anchor="w", padx=8, pady=(8, 4))
        port_bar = ttk.Frame(frame)
        port_bar.pack(fill="x", padx=8, pady=(0, 4))
        self.sea_port = tk.StringVar(value="")
        self.sea_port_buttons = {}
        ports = [((port.get("name") or "").upper(), port.get("label") or port.get("name"))
                 for port in self.config.get("ports") or []]
        for name, label in [("", "Все порты")] + ports:
            button = tk.Button(port_bar, text=label, command=lambda key=name: self.pick_sea_port(key),
                               relief="groove", padx=8, pady=2, font=("Segoe UI", 9))
            button.pack(side="left", padx=(0, 4))
            self.sea_port_buttons[name] = button
        ttk.Button(port_bar, text="Обновить",
                   command=lambda: self.refresh_now(self.tab_sea)).pack(side="right")
        self.sea_info = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.sea_info, foreground="#333", wraplength=1200,
                  justify="left").pack(anchor="w", padx=8, pady=(0, 4))
        self.sea_tree = self.make_tree(
            frame, (("name", "Судно", 180), ("flag", "Флаг", 150),
                    ("type", "Тип", 110), ("dest", "Назначение", 150),
                    ("sog", "Узлы", 60), ("course", "Курс", 70),
                    ("distance", "До порта", 150), ("eta", "Прибытие", 155),
                    ("updated", "Обновлено", 130), ("mmsi", "MMSI", 95)))
        self.pick_sea_port("")

    def pick_sea_port(self, name):
        """Выбор порта во вкладке «В море»: подсветка кнопки и фильтр списка."""
        self.sea_port.set(name or "")
        for key, button in getattr(self, "sea_port_buttons", {}).items():
            active = (key == (name or ""))
            button.configure(relief="sunken" if active else "groove",
                             background="#d7e6f5" if active else "#f0f0f0")
        self.refresh_sea_table()

    def build_traffic(self):
        """Вкладка «Трафик района»: всё, что плавает в Дунае и Чёрном море.

        Здесь нет отбора «только танкеры и баржи» и нет привязки к нашим
        портам: в список попадает любое судно с позицией в рабочем
        прямоугольнике — сухогруз, буксир, катер, лоцман, рыбак. Рядом с
        каждым — разбор пути по своим позициям за 24 часа: сколько прошло,
        с какой средней скоростью на ходу и откуда начало путь.
        """
        tk, ttk = self.tk, self.ttk
        frame = self.tab_traffic
        ttk.Label(
            frame,
            text="Всё, что плавает в рабочем районе — Дунай и Чёрное море: без отбора "
                 "по типу и без привязки к нашим портам. Грузовые, танкеры, баржи, "
                 "буксиры, катера, лоцманы, рыбаки — всё, у чего есть позиция AIS. "
                 "«Путь 24 ч» — сумма отрезков между нашими позициями за сутки "
                 "(пропуски больше 12 ч не соединяются, это разрыв AIS, а не ход). "
                 "«Средний ход» — только время на ходу. «Откуда» — первая позиция "
                 "за сутки: по ней видно, откуда судно пришло в район. «До нашего "
                 "порта» — расстояние до ближайшего из наших портов, а не до того, "
                 "куда судно идёт. Двойной щелчок открывает карточку судна с полным "
                 "треком.",
            foreground="#555", wraplength=1150, justify="left").pack(
            anchor="w", padx=8, pady=(8, 4))
        bar = ttk.Frame(frame)
        bar.pack(fill="x", padx=8, pady=(0, 4))
        self.traffic_info = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.traffic_info, foreground="#333",
                  wraplength=980, justify="left").pack(side="left", fill="x", expand=True)
        ttk.Button(bar, text="Обновить",
                   command=lambda: self.refresh_now(self.tab_traffic)).pack(side="right")
        self.traffic_tree = self.make_tree(
            frame, (("name", "Судно", 170), ("type", "Тип", 120),
                    ("dest", "Назначение", 145), ("sog", "Узлы", 55),
                    ("course", "Курс", 55), ("near", "До нашего порта", 150),
                    ("path", "Путь 24 ч", 95), ("avg", "Средний ход", 95),
                    ("from", "Откуда", 175), ("updated", "Позиция", 95),
                    ("mmsi", "MMSI", 85)))

    def refresh_traffic(self):
        """Обновляет «Трафик района»: все свежие суда района с путём за сутки."""
        if not hasattr(self, "traffic_tree"):
            return
        tree = self.traffic_tree
        for item in tree.get_children():
            tree.delete(item)
        # Прямоугольники в конфиге заданы парой углов: [[юг, запад], [север, восток]].
        boxes = self.config.get("bounding_boxes") or [[[45.0, 28.0], [47.0, 31.0]]]
        corners = [((box[0][0], box[0][1]), (box[1][0], box[1][1])) for box in boxes]
        south = min(corner[0][0] for corner in corners)
        west = min(corner[0][1] for corner in corners)
        north = max(corner[1][0] for corner in corners)
        east = max(corner[1][1] for corner in corners)
        try:
            rows = self.store.vessels_in_bbox(south, west, north, east, limit=3000)
        except Exception as error:
            self.log(f"Трафик района: {net.brief_error(error)}")
            rows = []
        ports = self.config.get("ports") or []
        limit_hours = core_module.MAX_VIEW_AGE_HOURS
        now = datetime.now()
        shown = 0
        moving = 0
        skipped_stale = 0
        fresh = []
        for row in rows:
            mmsi = str(row.get("mmsi") or "")
            if not mmsi:
                continue
            moment = parse_iso(row.get("position_at") or row.get("updated_at"))
            if not moment:
                continue
            age_hours = (now - moment).total_seconds() / 3600.0
            if age_hours > limit_hours:
                skipped_stale += 1
                continue
            try:
                lat, lon = float(row.get("lat")), float(row.get("lon"))
            except (TypeError, ValueError):
                continue
            best_km = None
            near_text = ""
            for port in ports:
                try:
                    km = geo.haversine_km(lat, lon, float(port["lat"]), float(port["lon"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if best_km is None or km < best_km:
                    best_km = km
                    near_text = f"{port.get('label') or port.get('name')} · {km:.0f} км"
            fresh.append((best_km if best_km is not None else 1e9, moment, near_text, row))
        # Сначала то, что ближе к нашим портам (Дунай, подходы), потом дальше:
        # так вход в Дунай и рейд Измаила видны в начале списка, а не утопают
        # среди сотен судов у Босфора.
        fresh.sort(key=lambda item: (item[0], -item[1].timestamp()))
        total_fresh = len(fresh)
        for best_km, moment, near_text, row in fresh:
            if shown >= 600:
                break
            mmsi = str(row.get("mmsi") or "")
            track = []
            try:
                track = self.store.track_between(mmsi, now - timedelta(hours=24), now)
            except Exception as error:
                self.log(f"Трек {mmsi}: {net.brief_error(error)}")
            path = analysis.track_path(track)
            sog = row.get("sog")
            try:
                if float(sog) >= 0.5:
                    moving += 1
            except (TypeError, ValueError):
                pass
            km_text = f"{path['km']:.0f} км" if path.get("points", 0) > 1 else "—"
            avg_kn = path.get("avg_kn")
            avg_text = f"{avg_kn:.1f} уз" if avg_kn else "—"
            first_at = path.get("first_at")
            if first_at and path.get("points", 0) > 1:
                from_text = (f"{self.coord_text(path['first_lat'], path['first_lon'])}"
                             f" · {first_at:%d.%m %H:%M}")
            else:
                from_text = "нет истории"
            tree.insert("", "end", tags=(mmsi,), values=(
                row.get("name") or mmsi, row.get("type_label") or "не указан",
                str(row.get("destination") or "").strip() or "—",
                fmt_number(sog), fmt_number(row.get("cog")),
                near_text or "—", km_text, avg_text, from_text,
                f"{moment:%H:%M}" if moment.date() == now.date() else f"{moment:%d.%m %H:%M}",
                mmsi))
            shown += 1
        self.traffic_info.set(
            f"В прямоугольнике {south:.1f}–{north:.1f}° с.ш., {west:.1f}–{east:.1f}° в.д.: "
            f"свежих судов {total_fresh}, на ходу {moving}, показано {shown} (сначала ближние "
            f"к нашим портам). Скрыто устаревших (позиция старше {limit_hours:g} ч): "
            f"{skipped_stale}. Путь считается по своим позициям AIS за 24 ч.")

    @staticmethod
    def coord_text(lat, lon):
        """Координаты коротко: 45.23N 29.71E."""
        return (f"{abs(float(lat)):.2f}{'N' if float(lat) >= 0 else 'S'} "
                f"{abs(float(lon)):.2f}{'E' if float(lon) >= 0 else 'W'}")

    def build_forecast(self):
        """Вкладка «Прогноз 4 дня»: путь до порта, стоянка и выход в море."""
        tk, ttk = self.tk, self.ttk
        frame = self.tab_forecast
        ttk.Label(
            frame,
            text="Только суда, которые идут с моря в наши порты (уже стоящие в порту — "
                 "во вкладке «Стоянки»). Для каждого — остаток пути, время в пути, ожидание "
                 "лоцмана и стоянка, а в «Всего до выхода» сумма: путь + лоцман + стоянка. "
                 "Каждое слагаемое берётся из данных: ход и курс — из AIS (ход — медиана "
                 "по треку), стоянка — из наших визитов судна или порта, ожидание лоцмана — "
                 "медиана по визитам порта (время с ходом до 1.5 уз у входа за хранимую "
                 "историю); если наблюдений нет, лоцман не учитывается. Что откуда взято — "
                 "в разборе под таблицей у выбранного судна; ≈ означает оценку по расстоянию.",
            foreground="#555", wraplength=1150, justify="left").pack(
            anchor="w", padx=8, pady=(8, 4))
        bar = ttk.Frame(frame)
        bar.pack(fill="x", padx=8, pady=(0, 4))
        self.forecast_info = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.forecast_info, foreground="#333",
                  wraplength=980, justify="left").pack(side="left", fill="x", expand=True)
        ttk.Button(bar, text="Обновить",
                   command=lambda: self.refresh_now(self.tab_forecast)).pack(side="right")
        self.forecast_tree = self.make_tree(
            frame, (("name", "Судно", 160), ("port", "Порт", 100),
                    ("distance", "Осталось", 95), ("speed", "Ход", 95),
                    ("travel", "В пути", 90), ("pilot", "Лоцман", 90),
                    ("stay", "Стоянка", 90), ("departure", "Выход", 120),
                    ("total", "Всего до выхода", 150), ("route", "Маршрут", 250),
                    ("mmsi", "MMSI", 90)))
        self.forecast_tree.bind("<<TreeviewSelect>>", self.show_forecast_detail)
        self.forecast_tree.tag_configure("in_port", foreground="#1f7a52")
        self.forecast_tree.tag_configure("late", foreground="#8c8c8c")
        self.forecast_detail = tk.Text(frame, height=7, wrap="word",
                                       font=("Consolas", 9), background="#f7fafc",
                                       foreground="#20323c")
        self.forecast_detail.pack(fill="x", padx=8, pady=(0, 8))
        self.forecast_detail.insert("1.0", "Выберите судно — покажу полный план.")
        self.forecast_detail.configure(state="disabled")
        self.refresh_forecast()

    def forecast_candidates(self):
        """Суда для плана: идут с моря в наши порты и ещё не пришли.

        Стоящие в порту сюда не попадают — их время в «Стоянках»; без позиции
        AIS план не построить, а без нашего порта в Destination это не рейс
        к нам. Всё отброшенное пересчитывается и пишется в строку сведений,
        чтобы было видно, что именно не вошло в таблицу.
        """
        ports = self.config.get("ports") or []
        result = []
        hidden_stale = 0
        in_port = 0
        no_position = 0
        stopped = []
        show_stale = self.stale_visible()
        for vessel in self.core.related_vessels(3000):
            port = self.core.destination_port(vessel)
            if not port:
                continue
            # план по трёхдневной позиции — уже фантазия: без галочки «устаревшие»
            # такие суда в расчёт не берём (считаем только тех, кто идёт к нам)
            if not show_stale and self.vessel_is_stale(vessel):
                hidden_stale += 1
                continue
            lat, lon = vessel.get("lat"), vessel.get("lon")
            if lat is None or lon is None:
                no_position += 1
                continue
            try:
                if geo.port_at(lat, lon, ports):
                    in_port += 1
                    continue
            except Exception:
                pass
            # Без хода AIS время в пути не подтвердить: такое судно тоже
            # показываем, но без часов — причиной пустых клеток
            if not self.vessel_underway(vessel):
                stopped.append((vessel, port))
            result.append((vessel, port))
        self._forecast_hidden_stale = hidden_stale
        self._forecast_in_port = in_port
        self._forecast_no_position = no_position
        self._forecast_stopped = stopped
        return result

    def build_forecast_all(self):
        """Вкладка «Прогноз всех судов»: только суда, идущие в наши порты.

        Порт берётся из Destination; если поле пустое — вычисляется по линии
        курса (`forecast.guess_target`) с проверкой, что судно успевает дойти.
        Судно с чужим портом в назначении в таблицу не попадает вовсе: она
        отвечает на один вопрос — кто и когда придёт в наши порты.
        """
        tk, ttk = self.tk, self.ttk
        frame = self.tab_forecast_all
        ttk.Label(
            frame,
            text="Все суда, идущие в наши порты, и прогноз на 4 дня. «Порт» — из "
                 "Destination; пометка «по курсу» — поле пустое, и порт вычислен по "
                 "линии курса с проверкой, что судно успевает дойти. Судно с чужим "
                 "портом в таблицу не попадает. «До порта» и «Прибытие» — по прямой и "
                 "текущему ходу. «Через день / 2 дня / 4 дня» — где судно будет на этот "
                 "срок. Ход и курс, которых нет в AIS, считаются по треку (пометка «≈»). "
                 "Двойной щелчок открывает судно на радаре и его карточку.",
            foreground="#555", wraplength=1150, justify="left").pack(
            anchor="w", padx=8, pady=(8, 4))
        bar = ttk.Frame(frame)
        bar.pack(fill="x", padx=8, pady=(0, 4))
        self.forecast_all_info = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.forecast_all_info, foreground="#333",
                  wraplength=950, justify="left").pack(side="left", fill="x", expand=True)
        ttk.Button(bar, text="Обновить",
                   command=lambda: self.refresh_now(self.tab_forecast_all)).pack(side="right")
        self.forecast_all_tree = self.make_tree(
            frame, (("name", "Судно", 170), ("type", "Тип", 110),
                    ("port", "Порт", 175), ("berth", "Частый причал", 190),
                    ("dest", "Назначение AIS", 130),
                    ("speed", "Ход", 80), ("distance", "До порта", 100),
                    ("eta", "Прибытие", 170),
                    ("day1", "Через день", 150), ("day2", "Через 2 дня", 150),
                    ("day4", "Через 4 дня", 250),
                    ("updated", "Позиция", 95), ("mmsi", "MMSI", 85)))

    def refresh_forecast_all(self):
        """Прогноз на 4 дня только по судам, идущим в наши порты."""
        tree = getattr(self, "forecast_all_tree", None)
        if not tree:
            return
        for item in tree.get_children():
            tree.delete(item)
        boxes = self.config.get("bounding_boxes") or [[[40.5, 26.0], [47.5, 42.0]]]
        south = min(float(box[0][0]) for box in boxes)
        west = min(float(box[0][1]) for box in boxes)
        north = max(float(box[1][0]) for box in boxes)
        east = max(float(box[1][1]) for box in boxes)
        try:
            vessels = self.store.vessels_in_bbox(south, west, north, east, limit=3000)
        except Exception as error:
            self.log(f"Прогноз всех судов: {net.brief_error(error)}")
            return
        ports = self.config.get("ports") or []
        now = datetime.now()
        collected = []
        guessed_count = 0
        stopped = 0
        nearest = None
        for vessel in vessels:
            mmsi = str(vessel.get("mmsi") or "")
            if not mmsi:
                continue
            moment = parse_iso(vessel.get("position_at") or vessel.get("updated_at"))
            if not moment or (now - moment).total_seconds() / 3600.0 > core_module.MAX_VIEW_AGE_HOURS:
                continue
            try:
                lat = float(vessel.get("lat"))
                lon = float(vessel.get("lon"))
            except (TypeError, ValueError):
                continue
            destination_text = str(vessel.get("destination") or "").strip()
            port = self.core.destination_port(vessel)
            guessed = False
            track = None
            # трек нужен и для догадки о порте, и для расчёта хода, если AIS молчит
            if not port or vessel.get("sog") in (None, 0, 0.0) or vessel.get("cog") in (None, -1, -1.0):
                try:
                    track = self.store.track(mmsi, 24)
                except Exception:
                    track = None
            if not port and not destination_text:
                guess = forecast.guess_target(vessel, ports, track)
                if guess:
                    port = guess["port"]
                    guessed = True
            if not port:
                # чужой или неизвестный порт — в таблицу не берём
                continue
            speed, course, source = forecast.estimates(vessel, track)
            shaped = dict(vessel)
            if guessed:
                shaped["destination"] = str(port.get("name") or "")
            try:
                distance = geo.haversine_km(lat, lon, float(port["lat"]), float(port["lon"]))
            except (KeyError, TypeError, ValueError):
                distance = None
            moving = bool(speed) and forecast.MIN_SPEED_KNOTS <= speed <= 40
            points = (forecast.route(shaped, ports, days=4.0, step_hours=2.0, track=track)
                      if moving else [])
            hours = None
            if moving and distance:
                hours = distance / (speed * 1.852)
            eta_text = "стоит" if not moving else (
                f"через {forecast.duration_text(hours)} · "
                f"{(now + timedelta(hours=hours)):%d.%m %H:%M}" if hours else "—")
            if not moving:
                stopped += 1
            elif nearest is None or hours < nearest:
                nearest = hours
            by_day = {}
            for point in forecast.daily_points(points):
                day = int(round(point["hours"] / 24.0))
                if day >= 1:
                    by_day[day] = point

            def day_text(day):
                point = by_day.get(day)
                if point is None and points and hours and hours <= day * 24:
                    return "уже в порту"
                if point is None:
                    return "—"
                if point.get("arrived"):
                    return f"в порту через {forecast.duration_text(point['hours'])}"
                return forecast._coord_text(point["lat"], point["lon"])

            port_label = (port.get("label") or port.get("name")) or ""
            if guessed:
                port_label += " (по курсу)"
                guessed_count += 1
            computed = "≈" if "трек" in str(source) else ""
            try:
                info = self.core.berth_info(mmsi)
            except Exception:
                info = {}
            berth = info.get("berth")
            if berth:
                berth_text = (f"{berth['port']} {berth['lat']:.4f}, "
                              f"{berth['lon']:.4f} ({berth['visits']})")
            else:
                stop = info.get("last_stop")
                if stop:
                    berth_text = (f"нет стоянок у нас · последняя "
                                  f"{stop['lat']:.4f}, {stop['lon']:.4f}")
                else:
                    berth_text = "нет стоянок у нас"
            collected.append((hours is None, hours or 0.0, (
                vessel.get("name") or mmsi,
                vessel.get("type_label") or "не указан",
                port_label,
                berth_text,
                destination_text or "—",
                f"{computed}{speed:.1f} уз" if moving else "0 уз",
                f"{distance:.0f} км" if distance is not None else "—",
                eta_text,
                day_text(1), day_text(2), day_text(4),
                f"{moment:%H:%M}" if moment.date() == now.date() else f"{moment:%d.%m %H:%M}",
                mmsi)))
        collected.sort(key=lambda row: (row[0], row[1]))
        shown = 0
        for _no_eta, _hours, values in collected[:400]:
            tree.insert("", "end", tags=(values[-1],), values=values)
            shown += 1
        nearest_text = (f"ближайшее прибытие через {forecast.duration_text(nearest)}"
                        if nearest else "идущих к нам сейчас нет")
        self.forecast_all_info.set(
            f"Судов в наши порты: {shown}, из них порт вычислен по курсу — "
            f"{guessed_count}; стоят {stopped}. Прогноз на 4 дня; {nearest_text}. "
            f"Судов с чужим портом в назначении в таблице нет.")

    def refresh_forecast(self):
        """Пересобирает план на 4 дня по всем судам у наших портов."""
        tree = getattr(self, "forecast_tree", None)
        if not tree:
            return
        ports = self.config.get("ports") or []
        selected = tree.selection()
        keep = tree.item(selected[0], "tags")[0] if selected else None
        for item in tree.get_children():
            tree.delete(item)
        plans = {}
        rows = []
        stopped_rows = []
        late = 0
        # ход неизвестен — считаем его сами: по треку судна, а если трека
        # нет — по среднему ходу судов района. Прочерков в таблице не остаётся
        try:
            fallback_speed, fallback_count = self.core.median_speed()
        except Exception:
            fallback_speed, fallback_count = None, 0
        for vessel, port in self.forecast_candidates():
            mmsi = str(vessel.get("mmsi"))
            try:
                stay = self.core.port_stay(vessel, port=port)
            except Exception:
                stay = None
            try:
                pilot = self.core.pilot_wait(port)
            except Exception:
                pilot = None
            try:
                track = self.store.track(mmsi, 24)
            except Exception:
                track = None
            result = forecast.plan(vessel, ports, stay=stay, track=track, pilot=pilot,
                                    fallback_speed=fallback_speed,
                                    fallback_count=fallback_count)
            if not result:
                continue
            # план без прихода — не «сколько до выхода»: судно за 4 сут не дойдёт
            if not result.get("arrival_at") and not result.get("in_port"):
                late += 1
                continue
            plans[mmsi] = (vessel, result)
            rows.append((vessel, result))

        rows.sort(key=lambda pair: (pair[1].get("total_hours") is None,
                                    pair[1].get("total_hours") or 0.0,
                                    (pair[0].get("name") or "")))
        for vessel, result in rows:
            mmsi = str(vessel.get("mmsi"))
            estimated = bool(result.get("arrival_estimate"))
            mark = "≈" if estimated else ""
            speed = result.get("speed")
            # ход из расчёта (трек или средний по району) помечаем «≈»:
            # цифра верная, но это не прямое измерение AIS
            computed_speed = bool(speed) and bool(result.get("speed_computed"))
            speed_text = (f"{'≈' if computed_speed else ''}{speed:.1f} уз"
                          if speed else "—")
            distance = result.get("approach_km")
            pilot = result.get("pilot_hours")
            if pilot is None:
                pilot_text = "нет данных"
            else:
                pilot_text = forecast.duration_text(pilot) + f" ({result.get('pilot_samples')})"
            departure = result.get("departure_at")
            tree.insert("", "end", iid=mmsi, tags=(mmsi, "sea_plan"), values=(
                vessel.get("name") or "—",
                result.get("port_label") or result.get("port") or "—",
                f"{mark}{distance:.0f} км" if distance else "—",
                speed_text,
                forecast.duration_text(result.get("arrival_hours")) if result.get("arrival_hours") is not None else "—",
                pilot_text,
                forecast.duration_text(result.get("stay_hours")),
                f"{departure:%d.%m %H:%M}" if departure else "—",
                forecast.duration_text(result.get("total_hours")) if result.get("total_hours") is not None else "—",
                forecast.plan_route_text(result),
                mmsi))
        # Суда без хода AIS: показываем только расстояние до порта и причину,
        # почему нет часов — путь и стоянку без хода не подтвердить.
        stopped_rows.sort(key=lambda pair: pair[0].get("name") or "")
        for vessel, port in stopped_rows:
            mmsi = str(vessel.get("mmsi"))
            try:
                km = geo.haversine_km(float(vessel["lat"]), float(vessel["lon"]),
                                      float(port["lat"]), float(port["lon"]))
            except (KeyError, TypeError, ValueError):
                km = None
            plans[mmsi] = (vessel, {"port": port.get("name"),
                                    "port_label": port.get("label") or port.get("name"),
                                    "no_speed": True, "approach_km": km,
                                    "in_port": False})
            tree.insert("", "end", iid=mmsi, tags=(mmsi, "late"), values=(
                vessel.get("name") or "—",
                port.get("label") or port.get("name") or "—",
                f"{km:.0f} км" if km is not None else "—",
                "—", "—", "—", "—", "—", "—",
                "нет хода AIS — время в пути не подтверждено",
                mmsi))
        self._forecast_plans = plans
        self._forecast_stopped_count = len(stopped_rows)
        if hasattr(self, "forecast_info"):
            text = f"Идут с моря в наши порты: {len(rows) + len(stopped_rows)}."
            in_port = getattr(self, "_forecast_in_port", 0)
            no_position = getattr(self, "_forecast_no_position", 0)
            if in_port:
                text += f" Уже в порту: {in_port} — они во вкладке «Стоянки»."
            if no_position:
                text += f" Без позиции AIS: {no_position}."
            computed = sum(1 for _, plan in rows if plan.get("speed_computed"))
            if computed:
                text += (f" Ход в AIS: {len(rows) - computed}, посчитан математически "
                         f"у {computed} (по треку, а без трека — по среднему ходу "
                         f"судов района).")
            if late:
                text += f" За 4 сут не доходят: {late}."
            text += (" Всего до выхода = путь + лоцман + стоянка. Ход и курс — AIS или расчёт "
                     "по треку, стоянка — наши визиты (или медиана по типу судна/портам), "
                     "лоцман — медиана по визитам (или по всем портам); источники каждого "
                     "числа — в разборе под таблицей, ≈ — расчёт.")
            text += self.hidden_stale_note(getattr(self, "_forecast_hidden_stale", 0))
            self.forecast_info.set(text)
        if keep and keep in plans:
            tree.selection_set(keep)
            self.show_forecast_detail()

    def show_forecast_detail(self, event=None):
        """Показывает под таблицей полный план выбранного судна."""
        text = getattr(self, "forecast_detail", None)
        tree = getattr(self, "forecast_tree", None)
        if not text or not tree:
            return
        selection = tree.selection()
        content = "Выберите судно — покажу полный план."
        if selection:
            plan = (getattr(self, "_forecast_plans", {}) or {}).get(selection[0])
            if plan:
                vessel, result = plan
                content = f"{vessel.get('name') or '—'} ({vessel.get('mmsi')})\n"
                if result.get("no_speed"):
                    km = result.get("approach_km")
                    age = core_module.position_age_hours(vessel)
                    content += (f"Порт: {result.get('port_label') or result.get('port')}\n"
                                + (f"Остаток пути по прямой: {km:.0f} км\n" if km else ""))
                    content += ("Ход AIS: не передаётся (0 или нет данных) — время в пути, "
                                "лоцман и стоянка не считаются: без хода это было бы "
                                "выдумкой.\n")
                    if age is not None:
                        content += f"Позиция: {forecast.duration_text(age)} назад.\n"
                else:
                    content += forecast.plan_detail(result)
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.insert("1.0", content)
        text.configure(state="disabled")

    def build_visits(self):
        tk, ttk = self.tk, self.ttk
        frame = self.tab_visits
        top = ttk.Frame(frame)
        top.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Label(top, text="Стоянки судов в наших портах: когда пришло, когда ушло, "
                            "сколько простояло, с какой осадкой и грузом.",
                  foreground="#555").pack(side="left")
        ttk.Button(top, text="Обновить",
                   command=lambda: self.refresh_now(self.tab_visits)).pack(side="right")
        ttk.Button(top, text="Загрузить из истории", command=self.load_history_stays
                   ).pack(side="right", padx=(0, 6))
        self.visits_info = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.visits_info, foreground="#555").pack(
            anchor="w", padx=8, pady=(0, 4))
        self.visits_tree = self.make_tree(
            frame, (("name", "Судно", 180), ("port", "Порт", 110),
                    ("arrived", "Пришёл", 130), ("left", "Ушёл", 130),
                    ("stay", "Стоянка", 110), ("exit", "Выход (прогноз)", 170),
                    ("draft", "Осадка вход→выход", 150),
                    ("cargo", "Груз", 230), ("source", "Источник", 90)))
        # плашка под таблицей: сколько судно уже в порту и когда ждать выхода
        self.visits_plate_var = tk.StringVar(value="")
        self.visits_plate = tk.Label(
            frame, textvariable=self.visits_plate_var, background="#eef4f8",
            foreground="#1b3a4b", font=("Segoe UI", 9, "bold"), anchor="w",
            justify="left", wraplength=1180, padx=10, pady=8, relief="flat")
        self.visits_plate.pack(fill="x", padx=8, pady=(6, 4))
        self.visits_tree.bind("<<TreeviewSelect>>",
                              lambda event: self.refresh_visits())

    def refresh_visits(self):
        tree = getattr(self, "visits_tree", None)
        if not tree:
            return
        # выделение строки нужно плашке — запоминаем его до перерисовки
        chosen = None
        selection = tree.selection()
        if selection:
            tags = tree.item(selection[0]).get("tags") or ()
            chosen = str(tags[0]) if tags else None
        for item in tree.get_children():
            tree.delete(item)
        open_visits = 0
        stale_open = 0
        details = {}
        for visit in self.store.visits(300):
            vessel = self.store.vessel(visit.get("mmsi")) or {}
            entered = parse_iso(visit.get("entered_at"))
            left = parse_iso(visit.get("left_at"))
            # Здесь только те, кто стоит сейчас: ушедшие суда — в «Истории стоянок»
            if left is not None:
                continue
            # Позиция старше порога (6 ч) — уже не обстановка: судно могло уйти,
            # а приёмник его не слышал. В просмотр такое не пускаем.
            if self.vessel_is_stale(vessel):
                stale_open += 1
                continue
            open_visits += 1
            if entered:
                stay = span_text((datetime.now() - entered).total_seconds() / 3600) + " (идёт)"
            else:
                stay = "—"
            # прогноз выхода: сколько уже стоит и сколько обычно стоит в этом порту
            try:
                port = self.core.port_by_name(visit.get("port"))
                stay_info = self.core.port_stay(vessel, port) if port else None
            except Exception:
                stay_info = None
            exit_text = "—"
            if stay_info and stay_info.get("remaining_hours") is not None:
                exit_at = datetime.now() + timedelta(hours=stay_info["remaining_hours"])
                exit_text = (f"{exit_at:%d.%m %H:%M} "
                             f"(через {span_text(stay_info['remaining_hours'])})")
            details[str(visit.get("mmsi") or "")] = (
                vessel.get("name") or f"MMSI {visit.get('mmsi')}",
                visit.get("port"), entered, stay_info)
            draft_in = visit.get("draft_in")
            draft_out = visit.get("draft_out")
            if draft_in is None and draft_out is None:
                draft = "—"
            else:
                draft = f"{fmt_number(draft_in)} → {fmt_number(draft_out)} м"
            tree.insert("", "end", tags=(str(visit.get("mmsi") or ""),), values=(
                vessel.get("name") or f"MMSI {visit.get('mmsi')}",
                visit.get("port"),
                self.fmt_time(visit.get("entered_at")),
                "на месте",
                stay,
                exit_text,
                draft,
                visit.get("cargo_kind") or self.cargo_kind_text(vessel),
                "история" if visit.get("source") == "track" else "наблюдение",
            ))
        if chosen:
            for item in tree.get_children():
                if chosen in (tree.item(item).get("tags") or ()):
                    tree.selection_set(item)
                    break
        self.update_visits_plate(details, open_visits)
        counts = self.store.counts()
        self.visits_info.set(
            f"Стоят сейчас: {open_visits} (ушли — во вкладке «История стоянок»; "
            f"всего визитов в базе {counts['visits']}). "
            f"Источники: «наблюдение» — геозона порта по живому AIS (считается с момента "
            f"входа, время идёт по часам); «история» — трек за сутки и свои позиции "
            f"за {self.config.get('history_days', 7)} дн. Стоянки по своим позициям "
            f"собираются автоматически за последние "
            f"{self.config.get('visits_backfill_days', 4)} дн."
            + ((f" Скрыто {stale_open} стоянок без позиции свежее 9 ч: судно могло "
                f"уйти, но приёмник его больше не слышал.") if stale_open else ""))

    def update_visits_plate(self, details, open_visits):
        """Плашка: время в порту и дата выхода — по выбранной стоянке.

        AIS не передаёт время стоянки, поэтому выход считается по истории:
        сколько судно уже стоит и сколько обычно стоит в этом порту (сначала
        по своим визитам, потом по визитам порта). Без выбранной строки
        плашка показывает общую сводку стоянок.
        """
        var = getattr(self, "visits_plate_var", None)
        if var is None:
            return
        tree = getattr(self, "visits_tree", None)
        selection = tree.selection() if tree else ()
        if selection and details:
            tags = tree.item(selection[0]).get("tags") or ()
            info = details.get(str(tags[0]) if tags else "")
            if info:
                name, port, entered, stay = info
                parts = []
                current = (stay or {}).get("current_hours")
                if current is None and entered:
                    current = max(0.0, (datetime.now() - entered).total_seconds() / 3600)
                if current is not None:
                    since = f" (с {entered:%d.%m %H:%M})" if entered else ""
                    parts.append(f"в порту {port or '—'} уже "
                                 f"{span_text(current)}{since}")
                if stay and stay.get("remaining_hours") is not None:
                    exit_at = datetime.now() + timedelta(
                        hours=stay["remaining_hours"])
                    parts.append(f"выход {exit_at:%d.%m %H:%M} "
                                 f"(через {span_text(stay['remaining_hours'])})")
                    if stay.get("typical_hours"):
                        source = ("по истории судна" if stay.get("scope") == "судно"
                                  else "по истории порта")
                        parts.append(f"обычно стоит {span_text(stay['typical_hours'])} "
                                     f"({source}, визитов {stay.get('visits', 0)})")
                elif stay and stay.get("typical_hours"):
                    parts.append(f"выход: нет прогноза (обычно стоит "
                                 f"{span_text(stay['typical_hours'])})")
                elif not stay:
                    parts.append("выход: нет прогноза — мало истории стоянок")
                text = f"{name}: " + " · ".join(parts)
                if var.get() != text:
                    var.set(text)
                return
        text = (f"Стоят сейчас: {open_visits}. Выберите строку — покажу, "
                f"сколько судно уже в порту и когда ждать выхода "
                f"(выход считается по истории стоянок этого судна и порта).")
        if var.get() != text:
            var.set(text)

    def load_history_stays(self):
        if getattr(self, "_history_loading", False):
            self.log("Загрузка истории стоянок уже идёт — подождите.")
            return
        self._history_loading = True
        threading.Thread(target=self._load_history_worker, daemon=True).start()

    def _load_history_worker(self):
        backfill_days = self.config.get("visits_backfill_days", 4)
        self.log(f"История стоянок: собираю стоянки по своим позициям за {backfill_days} дн.…")
        try:
            local = self.core.backfill_visits()
        except Exception as error:
            self.log(f"История стоянок: ошибка — {net.brief_error(error)}")
        else:
            self.log(f"История стоянок: по своим позициям за {local['days']:g} дн. "
                     f"проверено судов {local['vessels']} "
                     f"(точек {local['points']}), новых визитов {local['imported']}"
                     + (f", закрыто ушедших {local['closed']}" if local.get("closed") else "") + ".")
        self.log("История стоянок: запрашиваю треки судов из базы…")
        try:
            result = self.core.import_history_stays(limit=25, pause=0.5)
        except Exception as error:
            self.log(f"История стоянок: ошибка — {net.brief_error(error)}")
        else:
            self.log(f"История стоянок: проверено судов {result['checked']}, "
                     f"новых визитов {result['imported']}"
                     + (f", ошибок {result['failed']}" if result.get("failed") else "") + ".")
        finally:
            self._history_loading = False

    def build_visit_history(self):
        """Вкладка «История стоянок»: стоянки в наших портах с кнопками портов."""
        tk, ttk = self.tk, self.ttk
        frame = self.tab_visit_history
        top = ttk.Frame(frame)
        top.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Label(top, text="Ушедшие суда: кто и сколько стоял в наших портах — приход, "
                            "уход, время стоянки, осадка и груз. Те, кто стоит сейчас, — "
                            "во вкладке «Стоянки». Кнопка порта оставляет только его стоянки; "
                            "в скобках — сколько ушедших в базе.",
                  foreground="#555").pack(side="left")
        ttk.Button(top, text="Обновить",
                   command=lambda: self.refresh_now(self.tab_visit_history)
                   ).pack(side="right")
        port_bar = ttk.Frame(frame)
        port_bar.pack(fill="x", padx=8, pady=(0, 4))
        self.visit_port = tk.StringVar(value="")
        self.visit_port_buttons = {}
        ports = [((port.get("name") or "").upper(), port.get("label") or port.get("name"))
                 for port in self.config.get("ports") or []]
        for name, label in [("", "Все порты")] + ports:
            button = tk.Button(port_bar, text=label, command=lambda key=name: self.pick_visit_port(key),
                               relief="groove", padx=8, pady=2, font=("Segoe UI", 9))
            button.pack(side="left", padx=(0, 4))
            self.visit_port_buttons[name] = button
        self.visit_history_info = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.visit_history_info, foreground="#333").pack(
            anchor="w", padx=8, pady=(0, 4))
        self.visit_history_tree = self.make_tree(
            frame, (("name", "Судно", 180), ("port", "Порт", 110),
                    ("arrived", "Пришёл", 130), ("left", "Ушёл", 130),
                    ("stay", "Стоянка", 110), ("draft", "Осадка вход→выход", 150),
                    ("cargo", "Груз", 220), ("source", "Источник", 100)))
        self.pick_visit_port("")

    def pick_visit_port(self, name):
        """Выбор порта кнопкой: подсвечиваем её и перестраиваем список."""
        self.visit_port.set(name or "")
        for key, button in getattr(self, "visit_port_buttons", {}).items():
            active = (key == (name or ""))
            button.configure(relief="sunken" if active else "groove",
                             background="#d7e6f5" if active else "#f0f0f0")
        self.refresh_visit_history()

    def refresh_visit_history(self):
        tree = getattr(self, "visit_history_tree", None)
        if not tree:
            return
        port = (self.visit_port.get() or "")
        for item in tree.get_children():
            tree.delete(item)
        try:
            rows = self.store.visits(500, port=port or None)
            counts = self.store.visit_counts(closed_only=True)
        except Exception as error:
            self.log(f"История стоянок: {net.brief_error(error)}")
            return
        for name, button in getattr(self, "visit_port_buttons", {}).items():
            label = next((p.get("label") or p.get("name")
                          for p in self.config.get("ports") or []
                          if (p.get("name") or "").upper() == name), "Все порты")
            if name == "":
                total = sum(entry["visits"] for entry in counts.values())
                button.configure(text=f"Все порты ({total})")
            else:
                button.configure(text=f"{label} ({counts.get(name, {}).get('visits', 0)})")
        for visit in rows:
            vessel = self.store.vessel(visit.get("mmsi")) or {}
            entered = parse_iso(visit.get("entered_at"))
            left = parse_iso(visit.get("left_at"))
            # История — только ушедшие суда: те, что стоят сейчас, — во «Стоянках»
            if left is None:
                continue
            if entered:
                stay = span_text((left - entered).total_seconds() / 3600)
            else:
                stay = "—"
            draft_in = visit.get("draft_in")
            draft_out = visit.get("draft_out")
            if draft_in is None and draft_out is None:
                draft = "—"
            else:
                draft = f"{fmt_number(draft_in)} → {fmt_number(draft_out)} м"
            tree.insert("", "end", tags=(str(visit.get("mmsi") or ""),), values=(
                vessel.get("name") or f"MMSI {visit.get('mmsi')}",
                visit.get("port"),
                self.fmt_time(visit.get("entered_at")),
                self.fmt_time(visit.get("left_at")),
                stay, draft,
                visit.get("cargo_kind") or self.cargo_kind_text(vessel),
                "история" if visit.get("source") == "track" else "наблюдение",
            ))
        shown = len(tree.get_children())
        where = f"в порту {port}" if port else "во всех наших портах"
        self.visit_history_info.set(
            f"Ушедших стоянок {where}: {shown} (вход и уход известны). "
            f"Те, кто стоит сейчас, — во вкладке «Стоянки». "
            f"Всего визитов в базе: {sum(entry['visits'] for entry in counts.values())}. "
            f"История из трека добавляется кнопкой «Загрузить из истории» "
            f"во вкладке «Стоянки».")

    def build_expected(self):
        tk, ttk = self.tk, self.ttk
        frame = self.tab_expected
        top = ttk.Frame(frame)
        top.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Label(top, text="Кто указал наш порт пунктом назначения — таблица портовых "
                            "страниц AIS-catcher (открытая сеть приёмников, без ключа). "
                            "Назначение проверяется по факту: суда, ушедшие в другую "
                            "сторону, скрываются, а идущие к нам по курсу без назначения "
                            "добавляются. ETA передаёт капитан и обновляет не всегда.",
                  foreground="#555", wraplength=760, justify="left").pack(
            side="left", fill="x", expand=True)
        self.expected_button = ttk.Button(top, text="Обновить сейчас",
                                         command=self.refresh_expected_now)
        self.expected_button.pack(side="right")
        self.expected_info = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.expected_info, foreground="#333",
                  wraplength=1200, justify="left").pack(anchor="w", padx=8, pady=(0, 4))
        # Ширины подобраны так, чтобы все столбцы влезали в окно по умолчанию
        # (~1220 px): «Проверка по AIS» вмещает самую длинную подпись
        # («в 1234 км, курс на порт — назначение не указано» — 275 px),
        # а «Обновлено» раньше уезжало за правый край вместе с заголовком.
        self.expected_tree = self.make_tree(
            frame, (("port", "Порт", 95), ("name", "Судно", 160),
                    ("type", "Тип", 105), ("eta", "Заявленный ETA", 200),
                    ("heard", "Последний сигнал", 120),
                    ("note", "Проверка по AIS", 320), ("mmsi", "MMSI", 90),
                    ("updated", "Обновлено", 120)))
        # Судно, чьё последнее сообщение AIS давно не приходило, — серым.
        self.expected_tree.tag_configure("old", foreground="#8c8c8c")
        # Добавленные по курсу (без назначения) — зелёным: это не заявка,
        # а расчёт по последней позиции.
        self.expected_tree.tag_configure("bycourse", foreground="#0b6b3a")
        self.refresh_expected()
        self.root.after(60000, self._expected_watch)

    @staticmethod
    def _heard_hours(text):
        """«2m ago», «1h 3m ago», «16h 9m ago» — сколько часов назад это было."""
        import re as _re
        text = str(text or "")
        found = _re.findall(r"(\d+)\s*([hm])", text)
        if not found:
            return None
        hours = 0.0
        for value, unit in found:
            hours += int(value) / 60 if unit == "m" else int(value)
        return hours

    # Месяцы AIS-catcher пишет по-английски («09 Nov 18:00»); разбираем
    # по словарю, а не через strptime: тот ругается на дату без года и зависит
    # от системной локали (в русской «Nov» уже не месяц).
    _MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
               "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}

    @staticmethod
    def _eta_state(text):
        """Сколько часов осталось до заявленного ETA (отрицательное — прошёл)."""
        parts = str(text or "").strip().split()
        if len(parts) != 3:
            return None
        try:
            day = int(parts[0])
            month = App._MONTHS.get(parts[1].strip(".").lower())
            hour, minute = (int(piece) for piece in parts[2].split(":"))
        except (ValueError, TypeError):
            return None
        if not month:
            return None
        now = datetime.now()
        try:
            moment = datetime(now.year, month, day, hour, minute)
        except ValueError:
            return None
        if moment > now + timedelta(days=300):   # ETA «прошлого года»
            try:
                moment = moment.replace(year=moment.year - 1)
            except ValueError:
                return None
        return round((moment - now).total_seconds() / 3600, 1)

    def _expected_watch(self):
        """Раз в минуту смотрим, не обновил ли файл фоновый канал AIS-catcher."""
        try:
            stamp = portcalls.EXPECTED_PATH.stat().st_mtime
        except OSError:
            stamp = None
        if stamp and stamp != getattr(self, "_expected_stamp", None):
            self._expected_stamp = stamp
            self.refresh_expected()
        self.root.after(60000, self._expected_watch)

    def refresh_expected(self):
        tree = getattr(self, "expected_tree", None)
        if not tree:
            return
        for item in tree.get_children():
            tree.delete(item)
        cache = portcalls.load_cache()
        self._expected_stamp = portcalls.EXPECTED_PATH.stat().st_mtime \
            if portcalls.EXPECTED_PATH.exists() else None
        rows, hidden_rows, added_rows, checked = self.expected_judged(portcalls.expected_rows(cache))
        updated_at = parse_iso(cache.get("updated"))
        local_stamp = "—"
        if updated_at is not None:
            try:
                local_stamp = (updated_at.astimezone() if updated_at.tzinfo
                               else updated_at).strftime("%d.%m.%Y %H:%M")
            except (ValueError, OSError):
                local_stamp = updated_at.strftime("%d.%m.%Y %H:%M")
        # у добавленной по курсу строки нет своей даты в кэше: показываем время
        # проверки, иначе в «Обновлено» стоит дата старой таблицы AIS-catcher
        now_stamp = datetime.now().strftime("%d.%m.%Y %H:%M")
        stale_rows = 0
        # сколько строк реально попало в таблицу: всего заявленных может быть
        # больше — устаревшие скрыты, и «Ожидается судов: 1» при пустой
        # таблице выглядело как ошибка
        shown_rows = 0
        for row in rows:
            hours = self._heard_hours(row.get("last_heard"))
            eta_hours = self._eta_state(row.get("eta"))
            eta = row.get("eta") or "—"
            if eta_hours is not None and eta_hours < -12:
                eta += f" (прошёл {span_text(abs(eta_hours))} назад)"
            stale_row = portcalls.expected_is_stale(
                row, self.expected_fresh_hours())
            if stale_row:
                stale_rows += 1
                # сигнал старше порога — и ETA, и порт уже ничего не значат
                if not self.stale_visible():
                    continue
            if stale_row:
                tags = ("old",)
            elif row.get("verdict") == "course":
                tags = ("bycourse",)
            else:
                tags = ()
            stamp = now_stamp if row.get("verdict") == "course" else local_stamp
            tree.insert("", "end", tags=tags, values=(
                row.get("port"), row.get("name"), row.get("type") or "—",
                eta, row.get("last_heard") or "—", row.get("note") or "—",
                row.get("mmsi"), stamp))
            shown_rows += 1
        ports = cache.get("ports") or {}
        failed = [entry.get("name") for entry in ports.values() if entry.get("error")]
        missing = [entry.get("name") for entry in ports.values() if entry.get("unsupported")]
        counted = (f"{shown_rows} из {len(rows)}" if shown_rows != len(rows)
                   else f"{shown_rows}")
        info = (f"Ожидается судов: {counted} в портах: {len(ports)}."
                if ports else "Данных пока нет: нажмите «Обновить сейчас».")
        if hidden_rows:
            info += (f" Скрыто {len(hidden_rows)}: назначение не подтверждается — "
                     "судно ушло в другую сторону.")
        if added_rows:
            info += (f" Добавлено {added_rows} по курсу: назначения нет, но судно "
                     "идёт прямо к нам.")
        if checked:
            info += f" Проверено по позиции AIS: {checked}."
        if updated_at:
            now = datetime.now(updated_at.tzinfo) if updated_at.tzinfo else datetime.now()
            minutes = int((now - updated_at).total_seconds() / 60)
            info += (f" Таблица получена {local_stamp} (местное время, "
                     f"{span_text(minutes / 60)} назад).")
            interval = float(self.config.get("aci_minutes") or 60)
            left = interval - minutes
            if left > 0:
                info += f" Автообновление примерно через {round(left)} мин."
        if failed:
            info += f" Не ответили: {', '.join(failed)}."
        if missing:
            info += f" Нет страницы у AIS-catcher: {', '.join(missing)}."
        if stale_rows and self.stale_visible():
            info += (f" Серым — {stale_rows} судов без сигнала AIS дольше "
                     f"{self.expected_fresh_hours():g} ч: их ETA уже не значит ничего.")
        elif stale_rows:
            info += self.hidden_stale_note(stale_rows)
        if cache.get("stale"):
            info += (" Сейчас страницы отдают 0 судов — показан прошлый список "
                     f"от {(cache.get('updated') or '—')[:16].replace('T', ' ')}.")
        if rows:
            info += (" Заявленный ETA — то, что передал капитан (UTC); если ETA прошёл "
                     "несколько дней назад — капитан его не обновил, судно идёт по "
                     "старому плану.")
        self.expected_info.set(info)

    def expected_judged(self, rows):
        """Проверяет «Ожидаемые» по живым данным: назначение — не факт.

        Строка портовой страницы — это заявленное назначение, а не маршрут.
        Сверяем его с последней позицией и треком судна: ушло в другую
        сторону — скрываем, а судно без назначения, идущее по курсу прямо
        к нам, добавляем в список.
        """
        nothing = (rows, 0, 0, 0)
        try:
            vessels = {str(v.get("mmsi")): v
                       for v in self.core.store.vessels(3000)}
        except Exception as error:
            self.log(f"Ожидаемые: проверка по AIS не удалась — {net.brief_error(error)}")
            return nothing
        if not vessels:
            return nothing

        since = (datetime.now() - timedelta(hours=72)).isoformat(timespec="seconds")
        now_text = datetime.now().isoformat(timespec="seconds")

        def track(mmsi):
            try:
                return self.core.store.positions_between(mmsi, since, now_text)
            except Exception:
                return []

        try:
            judged = portcalls.judge_expected(rows, self.config.get("ports") or [],
                                               vessels, track=track)
        except Exception as error:
            self.log(f"Ожидаемые: проверка по AIS не удалась — {net.brief_error(error)}")
            return nothing
        return (judged["rows"], judged["hidden"], judged["added"],
                judged["checked"])

    def refresh_expected_now(self):
        if getattr(self, "_expected_loading", False):
            self.log("Обновление ожидаемых уже идёт — подождите.")
            return
        self._expected_loading = True
        button = getattr(self, "expected_button", None)
        if button is not None:
            button.configure(state="disabled", text="Обновляю… (до 1 мин)")
        self.expected_info.set("Запрашиваю портовые страницы AIS-catcher: "
                               "6 портов, на каждый до 45 с. Таблица обновится сама.")
        threading.Thread(target=self._expected_worker, daemon=True).start()

    def _expected_worker(self):
        self.log("AIS-catcher: запрашиваю ожидаемые прибытия по нашим портам…")
        try:
            data = portcalls.fetch_expected(self.config.get("ports"), log=self.log)
            portcalls.save_cache(data)
            total = sum(len(entry.get("vessels") or [])
                        for entry in (data.get("ports") or {}).values())
            self.log(f"AIS-catcher: ожидаемых судов {total}.")
        except Exception as error:
            self.log(f"AIS-catcher: ошибка — {net.brief_error(error)}")
        finally:
            self._expected_loading = False
            try:
                self.root.after(0, self._expected_done)
            except Exception:
                pass

    def _expected_done(self):
        button = getattr(self, "expected_button", None)
        if button is not None:
            button.configure(state="normal", text="Обновить сейчас")
        self.refresh_expected()

    def build_alerts(self):
        ttk = self.ttk
        frame = self.tab_alerts
        top = ttk.Frame(frame)
        top.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Label(top, text="Журнал алертов: что отправлено и с каким результатом.",
                  foreground="#555").pack(side="left")
        ttk.Button(top, text="Обновить",
                   command=lambda: self.refresh_now(self.tab_alerts)).pack(side="right")
        self.alerts_tree = self.make_tree(
            frame, (("time", "Время", 120), ("name", "Судно", 190), ("route", "Маршрут", 220),
                    ("status", "Статус", 90), ("error", "Ошибка", 260)))

    def scrollable_tab(self, frame):
        """Внутренний фрейм с полосой прокрутки: вкладка выше окна не помещается."""
        tk, ttk = self.tk, self.ttk
        canvas = tk.Canvas(frame, highlightthickness=0)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(window, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=8)
        scroll.pack(side="right", fill="y", padx=(0, 10), pady=8)

        def wheel(event):
            # колесо работает и над полями/кнопками внутри вкладки
            widget = canvas.winfo_containing(event.x_root, event.y_root)
            while widget is not None:
                if widget is inner:
                    canvas.yview_scroll(int(-event.delta / 120), "units")
                    return "break"
                widget = getattr(widget, "master", None)
            return None

        canvas.bind_all("<MouseWheel>", wheel, add="+")
        return inner

    def build_connection(self):
        tk, ttk = self.tk, self.ttk
        frame = self.tab_connection
        # плашка ошибок — над прокручиваемой частью: её должно быть видно сразу,
        # без прокрутки, а рядом ниже — поля ключей и кнопки «Проверить»
        self.connection_problem_var = tk.StringVar(value="")
        self.connection_problem = tk.Label(
            frame, textvariable=self.connection_problem_var, background="#fdecea",
            foreground="#a40000", font=("Segoe UI", 9, "bold"), anchor="w",
            justify="left", wraplength=1180, padx=10, pady=8, relief="flat")
        self.connection_problem.pack(fill="x", padx=10, pady=(8, 0))
        # Собранная копия поставляется без ключей: все подключения задаются в
        # варианте, который запускается через run.bat. Пользователь может ввести
        # свои ключи и здесь — тогда копия работает отдельно.
        if getattr(sys, "frozen", False):
            tk.Label(
                frame,
                text=("Эта копия без ключей: подключения настраиваются в варианте, "
                      "который запускается через run.bat (папка ship_tracker). "
                      "Поля ниже пустые — вставьте свои ключи, если нужна "
                      "отдельная копия."),
                background="#e8f2fd", foreground="#0b4a8f",
                font=("Segoe UI", 9), anchor="w", justify="left",
                wraplength=1180, padx=10, pady=8, relief="flat").pack(
                    fill="x", padx=10, pady=(6, 0))
        self.update_connection_problems()
        inner = self.scrollable_tab(frame)
        top = ttk.Frame(inner)
        top.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="Подключение: ключ, каналы AIS и сервисы",
                  font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Button(top, text="Обновить",
                   command=lambda: self.refresh_now(self.tab_connection)
                   ).pack(side="right")
        box = ttk.Frame(inner)
        box.pack(fill="x", padx=0, pady=0)
        box.columnconfigure(1, weight=1)

        self.var_key = tk.StringVar(value=self.config.get("api_key", ""))
        ttk.Label(box, text="API-ключ").grid(row=0, column=0, sticky="nw", pady=4)
        key_row = ttk.Frame(box)
        key_row.grid(row=0, column=1, sticky="ew", pady=4)
        key_row.columnconfigure(0, weight=1)
        key_entry = ttk.Entry(key_row, textvariable=self.var_key, show="*")
        key_entry.grid(row=0, column=0, sticky="ew")
        ttk.Button(key_row, text="Вставить из буфера",
                   command=self.paste_key).grid(row=0, column=1, padx=(6, 0))
        show = tk.BooleanVar(value=False)
        ttk.Checkbutton(key_row, text="показать", variable=show,
                        command=lambda: key_entry.config(show="" if show.get() else "*")
                        ).grid(row=0, column=2, sticky="w", padx=(6, 0))
        self.key_info = tk.StringVar()
        ttk.Label(key_row, textvariable=self.key_info, foreground="#777").grid(
            row=1, column=0, columnspan=3, sticky="w")
        self.var_key.trace_add("write", lambda *_: self.update_key_info())
        self.update_key_info()

        self.var_bboxes = tk.StringVar(value=format_bboxes(self.config.get("bounding_boxes")))
        ttk.Label(box, text="Район подписки").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(box, textvariable=self.var_bboxes).grid(row=1, column=1, sticky="ew", pady=4)
        ttk.Label(box, text="юг, запад, север, восток; несколько районов — через «;»",
                  foreground="#777").grid(row=2, column=1, sticky="w")

        # Все каналы, с которыми работает программа
        self.var_use_ow = tk.BooleanVar(value=bool(self.config.get("use_openwaters", True)))
        self.var_ow_token = tk.StringVar(value=self.config.get("openwaters_token", ""))
        self.var_use_area = tk.BooleanVar(value=bool(self.config.get("use_area_feed", True)))
        self.var_use_snapshot = tk.BooleanVar(value=bool(self.config.get("use_snapshot", True)))
        self.var_snapshot_minutes = tk.StringVar(value=str(self.config.get("snapshot_minutes", 10)))
        # Additional service toggles
        self.feed_status = {}
        self.var_use_vf = tk.BooleanVar(value=bool(self.config.get("use_vf", False)))
        self.var_use_vfa = tk.BooleanVar(value=bool(self.config.get("use_vfa", False)))
        self.var_use_mt = tk.BooleanVar(value=bool(self.config.get("use_mt", False)))
        self.var_use_mst = tk.BooleanVar(value=bool(self.config.get("use_mst", False)))
        self.var_use_dt = tk.BooleanVar(value=bool(self.config.get("use_dt", False)))
        self.var_use_gor = tk.BooleanVar(value=bool(self.config.get("use_gor", True)))
        self.var_use_mlive = tk.BooleanVar(value=bool(self.config.get("use_mlive", True)))
        self.var_use_srd = tk.BooleanVar(value=bool(self.config.get("use_srd", True)))
        self.var_use_sfp = tk.BooleanVar(value=bool(self.config.get("use_sfp", True)))
        self.var_use_aci = tk.BooleanVar(value=bool(self.config.get("use_aci", True)))
        self.var_use_gfw = tk.BooleanVar(value=bool(self.config.get("use_gfw", False)))
        self.var_use_dat = tk.BooleanVar(value=bool(self.config.get("use_dat", False)))
        self.var_use_aishub = tk.BooleanVar(value=bool(self.config.get("use_aishub", False)))
        self.var_use_mo = tk.BooleanVar(value=bool(self.config.get("use_mo", True)))
        self.var_use_sa = tk.BooleanVar(value=bool(self.config.get("use_sa", True)))
        self.var_use_mlink = tk.BooleanVar(value=bool(self.config.get("use_mlink", True)))
        self.var_use_sn = tk.BooleanVar(value=bool(self.config.get("use_sn", False)))
        # Ключи API сервисов, которым они нужны
        self.var_vf_key = tk.StringVar(value=self.config.get("vf_key", ""))
        self.var_mt_key = tk.StringVar(value=self.config.get("mt_key", ""))
        self.var_mst_key = tk.StringVar(value=self.config.get("mst_key", ""))
        self.var_gfw_token = tk.StringVar(value=self.config.get("gfw_key", ""))
        self.var_dat_key = tk.StringVar(value=self.config.get("dat_key", ""))
        self.var_aishub_key = tk.StringVar(value=self.config.get("aishub_key", ""))
        self.var_sn_key = tk.StringVar(value=self.config.get("sn_key", ""))
        self.feed_status.update({
            "vf": tk.StringVar(), "vfa": tk.StringVar(), "mt": tk.StringVar(),
            "mst": tk.StringVar(), "dt": tk.StringVar(),
            "aci": tk.StringVar(), "gfw": tk.StringVar(),
            "dat": tk.StringVar(), "aishub": tk.StringVar(),
            "gor": tk.StringVar(), "mlive": tk.StringVar(),
            "srd": tk.StringVar(), "sfp": tk.StringVar(),
            "mo": tk.StringVar(), "sa": tk.StringVar(),
            "mlink": tk.StringVar(), "sn": tk.StringVar(),
        })
        for key in self.feed_status:
            self.feed_status[key].set(self.service_status_text(key))

        ttk.Label(box, text="Подключения").grid(row=4, column=0, sticky="nw", pady=(16, 4))
        ttk.Label(box, text=f"версия {APP_VERSION} · папка: {APP_DIR}",
                  foreground="#777").grid(row=3, column=1, sticky="w", pady=(8, 0))
        links = ttk.LabelFrame(box, text="Каналы данных")
        links.grid(row=4, column=1, sticky="ew", pady=(16, 4))
        links.columnconfigure(1, weight=1)

        # 1. AISStream — основной поток
        ttk.Label(links, text="AISStream — районный поток",
                  font=("Segoe UI", 9, "bold")).grid(
            row=0, column=0, sticky="w", padx=(8, 6), pady=(6, 2))
        self.feed_status["ais"] = tk.StringVar(value="не запущен")
        ttk.Label(links, textvariable=self.feed_status["ais"], foreground="#555"
                  ).grid(row=0, column=1, sticky="w", pady=(6, 2))
        ais_row = ttk.Frame(links)
        ais_row.grid(row=1, column=0, columnspan=2, sticky="w", padx=8)
        ttk.Label(ais_row, text="живой поток wss://stream.aisstream.io (ключ выше)",
                  foreground="#777").pack(side="left")
        ttk.Button(ais_row, text="Проверить", command=self.check_key
                   ).pack(side="left", padx=(8, 0))
        ttk.Button(ais_row, text="Открыть aisstream.io",
                   command=lambda: self.open_site(AIRSTREAM_SITE)).pack(side="left", padx=(6, 0))
        # Районный поток занимает один из трёх слотов AISStream. Если его снять,
        # освободившийся слот забирает MMSI-слежение (три соединения по 190 судов).
        ttk.Checkbutton(ais_row, text="районный поток (слот можно отдать MMSI)",
                        variable=self.var_use_area).pack(side="left", padx=(12, 0))

        # 2. Open Waters — второй живой поток
        ttk.Checkbutton(links, text="Open Waters AIS — второй живой поток (openwaters.io)",
                        variable=self.var_use_ow).grid(row=2, column=0, columnspan=2,
                                                       sticky="w", padx=4, pady=(10, 0))
        self.feed_status["ow"] = tk.StringVar(value="не запущен")
        ttk.Label(links, textvariable=self.feed_status["ow"], foreground="#555"
                  ).grid(row=3, column=0, columnspan=2, sticky="w", padx=30)
        ow_row = ttk.Frame(links)
        ow_row.grid(row=4, column=0, columnspan=2, sticky="ew", padx=30, pady=(2, 0))
        ttk.Label(ow_row, text="Токен:").pack(side="left")
        ttk.Entry(ow_row, textvariable=self.var_ow_token, width=28, show="*"
                  ).pack(side="left", padx=(6, 0))
        ttk.Button(ow_row, text="Проверить", command=self.check_openwaters
                   ).pack(side="left", padx=(6, 0))
        ttk.Button(ow_row, text="Открыть openwaters.io",
                   command=lambda: self.open_site("https://openwaters.io/ais/")
                   ).pack(side="left", padx=(6, 0))


        # 3. Снимок района — последние известные позиции всех судов вокруг портов
        ttk.Checkbutton(links, text="Open Waters — снимок района (все суда вокруг портов)",
                        variable=self.var_use_snapshot).grid(row=5, column=0, columnspan=3,
                                                             sticky="w", padx=4, pady=(10, 0))
        self.feed_status["snap"] = tk.StringVar(value="не запущен")
        ttk.Label(links, textvariable=self.feed_status["snap"], foreground="#555"
                  ).grid(row=6, column=0, columnspan=3, sticky="w", padx=30)
        snap_row = ttk.Frame(links)
        snap_row.grid(row=7, column=0, columnspan=3, sticky="w", padx=30, pady=(2, 8))
        ttk.Label(snap_row, text="обновлять каждые").pack(side="left")
        ttk.Entry(snap_row, textvariable=self.var_snapshot_minutes, width=5).pack(side="left", padx=(4, 0))
        ttk.Label(snap_row, text="мин (ключ не нужен)").pack(side="left", padx=(4, 8))
        ttk.Button(snap_row, text="Проверить сейчас", command=self.check_snapshot).pack(side="left")

        # 4. Отдельные соединения AISStream по MMSI — раньше были видны только
        # припиской в строке AISStream, теперь отдельным подключением
        ttk.Label(links, text="Слежение по MMSI — весь мир",
                  font=("Segoe UI", 9, "bold")).grid(row=8, column=0, sticky="w",
                                                     padx=(8, 6), pady=(8, 2))
        self.feed_status["mmsi"] = tk.StringVar(value="ждёт запуска")
        ttk.Label(links, textvariable=self.feed_status["mmsi"], foreground="#555"
                  ).grid(row=8, column=1, columnspan=2, sticky="w", pady=(8, 2))
        ttk.Label(links, text="поток Open Waters по 50 судов: наши порты, закреплённые "
                              "и ближний трафик, где бы они ни были",
                  foreground="#777").grid(row=9, column=0, columnspan=3, sticky="w",
                                          padx=30, pady=(0, 4))

        # 5. Open Waters: фоновое обновление координат всех судов базы
        ttk.Label(links, text="Open Waters — координаты всех судов базы",
                  font=("Segoe UI", 9, "bold")).grid(row=10, column=0, sticky="w",
                                                     padx=(8, 6), pady=(8, 2))
        self.feed_status["bulk"] = tk.StringVar(value="ждёт запуска")
        ttk.Label(links, textvariable=self.feed_status["bulk"], foreground="#555"
                  ).grid(row=10, column=1, columnspan=2, sticky="w", pady=(8, 2))
        ttk.Label(links, text="фоном обновляет позиции всех судов базы по кругу — "
                              "сначала наши порты и закреплённые",
                  foreground="#777").grid(row=11, column=0, columnspan=3, sticky="w",
                                          padx=30, pady=(0, 4))

        # 6. Сервисы по группам: платные по ключу, затем бесплатные
        row = 12
        blocks = {key: (name, desc) for name, key, desc in SERVICE_BLOCKS}
        drawn = set()
        for section_title, section_note, section_keys in CONNECTION_SECTIONS:
            ttk.Separator(links, orient="horizontal").grid(
                row=row, column=0, columnspan=3, sticky="ew", padx=8, pady=(14, 0))
            ttk.Label(links, text=section_title,
                      font=("Segoe UI", 9, "bold")).grid(
                row=row + 1, column=0, columnspan=3, sticky="w", padx=(8, 6), pady=(8, 2))
            ttk.Label(links, text=section_note, foreground="#777").grid(
                row=row + 2, column=0, columnspan=3, sticky="w", padx=(8, 6), pady=(0, 4))
            row += 3
            for key in section_keys:
                if key not in blocks:
                    continue
                name, desc = blocks[key]
                var = getattr(self, f"var_use_{key}")
                ttk.Checkbutton(links, text=f"{name} — {desc}", variable=var,
                                command=lambda k=key, v=var: self._on_service_toggle(k, v)
                                ).grid(row=row, column=0, columnspan=3, sticky="w",
                                       padx=4, pady=(10, 0))
                ttk.Label(links, textvariable=self.feed_status[key], foreground="#555"
                          ).grid(row=row + 1, column=0, columnspan=3, sticky="w", padx=30)
                service_row = ttk.Frame(links)
                service_row.grid(row=row + 2, column=0, columnspan=3, sticky="w",
                                 padx=30, pady=(2, 0))
                key_var = service_key_var(self, key)
                if key_var is not None:
                    ttk.Label(service_row, text="Ключ:").pack(side="left")
                    ttk.Entry(service_row, textvariable=key_var, width=28, show="*"
                              ).pack(side="left", padx=(6, 0))
                else:
                    ttk.Label(service_row, text="ключ не нужен", foreground="#777"
                              ).pack(side="left")
                ttk.Button(service_row, text="Проверить",
                           command=lambda k=key: self.check_service(k)
                           ).pack(side="left", padx=(6, 0))
                site_name, site_url = SERVICE_SITES[key]
                ttk.Button(service_row, text=f"Открыть {site_name}",
                           command=lambda u=site_url: self.open_site(u)
                           ).pack(side="left", padx=(6, 0))
                row += 3
                drawn.add(key)

        # 7. Фотографии судов: каждый источник отдельной строкой со своим статусом
        ttk.Separator(links, orient="horizontal").grid(
            row=row, column=0, columnspan=3, sticky="ew", padx=8, pady=(14, 0))
        ttk.Label(links, text="Фотографии судов",
                  font=("Segoe UI", 9, "bold")).grid(
            row=row + 1, column=0, columnspan=2, sticky="w", padx=(8, 6), pady=(8, 2))
        ttk.Button(links, text="Проверить фото-источники",
                   command=self.check_photo_sources).grid(
            row=row + 1, column=2, sticky="e", padx=8, pady=(8, 2))
        ttk.Label(links, text="ищутся по очереди: снимок берётся у первого ответившего",
                  foreground="#777").grid(row=row + 2, column=0, columnspan=3,
                                          sticky="w", padx=8, pady=(0, 4))
        row += 3
        self.var_photos_auto = tk.BooleanVar(value=bool(self.config.get("photos_auto", True)))
        ttk.Checkbutton(links, text="обновлять фото автоматически",
                        variable=self.var_photos_auto,
                        command=self._on_photos_auto).grid(
            row=row, column=0, columnspan=3, sticky="w", padx=8)
        self.photo_auto_var = tk.StringVar(value=self.photos_auto_text())
        ttk.Label(links, textvariable=self.photo_auto_var, foreground="#555").grid(
            row=row + 1, column=0, columnspan=3, sticky="w", padx=30, pady=(0, 4))
        row += 2
        self.photo_status = {}
        for key, title, site in photos.PROVIDERS:
            var = tk.StringVar(value="не проверялся")
            self.photo_status[key] = var
            ttk.Label(links, text=title, font=("Segoe UI", 9)).grid(
                row=row, column=0, sticky="w", padx=(16, 6), pady=(2, 0))
            ttk.Label(links, textvariable=var, foreground="#555").grid(
                row=row, column=1, sticky="w", pady=(2, 0))
            ttk.Button(links, text="Открыть сайт",
                       command=lambda u=site: self.open_site(u)).grid(
                row=row, column=2, sticky="e", padx=8, pady=(2, 0))
            row += 1

        # 8. Служебные сервисы, которыми программа тоже пользуется
        ttk.Separator(links, orient="horizontal").grid(
            row=row, column=0, columnspan=3, sticky="ew", padx=8, pady=(14, 0))
        ttk.Label(links, text="Служебные сервисы",
                  font=("Segoe UI", 9, "bold")).grid(
            row=row + 1, column=0, columnspan=3, sticky="w", padx=(8, 6), pady=(8, 2))
        row += 2
        ttk.Label(links, text="OpenStreetMap Overpass API — причалы, краны и верфи",
                  font=("Segoe UI", 9)).grid(row=row, column=0, columnspan=2,
                                             sticky="w", padx=(16, 6), pady=(2, 0))
        ttk.Button(links, text="Открыть сайт",
                   command=lambda: self.open_site("https://overpass-api.de/")).grid(
            row=row, column=2, sticky="e", padx=8, pady=(2, 0))
        row += 1
        vesselapi_state = ("ключ задан" if str(self.config.get("vesselapi_key") or "").strip()
                           else "ключ не задан")
        ttk.Label(links,
                  text=f"VesselAPI — поиск судов, пропавших из AIS ({vesselapi_state})",
                  font=("Segoe UI", 9)).grid(row=row, column=0, columnspan=2,
                                             sticky="w", padx=(16, 6), pady=(2, 0))
        ttk.Button(links, text="Открыть сайт",
                   command=lambda: self.open_site("https://vesselapi.com/")).grid(
            row=row, column=2, sticky="e", padx=8, pady=(2, 0))
        row += 1
        telegram_state = ("настроен" if self.config.get("telegram_token")
                          and self.config.get("telegram_chat_id") else "не настроен")
        ttk.Label(links,
                  text=f"Telegram Bot API — уведомления и команды ({telegram_state})",
                  font=("Segoe UI", 9)).grid(row=row, column=0, columnspan=2,
                                             sticky="w", padx=(16, 6), pady=(2, 0))
        ttk.Button(links, text="Открыть сайт",
                   command=lambda: self.open_site("https://core.telegram.org/bots/api")
                   ).grid(row=row, column=2, sticky="e", padx=8, pady=(2, 0))
        row += 1

        # 9. Проверка всех источников сразу и внеочередное обновление данных
        ttk.Separator(links, orient="horizontal").grid(
            row=row, column=0, columnspan=3, sticky="ew", padx=8, pady=(14, 0))
        ttk.Label(links, text="Проверка и обновление всех подключений",
                  font=("Segoe UI", 9, "bold")).grid(
            row=row + 1, column=0, columnspan=2, sticky="w", padx=(8, 6), pady=(8, 2))
        ttk.Button(links, text="Проверить все", command=self.check_all_sources
                   ).grid(row=row + 1, column=2, sticky="e", padx=8, pady=(8, 2))
        ttk.Button(links, text="Обновить данные сейчас", command=self.refresh_sources_now
                   ).grid(row=row + 1, column=1, sticky="e", padx=8, pady=(8, 2))
        ttk.Label(links, text="«Проверить» у каждого подключения проверяет его отдельно; "
                              "«Проверить все» обходит всё сразу.",
                  foreground="#777").grid(row=row + 2, column=0, columnspan=3,
                                           sticky="w", padx=8)
        row += 3
        # статусы нужны всем источникам, даже если блок уже показан выше
        self.source_status = {}
        for source in portcalls.SOURCES:
            self.source_status[source["key"]] = tk.StringVar(
                value=self.source_status_text(source["key"]))
        for source in portcalls.SOURCES:
            key = source["key"]
            if key in drawn:
                continue
            var = self.source_status[key]
            ttk.Label(links, text=source["title"], font=("Segoe UI", 9, "bold")
                      ).grid(row=row, column=0, columnspan=3, sticky="w",
                             padx=(8, 6), pady=(8, 0))
            ttk.Label(links, textvariable=var, foreground="#555"
                      ).grid(row=row + 1, column=0, columnspan=3, sticky="w", padx=30)
            source_row = ttk.Frame(links)
            source_row.grid(row=row + 2, column=0, columnspan=3, sticky="w",
                            padx=30, pady=(2, 0))
            ttk.Label(source_row, text=source["how"], foreground="#777").pack(side="left")
            ttk.Button(source_row, text="Проверить",
                       command=lambda k=key: self.check_source(k)
                       ).pack(side="left", padx=(6, 0))
            ttk.Button(source_row, text="Открыть",
                       command=lambda u=source["url"]: self.open_site(u)
                       ).pack(side="left", padx=(6, 0))
            row += 3

        buttons = ttk.Frame(box)
        buttons.grid(row=5, column=1, sticky="w", pady=(16, 0))
        ttk.Button(buttons, text="Сохранить и перезапустить",
                   command=self.save_and_restart).pack(side="left")
        # отдельная кнопка: перезапуск всех каналов без записи настроек
        # (нужна, когда ключи уже сохранены, а потоки «залипли»)
        ttk.Button(buttons, text="Перезапустить все подключения",
                   command=self.restart_connections).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Проверить ключ AISStream",
                   command=self.check_key).pack(side="left", padx=(8, 0))

        hint = (
            "Три канала и выбранные сервисы работают одновременно и пишут в одну базу.\n"
            "Дополнительные подключения: у каждого свой блок — галочка, статус, ключ API "
            "и кнопки «Проверить» / «Открыть сайт». "
            "Digitraffic и AIS-catcher работают без ключа: Digitraffic отдаёт только Балтику, "
            "AIS-catcher — ожидаемые прибытия в наши порты. "
            "Datalastic и AISHub включаются ключом (у AISHub — логин участника).\n\n"
            "Все подключения собраны по группам: живые потоки и снимки сверху, "
            "ниже — сервисы по ключу, затем бесплатные без ключа. "
            "«Проверить» у каждого блока проверяет только его, «Проверить все» — обходит всё сразу.\n"
            "Корпоративные каналы (Spire, ORBCOMM, Kpler/MarineTraffic Enterprise, Windward) "
            "дают доступ только по договору — ключ выдаёт менеджер, поэтому галочки у них нет.\n\n"
            "• AISStream — основной живой поток (нужен бесплатный ключ, см. шаги ниже).\n"
            "• Open Waters AIS — второй живой поток, тот же протокол; токен бесплатный на openwaters.io.\n"
            "• Open Waters — снимок района: раз в N минут забирает последние известные "
            "позиции всех судов "
            "вокруг ваших портов, поэтому карта не пустует после запуска и при обрывах связи.\n"
            "• Фотографии судов — VesselFinder, MyShipTracking, MarineTraffic, ShipSpotting, "
            "FleetMon и Wikimedia Commons: у каждого свой статус, снимок берётся у первого "
            "ответившего.\n\n"
            "Как получить ключ AISStream (бесплатно):\n"
            "1. Откройте aisstream.io и войдите через GitHub.\n"
            "2. Нажмите Create API key и скопируйте ключ.\n"
            "3. Вставьте его выше и нажмите «Проверить».\n\n"
            "Ключи хранятся только в data/config.json на этом компьютере."
        )
        ttk.Label(inner, text=hint, justify="left", wraplength=980,
                  foreground="#444").pack(anchor="w", padx=12, pady=(16, 0))

    def build_filters(self):
        tk, ttk = self.tk, self.ttk
        frame = self.tab_filters
        top = ttk.Frame(frame)
        top.pack(fill="x", padx=10, pady=(8, 0))
        ttk.Label(top, text="Кнопка «Обновить» перечитывает сохранённые настройки "
                            "из файла и затирает несохранённые правки.",
                  foreground="#555").pack(side="left")
        ttk.Button(top, text="Обновить",
                   command=lambda: self.refresh_ui(self.tab_filters)).pack(side="right")
        box = ttk.Frame(frame)
        box.pack(fill="x", padx=10, pady=8)
        box.columnconfigure(1, weight=1)

        self.var_dest = tk.StringVar(value=", ".join(self.config.get("filter_destinations") or []))
        self.var_orig = tk.StringVar(value=", ".join(self.config.get("filter_origins") or []))
        self.var_window = tk.StringVar(value=str(self.config.get("trip_window_hours", 96)))
        self.var_speed = tk.StringVar(value=str(self.config.get("min_speed_knots", 2)))
        self.var_cooldown = tk.StringVar(value=str(self.config.get("alert_cooldown_hours", 6)))
        self.var_history = tk.StringVar(value=str(self.config.get("history_days", 7)))
        self.var_interval = tk.StringVar(value=str(self.config.get("position_interval_seconds", 60)))
        # отдельное имя: этот StringVar из настроек раньше затирал галочку
        # «устаревшие» на карте, и выключить её было невозможно
        self.var_stale_minutes = tk.StringVar(value=str(self.config.get("stale_minutes", 15)))
        self.var_watch_km = tk.StringVar(value=str(self.config.get("port_watch_km", 50)))
        self.var_area_km = tk.StringVar(value=str(self.config.get("area_radius_km", 900)))

        # Чекбоксы для выбора портов отслеживания
        ports_list = self.config.get("ports") or []
        port_names_unique = []
        seen_ports = set()
        for p in ports_list:
            if isinstance(p, dict) and p.get("name"):
                pname = str(p["name"]).strip().upper()
                if pname and pname not in seen_ports:
                    seen_ports.add(pname)
                    port_names_unique.append(pname)

        self.port_dest_vars = {}
        self.port_orig_vars = {}
        current_dests = [str(x).strip().upper() for x in (self.config.get("filter_destinations") or [])]
        current_origs = [str(x).strip().upper() for x in (self.config.get("filter_origins") or [])]

        ttk.Label(box, text="Отслеживать суда, идущие в порты:", font=("Segoe UI", 9, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
        dest_frame = ttk.Frame(box)
        dest_frame.grid(row=1, column=0, columnspan=2, sticky="w")
        for i, pname in enumerate(port_names_unique):
            var = tk.BooleanVar(value=pname in current_dests)
            self.port_dest_vars[pname] = var
            ttk.Checkbutton(dest_frame, text=pname, variable=var).grid(row=i // 4, column=i % 4, sticky="w", padx=(0, 12))

        ttk.Label(box, text="Только из портов отправления:", font=("Segoe UI", 9, "bold")).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(10, 4))
        orig_frame = ttk.Frame(box)
        orig_frame.grid(row=3, column=0, columnspan=2, sticky="w")
        for i, pname in enumerate(port_names_unique):
            var = tk.BooleanVar(value=pname in current_origs)
            self.port_orig_vars[pname] = var
            ttk.Checkbutton(orig_frame, text=pname, variable=var).grid(row=i // 4, column=i % 4, sticky="w", padx=(0, 12))

        ttk.Separator(box, orient="horizontal").grid(row=4, column=0, columnspan=2, sticky="ew", pady=(12, 8))

        fields_start = 5
        fields = [
            ("Окно рейса, часов", self.var_window,
             "Сколько часов считаются «рейсом» — визит в порт старше окна не считается."),
            ("Минимальный ход, узлы", self.var_speed, "Стоящее судно целью не считается."),
            ("Пауза повтора, часов", self.var_cooldown,
             "По одному судну и маршруту алерт не чаще; 0 — один раз."),
            ("Хранить историю, дней", self.var_history, "Старые позиции удаляются автоматически."),
            ("Запись точки раз в, сек", self.var_interval,
             "Позиции с AIS приходят часто — в базу пишем с этим шагом."),
            ("Считать устаревшим, мин", self.var_stale_minutes,
             "Судно без сообщений дольше выглядит на карте бледным; 0 — не приглушать."),
            ("Радиус интереса, км", self.var_watch_km,
             "Судно ближе этого расстояния к нашему порту считается своим и показывается "
             "на карте. 20–30 км — порт и подходы; больше — на карту попадёт транзит."),
            ("Район вокруг портов, км", self.var_area_km,
             "Граница вкладки «Все суда»: судно в этом радиусе от любого нашего порта "
             "записывается в базу и показывается в списке. 800–1000 км — всё Чёрное "
             "море с подходами; 900 — по умолчанию."),
        ]
        for index, (title, var, hint) in enumerate(fields):
            r = fields_start + index * 2
            ttk.Label(box, text=title).grid(row=r, column=0, sticky="w", pady=3)
            ttk.Entry(box, textvariable=var, width=28).grid(row=r, column=1,
                                                            sticky="w", pady=3)
            ttk.Label(box, text=hint, foreground="#777").grid(row=r + 1, column=1,
                                                              sticky="w")

        ttk.Label(frame, text="Порты и геозоны (ИМЯ; широта; долгота; радиус_км)",
                  foreground="#444").pack(anchor="w", padx=12, pady=(12, 2))
        self.ports_text = tk.Text(frame, height=8, width=80, font=("Consolas", 9))
        self.ports_text.pack(fill="x", padx=12)
        self.ports_text.insert("1.0", format_ports(self.config.get("ports")))

        ttk.Button(frame, text="Сохранить настройки", command=self.save_settings).pack(
            anchor="w", padx=12, pady=8)
        ttk.Label(frame, text="После сохранения поток перезапускается, если он был запущен.",
                  foreground="#777").pack(anchor="w", padx=12)

    def build_telegram(self):
        tk, ttk = self.tk, self.ttk
        frame = self.tab_telegram
        box = ttk.Frame(frame)
        box.pack(fill="x", padx=10, pady=8)
        box.columnconfigure(1, weight=1)

        self.var_token = tk.StringVar(value=self.config.get("telegram_token", ""))
        self.var_chat = tk.StringVar(value=self.config.get("telegram_chat_id", ""))
        self.var_commands = tk.BooleanVar(value=bool(self.config.get("telegram_commands", True)))

        ttk.Label(box, text="Токен бота").grid(row=0, column=0, sticky="w", pady=4)
        token_entry = ttk.Entry(box, textvariable=self.var_token, show="*")
        token_entry.grid(row=0, column=1, sticky="ew", pady=4)
        show = tk.BooleanVar(value=False)
        ttk.Checkbutton(box, text="показать", variable=show,
                        command=lambda: token_entry.config(show="" if show.get() else "*")
                        ).grid(row=0, column=2, sticky="w")

        ttk.Label(box, text="chat_id (можно несколько) \nчерез запятую").grid(
            row=1, column=0, sticky="w", pady=4)
        ttk.Entry(box, textvariable=self.var_chat).grid(row=1, column=1, sticky="ew", pady=4)
        ttk.Label(box, text="например: 123456789, -1001234567890 — алерты и сводки уйдут "
                            "во все чаты (несколько устройств)",
                  foreground="#666").grid(row=1, column=2, sticky="w", padx=(8, 0))
        ttk.Checkbutton(box, text="принимать команды (/status, /last, /mute)",
                        variable=self.var_commands).grid(row=2, column=1, sticky="w")

        ttk.Button(box, text="Отправить тестовое сообщение",
                   command=self.test_telegram).grid(row=3, column=1, sticky="w", pady=8)
        ttk.Button(box, text="Обновить",
                   command=lambda: self.refresh_ui(self.tab_telegram)
                   ).grid(row=3, column=2, sticky="w", pady=8)

        ttk.Label(
            frame,
            text="1. @BotFather → /newbot → токен вида 123456:AA...\n"
                 "2. Напишите боту любое сообщение (без этого он не сможет ответить).\n"
                 "3. Нажмите «Отправить тестовое сообщение»: если chat_id пуст, программа "
                 "найдёт его сама и подставит.\n"
                 "4. Сохраните настройки — алерты пойдут во все указанные чаты.\n"
                 "5. Несколько устройств: с каждого напишите боту /id и добавьте id "
                 "в поле chat_id через запятую — сводки и алерты получат все.\n"
                 "6. Бот теперь запускается вместе с приложением и закрывается вместе с ним; "
                 "галочка «принимать команды» выключает его.",
            justify="left", foreground="#444").pack(anchor="w", padx=12, pady=(16, 0))

    def build_services(self):
        tk, ttk = self.tk, self.ttk
        frame = self.tab_services
        canvas = tk.Canvas(frame, highlightthickness=0)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=8)
        scroll.pack(side="right", fill="y", padx=(0, 10), pady=8)

        top = ttk.Frame(inner)
        top.pack(fill="x", pady=(0, 6))
        ttk.Label(top, text="Альтернативные источники AIS и сервисы для проверки судов",
                  font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Button(top, text="Обновить",
                   command=lambda: self.refresh_now(self.tab_services)).pack(side="right")
        ttk.Label(inner, text="Можно использовать как запасной источник или для перепроверки по MMSI/IMO",
                  foreground="#555").pack(anchor="w", pady=(0, 12))

        box1 = ttk.LabelFrame(inner, text="Онлайн-сервисы (карточки судов)")
        box1.pack(fill="x", pady=(0, 10))
        for name, url in [
            ("VesselFinder", "https://www.vesselfinder.com/"),
            ("MarineTraffic", "https://www.marinetraffic.com/"),
            ("MyShipTracking", "https://www.myshiptracking.com/"),
            ("AIS Marine Traffic", "https://www.aismarinetraffic.com/"),
            ("Equasis (тип, дедвейт, владелец)", "https://www.equasis.org/"),
            ("IMO GISIS (реестр судов)", "https://gisis.imo.org/"),
            ("Open Waters (карта и API)", "https://openwaters.io/ais/"),
        ]:
            f = ttk.Frame(box1)
            f.pack(fill="x", padx=8, pady=2)
            ttk.Label(f, text=name, width=18).pack(side="left")
            ttk.Button(f, text="Открыть", command=lambda u=url: self.open_site(u)).pack(side="left")

        box2 = ttk.LabelFrame(inner, text="AIS-потоки (альтернативы AISStream)")
        box2.pack(fill="x", pady=(0, 10))
        for name, url, desc in [
            ("Open Waters AIS", "https://openwaters.io/ais/", "Совместим с протоколом AISStream, агрегирует данные AISHub и др."),
            ("AISHub", "https://www.aishub.net/", "Бесплатно при наличии своего AIS-приёмника (обмен данными)."),
            ("Digitraffic (Финляндия)", "https://www.digitraffic.fi/en/marine-traffic/", "Открытые данные, только Балтика."),
            ("OpenCpn", "https://www.opencpn.org/", "Навигация + приём NMEA AIS по UDP/TCP"),
            ("AIS-catcher", "https://github.com/jvde-github/AIS-catcher", "Декодер для RTL-SDR, веб-интерфейс, форвард в сети"),
        ]:
            f = ttk.Frame(box2)
            f.pack(fill="x", padx=8, pady=2)
            ttk.Label(f, text=name, width=22).pack(side="left")
            ttk.Label(f, text=desc, foreground="#555").pack(side="left", padx=(0, 8))
            ttk.Button(f, text="Сайт", command=lambda u=url: self.open_site(u)).pack(side="right")

        box3 = ttk.LabelFrame(inner, text="Десктопные программы")
        box3.pack(fill="x", pady=(0, 10))
        for name, url, desc in [
            ("OpenCPN", "https://opencpn.org/", "Навигация + приём NMEA AIS по UDP/TCP"),
            ("AIS-catcher", "https://github.com/jvde-github/AIS-catcher", "Декодер для RTL-SDR, веб-интерфейс, форвард в сети"),
            ("AIS Dispatcher (AISHub)", "https://www.aishub.net/ais-dispatcher", "Форвардинг данных с приёмника в несколько сетей"),
        ]:
            f = ttk.Frame(box3)
            f.pack(fill="x", padx=8, pady=2)
            ttk.Label(f, text=name, width=22).pack(side="left")
            ttk.Label(f, text=desc, foreground="#555").pack(side="left", padx=(0, 8))
            ttk.Button(f, text="Сайт", command=lambda u=url: self.open_site(u)).pack(side="right")

        ttk.Label(inner, text="Подсказка: в карточке судна (панель справа на вкладке Радар) добавлены прямые ссылки для быстрой проверки.",
                  foreground="#666").pack(anchor="w", pady=(12, 0))

    def build_log(self):
        tk, ttk = self.tk, self.ttk
        frame = self.tab_log
        top = ttk.Frame(frame)
        top.pack(fill="x", padx=8, pady=6)
        ttk.Button(top, text="Очистить журнал",
                   command=lambda: (self.log_text.configure(state="normal"),
                                    self.log_text.delete("1.0", "end"),
                                    self.log_text.configure(state="disabled"))).pack(side="left")
        ttk.Button(top, text="Обновить",
                   command=lambda: self.refresh_ui(self.tab_log)).pack(side="left", padx=(6, 0))
        ttk.Label(top, text=f"База: {DB_PATH}", foreground="#777").pack(side="right")
        self.log_text = tk.Text(frame, state="disabled", wrap="word", font=("Consolas", 9))
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=(0, 8))
        scroll.pack(side="right", fill="y", padx=(0, 8), pady=(0, 8))

    # -- буфер обмена
    def _walk_widgets(self, widget):
        for child in widget.winfo_children():
            yield child
            yield from self._walk_widgets(child)

    def enable_clipboard(self):
        """Правый клик и Ctrl+V/C/X/A во всех полях ввода.

        Tkinter сам по себе не делает контекстное меню по правой кнопке, поэтому
        скопированный из браузера ключ некуда вставить мышью. Здесь каждому
        полю добавляется меню «Вставить/Копировать/Вырезать/Выделить всё» и
        привычные сочетания клавиш.
        """
        for widget in [self.root, *self._walk_widgets(self.root)]:
            if not self._is_text_input(widget):
                continue
            self._add_input_menu(widget)
            widget.bind("<Control-Insert>", lambda event, w=widget: self._paste(w))
            widget.bind("<Shift-Insert>", lambda event, w=widget: self._paste(w))
            widget.bind("<Control-a>", lambda event, w=widget: self._select_all(w))
            widget.bind("<Control-A>", lambda event, w=widget: self._select_all(w))
            # при русской раскладке Ctrl+V — это «М», и Tk не вызывает <<Paste>>;
            # поэтому смотрим на физическую клавишу (keycode), а не на символ
            widget.bind("<Control-KeyPress>", self._hotkey)

    def _hotkey(self, event):
        widget = event.widget
        code = getattr(event, "keycode", None)
        if code == 65:      # A
            return self._select_all(widget)
        if code == 67:      # C
            widget.event_generate("<<Copy>>")
            return "break"
        if code == 88:      # X
            widget.event_generate("<<Cut>>")
            return "break"
        if code == 86:      # V
            return self._paste(widget)
        return None

    @staticmethod
    def _is_text_input(widget) -> bool:
        try:
            kind = widget.winfo_class()
        except Exception:
            return False
        return kind in ("Entry", "TEntry", "Text", "Spinbox", "TSpinbox")

    def _select_all(self, widget):
        try:
            if widget.winfo_class() == "Text":
                widget.tag_add("sel", "1.0", "end-1c")
            else:
                widget.select_range(0, "end")
                widget.icursor("end")
        except Exception:
            pass
        return "break"

    def _paste(self, widget):
        try:
            text = self.root.clipboard_get()
        except Exception:
            self.log("Буфер обмена пуст — скопируйте текст и повторите.")
            return "break"
        try:
            if widget.winfo_class() == "Text":
                widget.insert("insert", text)
            else:
                widget.insert("insert", text)
        except Exception:
            pass
        return "break"

    def _add_input_menu(self, widget):
        tk = self.tk
        menu = tk.Menu(widget, tearoff=0)
        menu.add_command(label="Вырезать", command=lambda: widget.event_generate("<<Cut>>"))
        menu.add_command(label="Копировать", command=lambda: widget.event_generate("<<Copy>>"))
        menu.add_command(label="Вставить", command=lambda: self._paste(widget))
        menu.add_separator()
        menu.add_command(label="Выделить всё", command=lambda: self._select_all(widget))

        def popup(event):
            widget.focus_set()
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()

        widget.bind("<Button-3>", popup)

    def update_key_info(self):
        """Подпись под полем ключа: видно, что вставка действительно сработала."""
        value = (self.var_key.get() or "").strip()
        if not value:
            self.key_info.set("ключ не введён")
        else:
            self.key_info.set(f"введено символов: {len(value)} (скрыто звёздочками; "
                              f"нажмите «показать», чтобы увидеть)")

    def paste_key(self):
        """Кнопка «Вставить из буфера»: чистит пробелы и переводы строк."""
        try:
            raw = self.root.clipboard_get()
        except Exception:
            self.messagebox.showwarning(
                "Буфер обмена",
                "В буфере обмена нет текста.\nСкопируйте ключ на aisstream.io и повторите.")
            self.log("Вставка ключа: буфер обмена пуст.")
            return
        key = clean_key(raw)
        if not key:
            self.messagebox.showwarning("Буфер обмена",
                                        "В буфере обмена нет похожего на ключ текста.")
            return
        self.var_key.set(key)
        self.log(f"Ключ вставлен из буфера: {len(key)} символов, начинается с {key[:4]}…")

    def make_tree(self, parent, columns):
        ttk = self.ttk
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings", height=18)
        for key, title, width in columns:
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor="w")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        xscroll = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=scroll.set, xscrollcommand=xscroll.set)
        tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        xscroll.pack(side="bottom", fill="x")
        tree.bind("<Double-1>", self.on_tree_double_click)
        return tree

    # -- действия интерфейса
    def toggle_targets_only(self):
        """«Только цели»: на карте остаются только танкеры-цели (вкладка «Цели»).

        Цель — судно, которое идёт в наш порт из нашего же порта; расстояние
        не ограничено. Карта сразу отдаляется, чтобы все цели были видны.
        """
        self.radar.targets_only = bool(self.var_targets_only.get())
        if self.radar.targets_only:
            try:
                self.radar.fit_vessels(self.core.port_focus_vessels(3000))
            except Exception as error:
                self.log(f"Масштаб по целям: {net.brief_error(error)}")
        self.redraw_map()

    def toggle_tracks(self):
        self.radar.show_tracks = bool(self.var_tracks.get())
        self.redraw_map()

    def toggle_forecast(self):
        self.radar.show_forecast = bool(self.var_forecast.get())
        self.redraw_map()

    def toggle_schematic(self):
        """Переключить схематический вид карты."""
        self.radar.schematic_view = not self.radar.schematic_view
        self.var_schematic.set(int(self.radar.schematic_view))
        self.redraw_map()

    def fit_focus(self):
        """Показать на карте сразу все наши суда — даже те, что далеко в море."""
        try:
            self.radar.fit_vessels(self.core.port_focus_vessels(3000))
        except Exception as error:
            self.log(f"Масштаб по нашим судам: {net.brief_error(error)}")

    def redraw_map(self):
        """Строго наша обстановка: только суда, связанные с нашими портами.

        Идут в наш порт (Destination), стоят в нём или на рейде, идут к нам
        по курсу. Чужой трафик района на карту не попадает. Исключения два:
        выбранное вручную судно (иначе из таблицы выбираешь — и ничего не
        видно) и суда из списка `pinned_mmsis`.
        """
        try:
            port_only = bool(getattr(self, "var_port_only", None) is not None
                             and self.var_port_only.get())
            targets_only = bool(getattr(self.radar, "targets_only", False))
            # устаревшую позицию на радар не пускаем ни при каких настройках
            self.radar.show_stale = False
            allowed = None
            if port_only:
                # только причал и рейд: суда в море и на подходе не нужны
                vessels = self.core.port_vessels(600)
            else:
                vessels = self.core.port_focus_vessels(3000)
            if targets_only:
                allowed = set(self._targets.keys())
            try:
                approach = self.core.approach_mmsis()
            except Exception:
                approach = set()
            # судно, выбранное в любой вкладке, рисуем всегда — даже если по
            # правилам отбора его в списке радара нет (чужой порт, дальний
            # район, старая позиция)
            chosen = getattr(self.radar, "selected", None)
            if chosen:
                chosen = str(chosen)
                if chosen not in {str(v.get("mmsi")) for v in vessels}:
                    try:
                        row = self.store.vessel(chosen)
                    except Exception:
                        row = None
                    if row:
                        vessels = list(vessels) + [row]
            self.radar.draw(vessels, set(self._targets.keys()), [],
                            allowed_mmsi=allowed, approach_mmsi=approach)
        except Exception as error:
            self.log(f"Отрисовка радара: {net.brief_error(error)}")

    def select_vessel(self, mmsi):
        self.selected = mmsi
        self.radar.selected = mmsi
        self.load_watch_rule(mmsi)
        vessel = self.store.vessel(mmsi) or {}
        try:
            self.radar.focus_on(vessel.get("lat"), vessel.get("lon"))
        except Exception as error:
            self.log(f"Карта: не удалось показать судно {mmsi}: {net.brief_error(error)}")
        self.update_detail()
        self.update_track()
        self.load_photo(mmsi)
        self.redraw_map()
        # Паспорт неполный — просим дочитать его из внешних сервисов сейчас,
        # не дожидаясь пятнадцатиминутного цикла источника.
        vessel = self.store.vessel(mmsi) or {}
        if vessel and (not str(vessel.get("name") or "").strip()
                       or not vessel.get("type_code")):
            try:
                self.core.request_enrich(mmsi, vessel.get("name") or "")
            except Exception as error:
                self.log(f"Догрузка паспорта {mmsi}: {net.brief_error(error)}")

    def on_tree_double_click(self, event):
        tree = event.widget
        # Двойной щелчок в любой таблице открывает карточку — кроме вкладок,
        # где строки не про суда (стоянки, алерты, сервисы).
        allowed = []
        for name in ("sea_tree", "visits_tree", "visit_history_tree",
                     "expected_tree", "targets_tree"):
            widget = getattr(self, name, None)
            if widget is not None:
                allowed.append(widget)
        if hasattr(self, "targets_tree"):
            allowed.append(self.targets_tree)
        if hasattr(self, "forecast_tree"):
            allowed.append(self.forecast_tree)
        if hasattr(self, "traffic_tree"):
            allowed.append(self.traffic_tree)
        if hasattr(self, "forecast_all_tree"):
            allowed.append(self.forecast_all_tree)
        if tree not in allowed:
            return
        selection = tree.selection()
        if not selection:
            return
        tags = tree.item(selection[0], "tags") or ()
        mmsi = str(tags[0]) if tags else ""
        if not mmsi.isdigit():
            # в «Стоянках» и «Ожидаемых» теги заняты пометками, MMSI — в колонке
            for value in tree.item(selection[0], "values"):
                text = str(value).strip()
                if text.isdigit() and 6 <= len(text) <= 9:
                    mmsi = text
                    break
        if not mmsi:
            return
        self.radar.select(mmsi)
        self.select_vessel(mmsi)

    def update_track(self):
        if not self.selected:
            self.radar.track = []
            return
        try:
            self.radar.track = self.store.track(self.selected, self.config.get("history_days") or 7)
        except Exception:
            self.radar.track = []

    def scroll_detail(self, event):
        """Колесо мыши над карточкой: прокрутка без перехода наверх."""
        step = -1 if getattr(event, "delta", 0) > 0 else 1
        self.detail_text.yview_scroll(step * 3, "units")
        return "break"

    def update_detail(self, force=False):
        """Перерисовывает карточку, сохраняя позицию прокрутки.

        Карточка обновляется на каждом такте, потому что в ней есть время
        («связь 5 мин назад»); чтобы текст не прыгал наверх, запоминаем
        положение прокрутки и возвращаем его после перерисовки, а если текст
        не изменился — вообще ничего не трогаем.
        """
        try:
            view = self.detail_text.yview()
            top_line = self.detail_text.index("@0,0")
        except Exception:
            view, top_line = (0.0, 1.0), None
        report = self.detail_report(self.selected)
        if not force and report == self._detail_cache:
            return
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        self.detail_text.insert("1.0", report)
        self.detail_text.configure(state="disabled")
        self._detail_cache = report
        # Раскладка пересчитывается только после update_idletasks: без этого
        # «прокрутить к строке» упирается в старую высоту текста.
        self.detail_text.update_idletasks()
        if view[1] >= 0.999:
            self.detail_text.see("end")
        elif top_line:
            try:
                self.detail_text.yview(top_line)
            except Exception:
                self.detail_text.yview_moveto(view[0])
        else:
            self.detail_text.yview_moveto(view[0])

    # -- фото судна
    def load_photo(self, mmsi):
        """Загружает фото выбранного судна в фоне, чтобы окно не подвисало."""
        if not mmsi:
            self._photo_for = None
            self.clear_photo()
            return
        if mmsi == self._photo_for:
            return
        self._photo_for = mmsi
        vessel = self.store.vessel(mmsi) or {}
        self.clear_photo("фото: загружаю...")
        threading.Thread(target=self._photo_worker,
                         args=(mmsi, vessel.get("imo"), vessel.get("name")),
                         daemon=True, name=f"photo-{mmsi}").start()

    def _photo_worker(self, mmsi, imo, name=None):
        try:
            path, source = photos.fetch_with_source(mmsi, imo, PHOTO_DIR, name=name)
        except Exception:
            path, source = None, None
        self.events.put(("photo", (mmsi, path, source)))

    def show_photo(self, mmsi, path, source=None):
        if mmsi != self.selected:
            return
        if not path:
            self.clear_photo("фото: нет ни в одном из фото-источников")
            return
        try:
            from PIL import Image, ImageTk
        except ImportError:
            self.clear_photo("фото: нужна библиотека Pillow (pip install pillow)")
            return
        try:
            image = Image.open(path)
            image.thumbnail((300, 190))
            self._photo_image = ImageTk.PhotoImage(image)
            width, height = image.size
        except Exception as error:
            self.clear_photo(f"фото: не удалось открыть файл ({error.__class__.__name__})")
            return
        # У метки с картинкой width/height задаются в пикселях, а не в знаках.
        self.photo_label.configure(image=self._photo_image, text="",
                                   width=width, height=height)
        self.photo_note.configure(text=f"фото: {source or 'источник'}")

    def photo_status_text(self, key) -> str:
        return getattr(self, "_photo_checked", {}).get(key, "не проверялся")

    # ------------------------------------------- автообновление фотографий
    def photos_auto_text(self) -> str:
        try:
            minutes = float(self.config.get("photos_minutes") or 15)
        except (TypeError, ValueError):
            minutes = 15
        batch = int(self.config.get("photos_batch") or 25)
        state = "включено" if self.config.get("photos_auto", True) else "выключено"
        return (f"автообновление {state}: каждые {minutes:g} мин до {batch} судов"
                f" · добавлено за сеанс {getattr(self, '_photos_added', 0)}")

    def _on_photos_auto(self):
        self.config["photos_auto"] = bool(self.var_photos_auto.get())
        try:
            save_config(self.config, self.config_path)
        except OSError as error:
            self.log(f"Настройки фото: {net.brief_error(error)}")
        self.log("Фото: автообновление " + ("включено." if self.config["photos_auto"]
                                             else "выключено."))
        self.photo_auto_var.set(self.photos_auto_text())

    def start_photos_auto(self):
        self._photos_added = 0
        self._photos_checked = 0
        threading.Thread(target=self._photos_auto_worker, daemon=True,
                         name="photos-auto").start()

    def _photos_auto_worker(self):
        if self.core.stop_event.wait(120):
            return
        while not self.core.stop_event.is_set():
            try:
                if self.config.get("photos_auto", True):
                    self._photos_auto_pass()
            except Exception as error:
                self.log(f"Автообновление фото: {net.brief_error(error)}")
            try:
                minutes = float(self.config.get("photos_minutes") or 15)
            except (TypeError, ValueError):
                minutes = 15
            if self.core.stop_event.wait(max(300.0, minutes * 60.0)):
                break

    def _photos_auto_pass(self):
        """Добирает снимки для судов без фото, не блокируя окно."""
        batch = max(1, int(self.config.get("photos_batch") or 25))
        todo = []
        for row in self.store.vessels(3000):
            mmsi = str(row.get("mmsi") or "")
            if not mmsi:
                continue
            path = PHOTO_DIR / f"{mmsi}.jpg"
            try:
                if path.exists() and path.stat().st_size >= photos.MIN_IMAGE_BYTES:
                    continue
                # свежая пометка «фото нет»: повторять запрос раньше TTL незачем,
                # иначе проход тратит места на уже проверенных и не доходит до новых
                missing = PHOTO_DIR / f"{mmsi}.none"
                if (missing.exists()
                        and time.time() - missing.stat().st_mtime < photos.MISSING_TTL):
                    continue
            except OSError:
                continue
            todo.append(row)
        if not todo:
            return
        picked = todo[:batch]

        def grab(row):
            if self.core.stop_event.is_set():
                return None
            try:
                path, _source = photos.fetch_with_source(
                    str(row.get("mmsi")), row.get("imo"), PHOTO_DIR,
                    timeout=8, name=row.get("name"))
                return path
            except Exception:
                return None

        # четыре параллельных запроса: чужие сайты отвечают медленно,
        # последовательный проход растягивался на десятки минут
        added = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for path in pool.map(grab, picked):
                if path:
                    added += 1
        self._photos_added += added
        self._photos_checked += len(picked)
        text = self.photos_auto_text()
        try:
            self.root.after(0, lambda: self.photo_auto_var.set(text))
        except Exception:
            pass
        self.log(f"Фото: авто-проход — проверено {len(picked)}, добавлено {added}.")

    def check_photo_sources(self):
        """Проверяет каждый фото-источник отдельно, не блокируя окно."""
        if getattr(self, "_photo_busy", False):
            self.log("Проверка фото-источников уже идёт — подождите.")
            return
        self._photo_busy = True
        for var in getattr(self, "photo_status", {}).values():
            var.set("проверяю…")
        threading.Thread(target=self._check_photo_worker, daemon=True).start()

    def _check_photo_worker(self):
        try:
            results = photos.check_sources()
        except Exception as error:
            results = [{"key": key, "title": title, "ok": False,
                        "detail": net.brief_error(error)}
                       for key, title, _ in photos.PROVIDERS]
        finally:
            self._photo_busy = False
        checked = getattr(self, "_photo_checked", None)
        if checked is None:
            checked = self._photo_checked = {}
        for item in results:
            key = item.get("key")
            state = "отвечает" if item.get("ok") else "не отвечает"
            detail = item.get("detail") or ""
            text = state + (f" — {detail}" if detail and not item.get("ok") else "")
            checked[key] = text
            var = getattr(self, "photo_status", {}).get(key)
            if var is not None:
                try:
                    self.root.after(0, lambda v=var, t=text: v.set(t))
                except Exception:
                    pass
            self.log(f"Фото {item.get('title') or key}: {text}.")

    def clear_photo(self, note=""):
        self._photo_image = None
        self.photo_label.configure(image="", text="фото судна", height=9)
        self.photo_note.configure(text=note)

    def vessel_path_lines(self, mmsi):
        """Разбор пути судна за сутки для карточки: откуда, сколько прошло, куда идёт.

        Считается по нашим позициям AIS, поэтому у судна, которое программа
        видит впервые, путь будет коротким — это видно по числу точек.
        """
        now = datetime.now()
        try:
            track = self.store.track_between(mmsi, now - timedelta(hours=24), now)
        except Exception:
            return []
        path = analysis.track_path(track)
        if path.get("points", 0) < 2:
            return ["позиций за сутки мало: путь пока не считается"]
        lines = []
        parts = [f"точек: {path['points']}", f"прошло {path['km']:.0f} км"]
        if path.get("avg_kn"):
            parts.append(f"средний ход на ходу {path['avg_kn']:.1f} уз")
        lines.append(", ".join(parts))
        start = path.get("first_at")
        lines.append(f"откуда: {self.coord_text(path['first_lat'], path['first_lon'])}"
                     + (f" в {start:%d.%m %H:%M}" if start else "")
                     + f", оттуда смещение {path['straight_km']:.0f} км "
                       f"на {path['compass']}")
        return lines

    @staticmethod
    def card_section(title, lines):
        """Раздел карточки: пустые разделы не печатаются вовсе."""
        body = [str(line) for line in lines if line not in (None, "")]
        if not body:
            return []
        return ["", f"── {title} " + "─" * max(2, 34 - len(title))] + body

    def destination_lines(self, vessel):
        """Что известно о конечном пункте: заявка, история заходов и расчёт."""
        try:
            info = self.core.destination_analysis(vessel)
        except Exception as error:
            return [f"анализ недоступен: {net.brief_error(error)}"]
        rows = [f"Заявлено судном: {info.get('declared') or '—'}"]
        port = info.get("declared_port") or {}
        if port:
            rows.append(f"  это наш порт: {port.get('label') or port.get('name')}")
        elif info.get("guess"):
            target = info["guess"]
            name = target["port"].get("label") or target["port"].get("name")
            rows.append(f"По курсу и скорости похоже на {name}: "
                        f"{fmt_number(target.get('km'))} км, отклонение "
                        f"{fmt_number(target.get('offset'))}°")
        if info.get("next_port"):
            rows.append(f"Следующий порт (GFW): {info['next_port']}")
        visits = info.get("visits") or []
        source = info.get("history_source") or "GFW"
        if visits:
            rows.append(f"Заходы по данным {source} (конечный порт захода):")
            for visit in visits[:6]:
                start = str(visit.get("start") or "")[:10]
                end = str(visit.get("end") or "")[:10]
                if not end and start:
                    end = "на месте"
                span = ""
                if visit.get("hours"):
                    try:
                        span = f", {span_text(float(visit['hours']))}"
                    except (TypeError, ValueError):
                        span = ""
                rows.append(f"  • {visit.get('port')}: {start} → {end}{span}")
            usual = info.get("usual")
            if usual:
                rows.append(f"Чаще всего ходит в {usual[0]} — {usual[1]} из "
                            f"{len(visits)} учтённых заходов")
        else:
            rows.append("Истории заходов пока нет: GFW обновляется раз в час, "
                        "MarineTraffic.live — раз в два часа")
        if info.get("error"):
            rows.append(f"GFW: {info['error']}")
        if info.get("checked"):
            rows.append(f"GFW проверен: {str(info['checked']).replace('T', ' ')[:16]}")
        return rows

    def detail_report(self, mmsi):
        if not mmsi:
            return ("Кликните по судну на радаре или дважды щёлкните строку\n"
                    "в списке «Все суда», чтобы увидеть карточку.\n\n"
                    "Красные точки — цели, проходящие фильтр.\n"
                    "Жёлтые — танкеры. Серые — остальные суда.")
        vessel = self.store.vessel(mmsi)
        if not vessel:
            expected = portcalls.expected_for_mmsi(mmsi)
            if not expected:
                return "Судно не найдено — возможно, оно ушло из района."
            head = [str(expected.get("name") or mmsi), f"MMSI {mmsi}",
                    flags.flag_text(mmsi)]
            body = self.card_section("ОЖИДАЕТСЯ В ПОРТУ", [
                f"Порт: {expected.get('port') or '—'} (наш порт)",
                f"Тип: {expected.get('type') or '—'}",
                f"Заявленный ETA: {expected.get('eta') or '—'} (UTC, передал капитан)",
                f"Последний сигнал: {expected.get('last_heard') or '—'}",
                "Позиции нет: судно в зоне, которую живые потоки пока не покрывают. "
                "Список ведёт AIS-catcher (открытая сеть приёмников).",
            ])
            links = self.card_section("ССЫЛКИ", [
                f"  • {title}: {url}"
                for title, url in portcalls.registry_links(None, mmsi)
            ] + [f"  • {title}: {url}"
                 for title, url in portcalls.tracking_links(mmsi, expected.get("name"))])
            return "\n".join(head + body + links)

        # ---- шапка: кто это
        ids = [f"MMSI {mmsi}"]
        if vessel.get("imo"):
            ids.append(f"IMO {vessel['imo']}")
        if vessel.get("callsign"):
            ids.append(f"позывной {vessel['callsign']}")
        _, iso2, _ = flags.flag_for_mmsi(mmsi)
        head = [str(vessel.get("name") or mmsi), " · ".join(ids),
                flags.flag_text(mmsi) + (f" ({iso2})" if iso2 else "")
                + f" · {vessel.get('type_label') or 'тип не передан'}"]

        # ---- где сейчас
        where = list(self.coords_lines(vessel, mmsi))
        age = core_module.position_age_hours(vessel)
        if age is not None and age > self.core.stale_hours():
            where.append("⚠ точка выше порога свежести: по ней нельзя судить, "
                         "куда судно идёт сейчас")
        if vessel.get("lat") is None or vessel.get("lon") is None:
            where.append("Позиция неизвестна: на карту не нанесено, судно есть "
                         "в списках и в боте")

        # ---- рейс: куда и когда
        voyage = []
        destination = str(vessel.get("destination") or "").strip()
        voyage.append(f"Назначение: {destination or '—'}")
        try:
            changes = self.store.destination_changes(mmsi, 5)
        except Exception:
            changes = []
        if changes:
            history = "; ".join(
                f"{item['old'] or '—'} → {item['new']} ({self.fmt_time(item['at'])})"
                for item in reversed(changes))
            voyage.append(f"  менялось: {history}")
        declared = parse_iso(vessel.get("eta_declared"))
        if declared:
            expired = declared < datetime.now() - timedelta(hours=6)
            note = (" — срок прошёл, капитан его не обновил" if expired else "")
            voyage.append(f"Срок прибытия (AIS): {fmt_moment(declared)} — передаёт "
                          f"капитан, время в UTC{note}")
        else:
            voyage.append("Срок прибытия (AIS): капитан не передавал")
        trip = self.core.voyage(vessel)
        if trip:
            port_name = trip.get("port_label") or trip.get("port")
            if trip.get("in_port"):
                voyage.append(f"До прибытия: уже в порту {port_name}")
            elif trip.get("hours") is not None:
                voyage.append(f"До прибытия: {duration_text(trip['hours'])} "
                              f"({fmt_moment(trip['eta'])}), "
                              f"{fmt_number(trip['distance_km'])} км до {port_name}")
            else:
                voyage.append(f"До прибытия: скорость слишком мала для расчёта "
                              f"({fmt_number(trip['distance_km'])} км до {port_name})")
        target = self._targets.get(mmsi)
        if target and target.get("eta_calc"):
            voyage.append(f"Прибытие (расчёт): {fmt_moment(target['eta_calc'])} "
                          f"{duration_text(target.get('eta_hours'))}, "
                          f"{fmt_number(target.get('distance_km'))} км")
        expected = portcalls.expected_for_mmsi(mmsi)
        if expected:
            heard = expected.get("last_heard") or "—"
            eta = expected.get("eta") or "—"
            if portcalls.expected_is_stale(expected, self.expected_fresh_hours()):
                # сигнал недельной давности и ETA месячной давности нельзя
                # показывать как действующее ожидание: судно уже ушло
                voyage.append(f"Ожидание в {expected.get('port')} устарело: "
                              f"сигнал {heard}, ETA {eta} — не учитывается")
            else:
                voyage.append(f"Ожидается в {expected.get('port')}: ETA {eta} "
                              f"(AIS-catcher, сигнал {heard})")
        voyage += self.forecast_lines(vessel)

        # ---- порт и стоянка
        berth_rows = []
        try:
            info = self.core.berth_info(mmsi)
        except Exception as error:
            info = {"berth": None, "last_stop": None, "since": None}
            self.log(f"Причал по истории: {net.brief_error(error)}")
        stay = self.core.port_stay(vessel)
        if stay:
            stay_port = stay.get("port_label") or stay.get("port")
            parts = []
            if stay.get("current_hours") is not None:
                parts.append(f"стоит {span_text(stay['current_hours'])}")
            if stay.get("typical_hours"):
                scope = ("по истории судна" if stay.get("scope") == "судно"
                         else "по истории порта")
                parts.append(f"обычно {span_text(stay['typical_hours'])} "
                             f"({scope}, визитов {stay.get('visits', 0)})")
            if stay.get("remaining_hours") is not None:
                parts.append(f"осталось примерно "
                             f"{span_text(stay['remaining_hours'])}")
            berth_rows.append(f"Стоянка в {stay_port}: "
                              + ("; ".join(parts) if parts else "наблюдений пока нет"))
        if vessel.get("port"):
            berth_rows.append(f"В порту: {vessel['port']}")
        berth = info.get("berth")
        if berth:
            spread = (f", разброс {berth['spread_m']:.0f} м"
                      if berth.get("spread_m") else "")
            basis = " по своему треку" if berth.get("source") == "трек" else ""
            berth_rows.append(
                f"Чаще всего разгружался: причал {berth['port']} "
                f"({berth['lat']:.5f}, {berth['lon']:.5f}) — стоянок "
                f"{berth['visits']}{spread}{basis}")
            try:
                spot = self.core.berth_place(berth["lat"], berth["lon"])
            except Exception:
                spot = None
            if spot:
                berth_rows.append(f"Точка разгрузки: {self.core.place_text(spot)}")
        else:
            try:
                usual = self.store.usual_port(mmsi)
            except Exception:
                usual = None
            if usual and usual.get("port"):
                port = self.core.port_by_name(usual["port"])
                if port and port.get("lat") is not None and port.get("lon") is not None:
                    place = f"{float(port['lat']):.4f}, {float(port['lon']):.4f}"
                else:
                    place = "координаты не заданы"
                berth_rows.append(f"Чаще всего разгружался: {usual['port']} ({place}) — "
                                  f"стоянок {usual['visits']}; точное место стоянки "
                                  f"в истории не сохранилось, это центр порта")
            stop = info.get("last_stop")
            if stop:
                moment = stop.get("ended")
                when = f"{moment:%d.%m %H:%M}" if moment else "—"
                if stop.get("km") is not None and stop["km"] <= 50:
                    distance = f", {stop['km']:.0f} км от {stop['port']}"
                else:
                    distance = ", вне наших портов — к разгрузке у нас не относится"
                berth_rows.append(
                    f"Стоянок у наших портов в истории нет. Последняя стоянка в базе: "
                    f"{stop['lat']:.4f}, {stop['lon']:.4f} — {when}{distance}")
            elif not usual:
                since = info.get("since")
                since_text = (f"; в базе с {since[8:10]}.{since[5:7]} {since[11:16]}"
                              if since else "")
                berth_rows.append("Стоянок у наших портов в истории нет"
                                  f"{since_text} — судно ещё не заходило к нам")
        try:
            departures = self.store.departures(mmsi, 5)
        except Exception:
            departures = []
        if departures:
            berth_rows.append("Визиты (время стоянки):")
            for visit in departures:
                entered = parse_iso(visit.get("entered_at"))
                left_at = parse_iso(visit.get("left_at"))
                left = self.fmt_time(visit.get("left_at")) if left_at else "на месте"
                span = ""
                if entered:
                    finish = left_at or datetime.now()
                    span = f", {span_text((finish - entered).total_seconds() / 3600)}"
                if left_at is None:
                    span += " (идёт)"
                visit_cargo = visit.get("cargo_kind") or ""
                drafts = ""
                if visit.get("draft_in") is not None or visit.get("draft_out") is not None:
                    drafts = (f" · осадка {fmt_number(visit.get('draft_in'))} → "
                              f"{fmt_number(visit.get('draft_out'))} м")
                berth_rows.append(
                    f"  {visit['port']}: {self.fmt_time(visit.get('entered_at'))} → "
                    f"{left}{span}" + (f" · {visit_cargo}" if visit_cargo else "")
                    + drafts)

        # ---- само судно
        ship = [f"Размеры: {self.size_text(vessel)}"]
        draft_value = vessel.get("draft")
        ship.append("Осадка: " + (f"{fmt_number(draft_value)} м" if draft_value
                                  else "не передана"))
        cargo_info = self.core.cargo_estimate(vessel)
        if cargo_info:
            share = cargo_info.get("load_share")
            if share is None:
                ship.append(f"Груз (оценка): ≈ {fmt_tons(cargo_info['cargo_t'])} т; "
                            f"доля дедвейта неизвестна — полную осадку судна "
                            f"программа ещё не видела")
            else:
                ship.append(f"Груз (оценка): ≈ {fmt_tons(cargo_info['cargo_t'])} т "
                            f"({round(share * 100)} % дедвейта ≈ "
                            f"{fmt_tons(cargo_info['deadweight_t'])} т)")
            ship.append(f"  расчёт: {fmt_number(cargo_info['length_m'])} × "
                        f"{fmt_number(cargo_info['beam_m'])} м, Cb "
                        f"{cargo_info['block_coefficient']:.2f}, осадка "
                        f"{fmt_number(cargo_info['draft_m'])} из "
                        f"{fmt_number(cargo_info['full_draft_m'])} м "
                        f"({cargo_info['full_draft_source']}), порожнее ≈ "
                        f"{fmt_tons(cargo_info['lightship_t'])} т")
            if cargo_info.get("in_ballast"):
                ship.append("  похоже, судно идёт в балласте: груза мало, "
                            "остальное — балласт и запасы")
        elif vessel.get("draft"):
            ship.append("Груз (оценка): нет длины и ширины корпуса — "
                        "судно их ещё не передавало")
        kind, kind_detail = cargo.cargo_kind(vessel.get("type_code"))
        if kind:
            ship.append(f"Что везёт: {kind} — {kind_detail}")
            ship.append("  (название груза AIS не передаёт: подпись по типу судна)")

        # ---- путь и наблюдения
        path_rows = []
        path_lines = self.vessel_path_lines(mmsi)
        if path_lines:
            path_rows += [f"• {line}" for line in path_lines]
        signals = self.core.vessel_signals(vessel)
        if signals:
            path_rows.append("Признаки:")
            path_rows += [f"  • {signal}" for signal in signals]
        math_rows = []
        math_lines = self.core.vessel_math(vessel)
        if math_lines:
            math_rows += [f"• {line}" for line in math_lines]

        # ---- источники
        source_rows = []
        try:
            sources_line = self.core.sources_text(mmsi)
        except Exception:
            sources_line = ""
        if sources_line:
            source_rows.append(sources_line)
        try:
            fields_line = self.core.field_sources_text(mmsi)
        except Exception:
            fields_line = ""
        if fields_line:
            source_rows.append(fields_line)
        gfw_entry = portcalls.gfw_vessel(None, mmsi)
        if gfw_entry:
            source_rows.append(portcalls.gfw_profile_text(gfw_entry))
        gfw_text = portcalls.gfw_gap_text(gfw_entry)
        if gfw_text:
            source_rows.append(gfw_text)

        # ---- статус
        if target:
            status = ["ЦЕЛЬ: идёт к нашему порту",
                      f"Маршрут: {target['origin']} → {target['destination_port']}",
                      f"Вышел из порта: {self.fmt_time(target.get('departed_at'))}"]
        else:
            status = ["Не цель: " + self.explain(vessel)]

        # ---- ссылки
        links = []
        imo_key = vessel.get("imo") or mmsi
        links.append(f"• VesselFinder: https://www.vesselfinder.com/vessels/details/{imo_key}")
        links.append(f"• MarineTraffic: https://www.marinetraffic.com/en/ais/details/ships/mmsi:{mmsi}")
        links.append(f"• MyShipTracking: https://www.myshiptracking.com/vessels?mmsi={mmsi}")
        links.append(f"• AIS Stream: https://aisstream.io/v0/stream?mmsi={mmsi}")
        links.append(f"• AIS Hub: https://www.aishub.net/vessels/mmsi:{mmsi}")
        links.append("• Digitraffic: https://www.digitraffic.fi/en/marine-traffic/"
                     f"?mmsi={mmsi}")
        for title, url in portcalls.registry_links(vessel.get("imo"), mmsi):
            links.append(f"• {title}: {url}")
        maps = [f"  • {title}: {url}"
                for title, url in portcalls.tracking_links(mmsi, vessel.get("name"))]

        destination_rows = self.destination_lines(vessel)
        result = (head
                  + self.card_section("ГДЕ СЕЙЧАС", where)
                  + self.card_section("РЕЙС", voyage)
                  + self.card_section("НАЗНАЧЕНИЕ И ЗАХОДЫ", destination_rows)
                  + self.card_section("ПОРТ И СТОЯНКА", berth_rows)
                  + self.card_section("СУДНО", ship)
                  + self.card_section("ПУТЬ И ПРИЗНАКИ", path_rows)
                  + self.card_section("РАСЧЁТЫ ПО НАБЛЮДЕНИЯМ", math_rows)
                  + self.card_section("ИСТОЧНИКИ ДАННЫХ", source_rows)
                  + self.card_section("СТАТУС", status)
                  + self.card_section("ПРОВЕРИТЬ В ДРУГИХ СЕРВИСАХ", links)
                  + self.card_section("КАРТЫ СУДОВ", maps))
        return "\n".join(result)

    def coord_place(self, lat, lon) -> str:
        """Ближайший наш порт и расстояние до него — по текущей точке."""
        try:
            ports = self.config.get("ports") or []
        except Exception:
            ports = []
        best = None
        for port in ports:
            try:
                km = geo.haversine_km(lat, lon, float(port["lat"]), float(port["lon"]))
            except (KeyError, TypeError, ValueError):
                continue
            if best is None or km < best[0]:
                best = (km, port.get("name") or "")
        if not best:
            return ""
        return f"{best[0]:.1f} км от {best[1]}"

    def coords_lines(self, vessel, mmsi):
        """Блок «текущие координаты»: пересчитывается на каждом такте окна.

        Координаты берутся из базы заново, а не из текста карточки, поэтому
        новая точка от любого источника появляется через секунду-две после
        записи — без нажатия «Обновить».
        """
        lat, lon = vessel.get("lat"), vessel.get("lon")
        if lat is None or lon is None:
            return ["нет данных AIS: позиция судна неизвестна"]
        lat, lon = float(lat), float(lon)
        stamp = parse_iso(core_module.position_stamp(vessel))
        age = core_module.position_age_hours(vessel)
        age_text = span_text(age) if age is not None else "неизвестно"
        course = fmt_number(vessel.get("cog"))
        lines = [f"{lat:.5f}, {lon:.5f} · ход {fmt_number(vessel.get('sog'))} уз · "
                 f"курс {course}" + ("°" if course not in ("—", "") else "")]
        where = self.coord_place(lat, lon)
        position = f"позиция {age_text} назад"
        if stamp:
            position += f" ({stamp:%d.%m %H:%M:%S})"
        lines.append(position + (f" · {where}" if where else ""))
        note = getattr(self, "_auto_state", None) or {}
        if str(note.get("mmsi")) == str(mmsi) and note.get("at"):
            lines.append(f"автообновление {note['at']:%H:%M:%S}: "
                         f"{note.get('text') or 'запрос отправлен'}")
        else:
            lines.append(f"автообновление включено, раз в "
                         f"{AUTO_REFRESH_SECONDS:.0f} с")
        return lines

    def auto_refresh_selected(self, force=False):
        """Перезапрашивает выбранное судно, чтобы координаты были свежими.

        Окно читает базу каждые две секунды, но новую точку надо у кого-то
        спросить: раз в минуту просим Open Waters и карточку сайта ответить
        по конкретному судну. Так открытая карточка не «замерзает» на старой
        точке, даже если судна нет в общем потоке AIS.
        """
        mmsi = str(self.selected or "")
        if not mmsi or getattr(self, "_auto_busy", False):
            return
        if not (self.core.running() or getattr(self.core, "feed_elsewhere", False)):
            return
        now = time.monotonic()
        if not force and now - getattr(self, "_auto_at", 0.0) < AUTO_REFRESH_SECONDS:
            return
        self._auto_at = now
        self._auto_busy = True
        threading.Thread(target=self._auto_refresh_worker, args=(mmsi,),
                         daemon=True).start()

    def refresh_card_click(self):
        """Кнопка у карточки: спросить позицию по выбранному судну сейчас."""
        if not self.selected:
            self.card_note_var.set("судно не выбрано")
            return
        self.card_note_var.set("запрашиваю ShipFinder, Open Waters и карточку сайта…")
        self.auto_refresh_selected(force=True)

    def _auto_refresh_worker(self, mmsi):
        text = ""
        try:
            result = self.core.refresh_vessel_now(mmsi)
            text = str(result.get("text") or "")
        except Exception as error:
            text = f"ошибка: {net.brief_error(error)}"
        finally:
            self._auto_busy = False
            self._auto_state = {"mmsi": mmsi, "at": datetime.now(), "text": text}
            # в подписи у карточки — короткая строка: полный ответ по шести
            # источникам растягивал панель на несколько строк
            note = text or "ответа нет"
            if len(note) > 120:
                cut = note[:120].rsplit(";", 1)[0]
                note = (cut or note[:117]).rstrip(" ;,") + "…"
            try:
                stamp = datetime.now().strftime("%H:%M:%S")
                self.root.after(0, lambda: self.card_note_var.set(
                    f"{stamp}: {note}"))
            except Exception:
                pass

    def forecast_lines(self, vessel):
        """Блок карточки: прогноз пути на 3 суток вперёд.

        Если в Destination наш порт — линия ведёт в него и показывает время
        прибытия. Если нет — прогноз идёт по текущему курсу и скорости:
        где судно окажется через сутки, двое и трое.
        """
        ports = self.config.get("ports") or []
        port = forecast.target_port(vessel, ports)
        if vessel.get("lat") is None or vessel.get("lon") is None:
            return []
        if ports and geo.port_at(vessel.get("lat"), vessel.get("lon"), ports):
            return []
        track = None
        if getattr(self, "radar", None) is not None and vessel.get("mmsi") == self.selected:
            track = self.radar.track
        speed, course, source = forecast.estimates(vessel, track)
        try:
            points = forecast.route(vessel, ports, track=track)
        except Exception:
            points = []
        if len(points) < 2:
            if speed is None or not (forecast.MIN_SPEED_KNOTS <= speed <= 40):
                return ["Прогноз пути: не строится — AIS не передал скорость"]
            return [f"Прогноз пути: не строится — нет курса (скорость "
                    f"{fmt_number(speed)} уз, но судно не передало COG/heading)"]
        name = (port or {}).get("name")
        if port:
            head = (f"Прогноз пути до {name} (до {int(forecast.MAX_DAYS)} сут, "
                    f"скорость {fmt_number(speed)} уз — {source}):")
        else:
            head = (f"Прогноз пути по курсу на {int(forecast.MAX_DAYS)} сут "
                    f"({forecast.course_text(course)}, скорость {fmt_number(speed)} уз — "
                    f"{source}):")
        lines = [head]
        daily = [point for point in forecast.daily_points(points) if point["hours"] > 0]
        for point in daily:
            index = next((i for i, item in enumerate(points) if item is point), None)
            passed = forecast.distance_text(points, index) if index is not None else None
            where = f"{point['lat']:.2f}, {point['lon']:.2f}"
            if port:
                km = geo.haversine_km(point["lat"], point["lon"],
                                      float(port["lat"]), float(port["lon"]))
                tail = f"{fmt_number(round(km))} км до {name}"
            else:
                tail = (f"пройдёт {fmt_number(round(passed))} км"
                        if passed is not None else "")
            lines.append(f"  {point['label']:<8} {point['at']:%d.%m %H:%M} · {where}"
                         + (f" · {tail}" if tail else ""))
        if port:
            lines.append("  " + forecast.summary(points, name))
        else:
            lines.append("  конечная точка — по текущему курсу без учёта поворотов; "
                         "если судно сменит курс, линия сдвинется")
        return lines

    def explain(self, vessel) -> str:
        if not ais_feed.is_tanker_code(vessel.get("type_code")):
            return "не танкер: нужен AIS Type 80–89."
        destination = vessel.get("destination") or ""
        if not port_matches(destination, self.config.get("filter_destinations")):
            return (f"назначение «{destination or '—'}» не входит в "
                    f"{', '.join(self.config.get('filter_destinations') or [])}.")
        departure = self.store.last_departure(vessel["mmsi"],
                                             self.config.get("trip_window_hours") or 96)
        if not departure:
            return ("танкер идёт куда нужно, но откуда он вышел — пока неизвестно: "
                    "нужно, чтобы судно прошло через геозону порта при работающей программе.")
        if not port_matches(departure["port"], self.config.get("filter_origins")):
            return (f"вышел из {departure['port']}, а нужны "
                    f"{', '.join(self.config.get('filter_origins') or [])}.")
        if (vessel.get("sog") or 0) < float(self.config.get("min_speed_knots") or 0):
            return "скорость ниже порога: судно стоит."
        if vessel.get("port") and port_matches(vessel["port"],
                                               self.config.get("filter_destinations")):
            return "уже в порту назначения."
        return "условия выполняются, но алерт уже был или выключен."

    def fmt_time(self, value) -> str:
        moment = parse_iso(value)
        return moment.strftime("%d.%m.%Y %H:%M") if moment else "—"

    @staticmethod
    def short_error(error) -> str:
        """Короткая причина для шапки окна: подробности остаются в журнале."""
        text = str(error or "")
        if "429" in text:
            return "· лимит подключений (429), ждём"
        if "401" in text or "403" in text:
            return "· ключ не принят"
        if "ключ" in text.lower():
            return ("· нужен ключ AISStream" if "aisstream" in text.lower()
                    else "· ключ не принят сервисом")
        if not text:
            return ""
        return "· " + text.split(".")[0][:60]

    def eta_text(self, target) -> str:
        """Компактное прибытие для таблицы: расчёт + заявленный срок из AIS."""
        parts = []
        if target.get("eta_calc"):
            parts.append(f"{target['eta_calc']:%d.%m %H:%M} "
                         f"({duration_text(target.get('eta_hours'))})")
        declared = parse_iso(target.get("eta_declared"))
        if declared:
            parts.append(f"AIS: {declared:%d.%m %H:%M}")
        return " · ".join(parts) if parts else "—"

    # -- периодические обновления
    def fast_tick(self):
        try:
            self._fast_tick()
        except Exception as error:
            self.log(f"Обновление окна: {net.brief_error(error)}")
        finally:
            try:
                self.root.after(700, self.fast_tick)
            except Exception:
                pass

    def _watchdog(self):
        """Сторож: поднимает приём заново, если потоки встали или база молчит.

        Молчаливая остановка потока выглядит как «старые данные»: окно живо,
        но новые позиции не приходят. Раз в минуту проверяем живость потоков
        и свежесть базы; перезапуск — не чаще раза в 10 минут.
        """
        now = time.monotonic()
        if now - getattr(self, "_watchdog_at", 0.0) < 60:
            return
        self._watchdog_at = now
        born = getattr(self, "_watchdog_born", None)
        if born is None:
            # первые минуты после запуска база ещё наполняется — не мешаем
            self._watchdog_born = now
            return
        if now - born < 180:
            return
        if getattr(self.core, "feed_elsewhere", False):
            return
        alive = False
        try:
            alive = self.core.running()
        except Exception:
            alive = False
        silence = 0.0
        try:
            silence = self.core.feed_silence_minutes()
        except Exception:
            silence = 0.0
        if alive and silence < 15.0:
            return
        if now - getattr(self, "_watchdog_restart_at", -1e9) < 600:
            return
        self._watchdog_restart_at = now
        reason = ("потоки AIS остановились" if not alive
                  else f"в базу не приходят позиции {silence:.0f} мин")
        # пишем напрямую в файл: если приложение всё же завершится,
        # строка останется и будет видна причина
        self.append_log(f"Сторож: {reason} — перезапускаю подключения.")
        try:
            with (DATA_DIR / "watchdog.log").open("a", encoding="utf-8") as handle:
                handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {reason}\n")
        except OSError:
            pass
        try:
            self.restart_core()
        except Exception as error:
            self.log(f"Сторож: перезапуск не удался ({net.brief_error(error)}).")

    def _fast_tick(self):
        self._watchdog()
        state = self.core.feed_state()
        if getattr(self.core, "feed_elsewhere", False) and not self.core.running():
            conn = "поток: принимает другой процесс · данные из общей базы"
        elif not state["running"]:
            conn = "поток остановлен"
        elif state["connected"]:
            conn = "поток: на связи"
        else:
            conn = f"поток: переподключение {self.short_error(state.get('error'))}".strip()
        conn += " · живой AIS: реальные суда"
        failover = self.core.failover_state()
        if failover.get("active"):
            conn += (f" · резерв: Open Waters/ShipFinder "
                     f"({failover.get('silence', 0):.0f} мин тишины)")
        self.conn_var.set(conn)
        self.update_feed_status()
        self.stats_var.set(
            f"сообщений AIS: {self.core.stats['events']} · точек записано: "
            f"{self.core.stats['positions']} · алертов: {self.core.stats['alerts']}")
        self.redraw_map()

    def update_feed_status(self):
        """Показывает состояние каждого канала на вкладке «Подключение»."""
        labels = getattr(self, "feed_status", None)
        if not labels:
            return
        states = {}
        mmsi_states = []
        try:
            for state in self.core.feeds_state():
                name = state.get("name") or ""
                if "слежение по MMSI" in name:
                    # соединений слежения несколько: показываем их сводкой
                    mmsi_states.append(state)
                elif name.startswith("AISStream"):
                    states["ais"] = state
                elif name.startswith("Open Waters"):
                    states["ow"] = state
                elif name.startswith("Снимок"):
                    states["snap"] = state
        except Exception:
            states, mmsi_states = {}, []
        running = self.core.running()
        elsewhere = bool(getattr(self.core, "feed_elsewhere", False))
        service_state = getattr(self.core, "service_status", {}) or {}
        for key, var in labels.items():
            if key == "mmsi":
                if not running:
                    text = ("принимает другой процесс (общая база)"
                            if elsewhere else "не запущен")
                elif mmsi_states:
                    live = sum(1 for row in mmsi_states if row.get("connected"))
                    events = sum(int(row.get("events") or 0) for row in mmsi_states)
                    text = (f"{live} из {len(mmsi_states)} на связи, "
                            f"сообщений {events}")
                else:
                    text = "отключено в настройках"
                if var.get() != text:
                    var.set(text)
                continue
            if key == "bulk":
                enabled = bool(self.config.get("bulk_refresh_enabled", True))
                last = getattr(self.core, "last_bulk", None) or {}
                if not enabled:
                    text = "выключено в настройках"
                elif last.get("at"):
                    text = (f"проход {last['at']:%H:%M:%S}: обновлено "
                            f"{last.get('updated', 0)} из {last.get('checked', 0)}, "
                            f"в базе {last.get('total', '?')}")
                else:
                    text = "ждёт первого прохода"
                if var.get() != text:
                    var.set(text)
                continue
            if key not in ("ais", "ow", "snap"):
                # внешние API: берём актуальный статус из ядра (в том числе
                # если сигнал пришёл раньше, чем окно успело его показать)
                text = service_state.get(key)
                if not text:
                    text = self.service_status_text(key)
                if var.get() != text:
                    var.set(text)
                continue
            state = states.get(key)
            mmsi_live = sum(1 for row in mmsi_states if row.get("connected"))
            mmsi_events = sum(int(row.get("events") or 0) for row in mmsi_states)
            if (key == "ais" and mmsi_states and running
                    and not self.config.get("use_area_feed", True)):
                # Районного потока нет, но ключ работает: три соединения заняты
                # слежением по MMSI. Без этой строки строка AISStream читается
                # как «AISStream отключён», хотя он подключён.
                text = (f"районный поток выключен · слежение по MMSI: "
                        f"{mmsi_live} из {len(mmsi_states)} на связи, "
                        f"сообщений {mmsi_events}")
            elif not running:
                text = "принимает другой процесс (общая база)" if elsewhere else "не запущен"
            elif not state:
                text = "отключён в настройках"
            elif state.get("connected"):
                text = f"на связи, сообщений {state.get('events', 0)}"
            elif state.get("error"):
                text = f"переподключение: {self.short_error(state.get('error'))}".strip()
            else:
                text = "переподключение"
            if key == "ais" and mmsi_states and "слежение по MMSI" not in text:
                text += (f" · MMSI-слежение: {mmsi_live} из {len(mmsi_states)} на связи, "
                         f"сообщений {mmsi_events}")
            if var.get() != text:
                var.set(text)

    PROBLEM_WORDS = ("ошибк", "error", "invalid", "not found", "не найден",
                     "не найдена", "не принят", "нет ответа", "не отвечает",
                     "не удалось", "лимит", "429", "401", "403", "503",
                     "отказ", "timeout", "timed out", "unavailable",
                     "cloudflare", "rate limited", "недоступен")


    def open_site(self, url):
        """Открывает сайт сервиса; если система не смогла — копирует ссылку.

        Молчаливый отказ webbrowser.open выглядел как кнопка, которая ничего
        не делает: в журнале и буфере обмена теперь видно, что произошло.
        """
        text = str(url or "").strip()
        if not text:
            return
        opened = False
        try:
            opened = bool(webbrowser.open(text))
        except Exception as error:
            self.log(f"Сайт {text}: браузер не открылся — {net.brief_error(error)}")
        if not opened:
            try:
                if sys.platform.startswith("win"):
                    os.startfile(text)  # noqa: S606  (штатное открытие в Windows)
                    opened = True
            except Exception as error:
                self.log(f"Сайт {text}: открыть не удалось — {net.brief_error(error)}")
        if opened:
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
            self.log(f"Сайт {text}: браузер не открылся, ссылка скопирована в буфер.")
        except Exception:
            self.log(f"Сайт {text}: браузер не открылся.")

    # Имена живых потоков — для плашки: в ядре они называются по-английски
    FEED_TITLES = {"ais-feed": "AISStream", "ais-feed-ow": "Open Waters AIS",
                   "ais-snapshot": "Снимок района"}

    def feed_title(self, name) -> str:
        """Понятное название потока; пусто — если у него есть свой статус."""
        name = str(name or "")
        if name.startswith("service-"):
            # у сервисов есть отдельный статус с названием — второй раз не надо
            return ""
        if name.startswith("ais-feed-mmsi"):
            return "Слежение по MMSI"
        return self.FEED_TITLES.get(name) or name

    def collect_problems(self):
        """Текущие ошибки связи и ключей — короткими строками для шапки."""
        problems = []
        try:
            states = self.core.feeds_state()
        except Exception:
            states = []
        for state in states:
            if state.get("connected"):
                continue
            title = self.feed_title(state.get("name"))
            if not title:
                continue
            error = str(state.get("error") or "").strip()
            if error:
                problems.append(f"{title}: {self.short_error(error).lstrip('· ')}")
        titles = {key: value[0] for key, value in SERVICE_SITES.items()}
        for key, text in (getattr(self.core, "service_status", {}) or {}).items():
            text = str(text or "")
            low = text.lower()
            if not text or not any(word in low for word in self.PROBLEM_WORDS):
                continue
            name = str(key).split("-")[-1]
            title = titles.get(name) or name.upper()
            problems.append(f"{title}: {text}")
        seen, unique = set(), []
        for item in problems:
            item = " ".join(str(item).split())
            if item in seen:
                continue
            seen.add(item)
            unique.append(item)
        return unique

    def update_connection_problems(self):
        """Плашка на вкладке «Подключение»: что мешает связи и что с этим делать.

        В главном окне красных полос нет: они перекрывали карту и списки,
        а решать проблему всё равно на этой вкладке — рядом с ключами.
        """
        var = getattr(self, "connection_problem_var", None)
        if var is None:
            return
        problems = self.collect_problems()
        if not problems:
            text = ("✓ Ошибок нет: все включённые каналы и сервисы на связи.\n"
                    "Если данных по судну всё равно нет, проверьте галочку канала "
                    "и ключ ниже, затем нажмите «Проверить».")
        else:
            lines = [f"⚠ Не отвечают: {len(problems)} из подключений — остальные "
                     f"каналы данные получают:"]
            for index, item in enumerate(problems[:6], 1):
                lines.append(f"  {index}. {item}")
            if len(problems) > 6:
                lines.append(f"  … и ещё {len(problems) - 6}")
            if any("cloudflare" in item.lower() for item in problems):
                lines.append("Ship Radar 24 и MarineTraffic.live закрылись проверкой "
                             "Cloudflare — ключ тут не поможет, они сами ждут час "
                             "и пробуют снова; суда в это время берутся из AISStream, "
                             "Goradar и снимка района.")
            if any("429" in item or "rate limited" in item.lower()
                   for item in problems):
                lines.append("Open Waters принимает 120 запросов в минуту на адрес: "
                             "программа берёт позиции пачками по 10 судов и больше "
                             "лимита не шлёт. Если сайт всё равно ответил «rate "
                             "limited», источники сделают паузу и повторят сами — "
                             "ключ и галочка тут не при чём.")
            joined = " ".join(problems).lower()
            if any(word in joined for word in
                   ("ключ", "401", "403", "не принят", "invalid")):
                lines.append("Что делать: вставьте правильный ключ в поле сервиса ниже "
                             "и нажмите «Проверить». Ключ AISStream берётся бесплатно "
                             "на aisstream.io, остальные — в кабинете сервиса.")
            lines.append("Остальное работает: живые потоки AIS и бесплатные сервисы "
                         "со статусом «подключен» ниже получают данные, пока эти "
                         "каналы ждут.")
            text = "\n".join(lines)
        if var.get() != text:
            var.set(text)

    def slow_tick(self):
        try:
            self._slow_tick()
        except Exception as error:
            self.log(f"Обновление таблиц: {net.brief_error(error)}")
        finally:
            try:
                self.root.after(2000, self.slow_tick)
            except Exception:
                pass

    def _slow_tick(self):
        try:
            self._targets = {target["mmsi"]: target for target in self.core.targets()}
        except Exception as error:
            self.log(f"Расчёт целей: {net.brief_error(error)}")
            self._targets = {}
        if hasattr(self, "targets_tree"):
            self.refresh_targets_table()
        now = time.monotonic()
        try:
            current = self.notebook.nametowidget(self.notebook.select())
        except Exception:
            current = None
        if current is getattr(self, "tab_traffic", None) and \
                now - getattr(self, "_traffic_drawn_at", 0.0) >= 15.0:
            self.refresh_traffic()
            self._traffic_drawn_at = now
        if current is getattr(self, "tab_forecast_all", None) and \
                now - getattr(self, "_forecast_all_drawn_at", 0.0) >= 20.0:
            self.refresh_forecast_all()
            self._forecast_all_drawn_at = now
        if now - getattr(self, "_forecast_drawn_at", 0.0) >= 8.0:
            self.refresh_forecast()
            self._forecast_drawn_at = now
        self.refresh_visits()
        if hasattr(self, "visit_history_tree"):
            self.refresh_visit_history()
        self.refresh_alerts()
        self.update_detail()
        self.update_track()
        self.redraw_map()
        self.update_connection_problems()
        self.auto_refresh_selected()
        self.watch_foreign_feed()

    def watch_foreign_feed(self):
        """Если AIS принимал другой процесс и замолчал — забираем поток себе.

        Бот или прошлое окно держат data/feed.lock; когда тот процесс зависает
        или его убивают, база перестаёт пополняться, а окно продолжает читать
        старые строки. Проверяем раз в полминуты и поднимаем поток сами.
        """
        if not getattr(self.core, "feed_elsewhere", False):
            return
        now = time.monotonic()
        if now - getattr(self, "_feed_check_at", 0.0) < 30.0:
            return
        self._feed_check_at = now
        try:
            if self.core.takeover_feed():
                self.log("AIS: поток прежнего процесса встал — принимаю данные "
                         "в этом окне.")
        except Exception as error:
            self.log(f"AIS: не удалось забрать поток: {net.brief_error(error)}")

    def on_tab_changed(self, event=None):
        """При переключении вкладки сразу читаем данные, а не ждём такта."""
        try:
            tab = self.notebook.nametowidget(self.notebook.select())
        except Exception:
            return
        self.refresh_tab(tab)

    @staticmethod
    def vessel_underway(vessel) -> bool:
        """Есть ли у судна подтверждённый ход по AIS (не ноль и не пустото)."""
        try:
            return float(vessel.get("sog")) >= 0.5
        except (TypeError, ValueError):
            return False

    def stale_visible(self) -> bool:
        """Показывать ли в таблицах устаревшие суда. Всегда нет.

        Работать с устаревшими позициями опасно: судно на карте и в списке
        стоит там, где было часы назад. Поэтому во всех вкладках видны только
        суда со свежей позицией, а галочка «устаревшие на карте» касается
        только самой карты.
        """
        return False

    def stale_limit_hours(self) -> float:
        """Жёсткий порог устаревания для таблиц: `stale_minutes` из настроек."""
        try:
            minutes = float(self.config.get("stale_minutes") or 15)
        except (TypeError, ValueError):
            minutes = 15.0
        if minutes <= 0:
            minutes = 15.0
        return max(0.05, minutes / 60.0)

    def expected_fresh_hours(self) -> float:
        """Сколько часов сигнал AIS-catcher ещё считается свежим.

        Для таблиц судов порог 15 минут, но страницу порта сервер обновляет
        сам: судно может молчать час и всё равно стоять в порту. Поэтому
        «Ожидаемые» живут по отдельному, более мягкому порогу.
        """
        try:
            hours = float(self.config.get("expected_fresh_hours") or 6)
        except (TypeError, ValueError):
            hours = 6.0
        return max(1.0, hours)

    def vessel_is_stale(self, vessel) -> bool:
        """Позиция судна старше его порога (или времени позиции нет вовсе).

        Идущим — `stale_minutes`, стоящим в порту или на рейде —
        `berth_stale_hours`: такая точка не устаревает так быстро.
        """
        return core_module.is_stale(vessel, self.config)

    def hidden_stale_note(self, count) -> str:
        """Пояснение к скрытым устаревшим строкам."""
        if not count:
            return ""
        berth = core_module.berth_stale_hours(self.config)
        if berth > 0:
            limit = (f"у идущих {self.stale_limit_hours() * 60:.0f} мин, "
                     f"у стоящих в порту — {berth:g} ч")
        else:
            limit = f"{self.stale_limit_hours() * 60:.0f} мин"
        return f" Скрыто устаревших (порог {limit}): {count} — в таблицах только актуальные суда."

    def refresh_tab(self, tab=None):
        """Обновляет данные выбранной вкладки — при заходе и по кнопке."""
        if tab is None:
            try:
                tab = self.notebook.nametowidget(self.notebook.select())
            except Exception:
                return
        try:
            if tab is getattr(self, "tab_radar", None):
                self.redraw_map()
                if hasattr(self, "targets_tree"):
                    self.refresh_targets_table()
                self.update_detail(force=True)
            elif tab is getattr(self, "tab_visit_history", None):
                self.refresh_visit_history()
            elif tab is getattr(self, "tab_visits", None):
                self.refresh_visits()
            elif tab is getattr(self, "tab_expected", None):
                self.refresh_expected()
            elif tab is getattr(self, "tab_sea", None):
                self.refresh_sea_table()
            elif tab is getattr(self, "tab_traffic", None):
                self.refresh_traffic()
            elif tab is getattr(self, "tab_forecast", None):
                self.refresh_forecast()
            elif tab is getattr(self, "tab_forecast_all", None):
                self.refresh_forecast_all()
            elif tab is getattr(self, "tab_alerts", None):
                self.refresh_alerts()
            elif tab is getattr(self, "tab_connection", None):
                self.update_feed_status()
                self.update_key_info()
            elif tab is getattr(self, "tab_filters", None):
                self.reload_filter_fields()
            elif tab is getattr(self, "tab_telegram", None):
                self.reload_telegram_fields()
            elif tab is getattr(self, "tab_services", None):
                self.update_feed_status()
            elif tab is getattr(self, "tab_log", None):
                self.log_text.see("end")
        except Exception as error:
            self.log(f"Обновление вкладки: {net.brief_error(error)}")

    def reload_filter_fields(self):
        """Перечитывает сохранённые настройки фильтров в поля вкладки."""
        try:
            config = self.core.config
        except Exception:
            return
        pairs = (("var_dest", ", ".join(config.get("filter_destinations") or [])),
                 ("var_orig", ", ".join(config.get("filter_origins") or [])),
                 ("var_window", config.get("trip_window_hours", 96)),
                 ("var_speed", config.get("min_speed_knots", 2)),
                 ("var_cooldown", config.get("alert_cooldown_hours", 6)),
                 ("var_history", config.get("history_days", 7)),
                 ("var_interval", config.get("position_interval_seconds", 60)),
                 ("var_stale_minutes", config.get("stale_minutes", 15)),
                 ("var_watch_km", config.get("port_watch_km", 50)),
                 ("var_area_km", config.get("area_radius_km", 900)))
        for name, value in pairs:
            var = getattr(self, name, None)
            if var is not None:
                var.set(str(value).replace(".0", "") if isinstance(value, float) else str(value))

    def reload_telegram_fields(self):
        """Перечитывает токен и chat_id из сохранённых настроек."""
        try:
            config = self.core.config
        except Exception:
            return
        token = getattr(self, "var_token", None)
        chat = getattr(self, "var_chat", None)
        commands = getattr(self, "var_commands", None)
        if token is not None:
            token.set(str(config.get("telegram_token") or ""))
        if chat is not None:
            chat.set(str(config.get("telegram_chat_id") or ""))
        if commands is not None:
            commands.set(bool(config.get("telegram_commands", True)))

    def refresh_targets_table(self):
        tree = self.targets_tree
        for item in tree.get_children():
            tree.delete(item)
        hidden = 0
        for target in self._targets.values():
            # цель с давно устаревшей позицией — не цель: её место на карте
            # часы назад, и расчёт прибытия по такой точке бессмыслен
            if self.vessel_is_stale(target):
                hidden += 1
                continue
            tree.insert("", "end", tags=(target["mmsi"],), values=(
                target.get("name") or "—",
                flags.flag_text(target["mmsi"]),
                target.get("imo") or "—",
                target.get("origin") or "—",
                self.fmt_time(target.get("departed_at")),
                target.get("destination") or "—",
                fmt_number(target.get("sog")),
                fmt_number(target.get("draft")),
                self.eta_text(target),
                self.fmt_time(target.get("updated_at")),
            ))
        self.targets_info.set(
            f"Целей сейчас: {len(self._targets) - hidden}"
            + (f" (скрыто устаревших: {hidden})" if hidden else "")
            + ". Цель = танкер, который идёт в порт из списка «назначение» и "
            "вышел из порта из списка «отправление» (вкладка «Настройки»). "
            "Прибытие — расчёт по расстоянию и скорости (курс по прямой), "
            "в скобках — срок из AIS, если судно его передало.")

    def refresh_sea_table(self):
        """Обновляет вкладку «В море»: только свежие позиции вне портов."""
        if not hasattr(self, "sea_tree"):
            return
        tree = self.sea_tree
        for item in tree.get_children():
            tree.delete(item)
        try:
            rows = self.core.sea_vessels(3000)
        except Exception as error:
            self.log(f"Список «В море»: {net.brief_error(error)}")
            rows = []
        try:
            visit_ports = self.store.visit_ports()
        except Exception:
            visit_ports = {}
        linked = []
        show_stale = self.stale_visible()
        hidden_stale = 0
        for vessel in rows:
            # без галочки «устаревшие» — только те, кто прислал позицию недавно
            if not show_stale and self.vessel_is_stale(vessel):
                hidden_stale += 1
                continue
            try:
                vessel["links"] = self.core.vessel_links(vessel, visit_ports)
            except Exception:
                vessel["links"] = {}
            ours = self.core.destination_is_ours(vessel.get("destination"))
            was = self.core.was_in_our_port(vessel.get("mmsi"))
            vessel["dest_ours"] = ours
            vessel["was_in_port"] = was
            pinned = str(vessel.get("mmsi") or "") in getattr(self.core,
                                                              "pinned_mmsis", ())
            if ours or was or pinned:
                linked.append(vessel)
        hidden = len(rows) - len(linked)
        counts = {}
        for vessel in linked:
            for name in vessel.get("links") or {}:
                counts[name] = counts.get(name, 0) + 1
        chosen = self.sea_port.get() if getattr(self, "sea_port", None) is not None else ""
        chosen = (chosen or "").upper()
        for name, button in getattr(self, "sea_port_buttons", {}).items():
            label = next((p.get("label") or p.get("name")
                          for p in self.config.get("ports") or []
                          if (p.get("name") or "").upper() == name), "Все порты")
            if name:
                button.configure(text=f"{label} ({counts.get(name, 0)})")
            else:
                button.configure(text=f"Все порты ({len(linked)})")
        # во вкладке только суда, связанные с нашими портами: чужой трафик
        # района здесь больше не показывается (он остаётся слоем на карте)
        rows = linked
        if chosen:
            rows = [vessel for vessel in rows if chosen in (vessel.get("links") or {})]
        moved = 0
        for vessel in rows:
            try:
                voyage = self.core.voyage(vessel) or {}
            except Exception:
                voyage = {}
            if vessel.get("underway"):
                moved += 1
            distance = "—"
            if voyage.get("distance_km") is not None:
                distance = (f"{fmt_number(round(voyage['distance_km']))} км → "
                            f"{voyage.get('port') or '—'}")
            elif voyage.get("port"):
                distance = f"→ {voyage.get('port')}"
            note = ""
            if vessel.get("dest_ours"):
                note = " · наш порт"
            elif vessel.get("was_in_port"):
                note = " · вышло из нашего порта"
            tree.insert("", "end", tags=(vessel["mmsi"],), values=(
                vessel.get("name") or "—",
                flags.flag_text(vessel.get("mmsi")),
                vessel.get("type_label") or "—",
                (vessel.get("destination") or "—") + note,
                fmt_number(vessel.get("sog")),
                self.course_text(vessel),
                distance,
                self.arrival_text(voyage),
                self.fmt_time(core_module.position_stamp(vessel)),
                vessel.get("mmsi"),
            ))
        try:
            silent = self.core.sea_without_position(3000)
        except Exception:
            silent = []
        far = sum(1 for vessel in rows
                  if not any((link or {}).get("kind") == "рядом"
                             for link in (vessel.get("links") or {}).values()))
        top = f"по порту {chosen}" if chosen else "по всем нашим портам"
        self.sea_info.set(
            f"В море и связаны с нашими портами {top}: {len(rows)} "
            f"(под ходом {moved}, на рейде/якоре {len(rows) - moved}). "
            f"Из них далеко от порта (только по Destination или визиту): {far}. "
            f"Не показываются: {hidden} чужих судов района."
            + self.hidden_stale_note(hidden_stale)
            + f" Без сигнала AIS: {len(silent)} — они остаются во вкладке «Все суда». "
            f"Обновляется само; двойной щелчок открывает карточку.")

    def course_text(self, vessel):
        """Курс судна в градусах и по стороне света."""
        value = vessel.get("heading")
        if value in (None, 0, 511):
            value = vessel.get("cog")
        try:
            degrees = float(value)
        except (TypeError, ValueError):
            return "—"
        if degrees <= 0 or degrees >= 360:
            return "—"
        sides = ("С", "СВ", "В", "ЮВ", "Ю", "ЮЗ", "З", "СЗ")
        return f"{round(degrees)}° {sides[int((degrees % 360) / 45) % 8]}"

    def arrival_text(self, voyage):
        """Когда судно будет в порту: сколько осталось и время прибытия."""
        if not voyage:
            return "—"
        if voyage.get("in_port"):
            return "в порту"
        eta = voyage.get("eta")
        hours = voyage.get("hours")
        if eta is None or hours is None:
            return "нет расчёта (не под ходом)"
        return f"{duration_text(hours)} · {eta:%d.%m %H:%M}"

    def size_text(self, vessel):
        """Габариты корпуса из AIS: длина × ширина в метрах."""
        length = vessel.get("length_m")
        beam = vessel.get("beam_m")
        if length and beam:
            return f"{fmt_number(length)} × {fmt_number(beam)} м"
        if length:
            return f"{fmt_number(length)} м (ширина не передана)"
        if beam:
            return f"ширина {fmt_number(beam)} м (длина не передана)"
        return "судно ещё не передавало"

    def voyage_text(self, vessel):
        """Сколько осталось идти до порта назначения (по прямой и текущей скорости)."""
        try:
            voyage = self.core.voyage(vessel)
        except Exception:
            return "—"
        if not voyage:
            return "—"
        if voyage.get("in_port"):
            return "уже в порту"
        if voyage.get("hours") is None:
            return "нет расчёта"
        return f"{duration_text(voyage['hours'])} → {voyage['port']}"

    def stay_text(self, vessel):
        """Сколько судно стоит (и пробудет) в порту назначения."""
        try:
            stay = self.core.port_stay(vessel)
        except Exception:
            return "—"
        if not stay:
            return "—"
        current = stay.get("current_hours")
        typical = stay.get("typical_hours")
        if current is not None and typical:
            return f"{span_text(current)} из ≈{span_text(typical)}"
        if current is not None:
            return f"стоит {span_text(current)}"
        if typical:
            return f"обычно ≈{span_text(typical)}"
        return "нет наблюдений"

    def cargo_text(self, vessel):
        """Короткая оценка груза для таблицы «Все суда»."""
        try:
            info = self.core.cargo_estimate(vessel)
        except Exception:
            return "—"
        if not info:
            return "—"
        text = f"≈{fmt_tons(info['cargo_t'])} т"
        share = info.get("load_share")
        if share is not None:
            text += f" ({round(share * 100)} %)"
        if info.get("in_ballast"):
            text += " балласт"
        return text

    def port_text(self, vessel):
        """Порт и место стоянки: у причала, на рейде или просто в порту."""
        place = None
        try:
            place = self.core.port_place(vessel)
        except Exception:
            place = None
        if place:
            short = place.get("place") or ""
            short = short.replace("рейд: ждёт лоцмана", "рейд").replace("у причала", "причал")
            return f"{place.get('port_name')} · {short}"
        return vessel.get("port") or "—"

    def cargo_kind_text(self, vessel):
        """Что за груз везёт судно — по типу AIS и по имени судна (поиск по ключевым словам)."""
        # 1) По коду типа AIS (надежный источник: танкер 80 = нефть/нефтепродукты)
        kind, _ = cargo.cargo_kind((vessel or {}).get("type_code"))
        # 2) Доп. подсказка по имени судна (AIS не передаёт груз, но имя часто содержит подсказку)
        name_hint = ""
        name = (vessel or {}).get("name") or ""
        if name and kind:
            lower = name.lower()
            # Простые ключевые слова в имени судна
            keywords = [
                ("oil", "нефть"), ("chem", "химия"), ("carrier", "танкер"),
                ("gas", "газ"), ("bulk", "балк"), ("product", "продукт"),
            ]
            for en, ru in keywords:
                if en in lower:
                    name_hint = f" (по имени: {ru})"
                    break
        # Если тип АIS известен, используем его, иначе — подсказка по имени
        if kind:
            return kind + name_hint
        if name_hint:
            return name_hint.strip().lstrip('(').rstrip(')')
        return "—"

    def refresh_alerts(self):
        tree = self.alerts_tree
        for item in tree.get_children():
            tree.delete(item)
        for alert in self.store.alerts(200):
            tree.insert("", "end", values=(
                self.fmt_time(alert.get("sent_at")),
                alert.get("name") or "—",
                f"{alert.get('origin') or '—'} → {alert.get('destination') or '—'}",
                "отправлен" if alert.get("ok") else
                ("в окне" if (alert.get("error") or "").startswith("только в окне") else "ошибка"),
                alert.get("error") or "",
            ))

    # -- настройки
    def collect_config(self) -> dict:
        try:
            boxes = parse_bboxes(self.var_bboxes.get())
            ports = parse_ports(self.ports_text.get("1.0", "end"))
        except AppError as error:
            self.messagebox.showwarning("Проверьте настройки", str(error))
            raise
        try:
            window = float(str(self.var_window.get()).replace(",", "."))
            speed = float(str(self.var_speed.get()).replace(",", "."))
            cooldown = float(str(self.var_cooldown.get()).replace(",", "."))
            history = float(str(self.var_history.get()).replace(",", "."))
            interval = float(str(self.var_interval.get()).replace(",", "."))
            stale = float(str(self.var_stale_minutes.get()).replace(",", "."))
            watch_km = float(str(getattr(self, "var_watch_km", None).get() or 50).replace(",", "."))
            area_km = float(str(getattr(self, "var_area_km", None).get() or 900).replace(",", "."))
            snapshot_minutes = float(str(getattr(self, "var_snapshot_minutes", None).get() or 10)
                                     .replace(",", "."))
        except ValueError:
            self.messagebox.showwarning("Проверьте настройки",
                                        "Числовые поля должны быть числами.")
            raise AppError("числовые поля")

        # Приоритет — чекбоксы, если они есть
        dests = []
        origs = []
        if getattr(self, "port_dest_vars", None):
            for pname, var in self.port_dest_vars.items():
                try:
                    if var.get():
                        dests.append(pname)
                except Exception:
                    pass
        else:
            dests = split_list(self.var_dest.get())
        if getattr(self, "port_orig_vars", None):
            for pname, var in self.port_orig_vars.items():
                try:
                    if var.get():
                        origs.append(pname)
                except Exception:
                    pass
        else:
            origs = split_list(self.var_orig.get())

        # Store service checkbox states
        self.config["use_vf"] = bool(getattr(self, "var_use_vf", __import__("tkinter").BooleanVar(value=False)).get())
        self.config["use_vfa"] = bool(getattr(self, "var_use_vfa", __import__("tkinter").BooleanVar(value=False)).get())
        self.config["use_mt"] = bool(getattr(self, "var_use_mt", __import__("tkinter").BooleanVar(value=False)).get())
        self.config["use_mst"] = bool(getattr(self, "var_use_mst", __import__("tkinter").BooleanVar(value=False)).get())
        self.config["use_dt"] = bool(getattr(self, "var_use_dt", __import__("tkinter").BooleanVar(value=False)).get())
        self.config["use_gor"] = bool(getattr(self, "var_use_gor", __import__("tkinter").BooleanVar(value=True)).get())
        self.config["use_mlive"] = bool(getattr(self, "var_use_mlive", __import__("tkinter").BooleanVar(value=True)).get())
        self.config["use_srd"] = bool(getattr(self, "var_use_srd", __import__("tkinter").BooleanVar(value=True)).get())
        self.config["use_sfp"] = bool(getattr(self, "var_use_sfp", __import__("tkinter").BooleanVar(value=True)).get())
        self.config["photos_auto"] = bool(getattr(self, "var_photos_auto", __import__("tkinter").BooleanVar(value=True)).get())
        self.config["use_aci"] = bool(getattr(self, "var_use_aci", __import__("tkinter").BooleanVar(value=True)).get())
        self.config["use_gfw"] = bool(getattr(self, "var_use_gfw", __import__("tkinter").BooleanVar(value=False)).get())
        self.config["use_dat"] = bool(getattr(self, "var_use_dat", __import__("tkinter").BooleanVar(value=False)).get())
        self.config["use_aishub"] = bool(getattr(self, "var_use_aishub", __import__("tkinter").BooleanVar(value=False)).get())
        self.config["use_mo"] = bool(getattr(self, "var_use_mo", __import__("tkinter").BooleanVar(value=True)).get())
        self.config["use_sa"] = bool(getattr(self, "var_use_sa", __import__("tkinter").BooleanVar(value=True)).get())
        self.config["use_mlink"] = bool(getattr(self, "var_use_mlink", __import__("tkinter").BooleanVar(value=True)).get())
        self.config["use_sn"] = bool(getattr(self, "var_use_sn", __import__("tkinter").BooleanVar(value=False)).get())
        # Ключи API внешних сервисов
        for key, field in SERVICE_KEY_FIELDS.items():
            var = getattr(self, field, None)
            if var is not None:
                value = var.get().strip()
                if key == "gfw":
                    # вставка поверх старого токена склеивает две строки:
                    # собираем JWT заново, иначе сервер ответит «invalid token»
                    value = portcalls.clean_gfw_token(value)
                self.config[f"{key}_key"] = value

        self.config.update({
            "api_key": self.var_key.get().strip(),
            "openwaters_token": getattr(self, "var_ow_token", None).get().strip() if getattr(self, "var_ow_token", None) else self.config.get("openwaters_token", ""),
            "use_openwaters": bool(getattr(self, "var_use_ow", None).get()) if getattr(self, "var_use_ow", None) else bool(self.config.get("use_openwaters", True)),
            "use_snapshot": bool(getattr(self, "var_use_snapshot", None).get()) if getattr(self, "var_use_snapshot", None) else bool(self.config.get("use_snapshot", True)),
            "use_area_feed": bool(getattr(self, "var_use_area", None).get()) if getattr(self, "var_use_area", None) else bool(self.config.get("use_area_feed", True)),
            "snapshot_minutes": max(1.0, snapshot_minutes),
            "bounding_boxes": boxes,
            "ports": ports,
            "filter_destinations": dests,
            "filter_origins": origs,
            "trip_window_hours": window,
            "min_speed_knots": speed,
            "alert_cooldown_hours": cooldown,
            "history_days": history,
            "position_interval_seconds": interval,
            "stale_minutes": max(0.0, stale),
            "port_watch_km": max(0.0, watch_km),
            "area_radius_km": max(50.0, min(1500.0, area_km)),
            "telegram_token": self.var_token.get().strip(),
            "telegram_chat_id": self.var_chat.get().strip(),
            "telegram_commands": bool(self.var_commands.get()),
        })
        try:
            save_config(self.config, self.config_path)
        except OSError as error:
            self.messagebox.showerror("Ошибка", f"Не удалось сохранить настройки: {net.brief_error(error)}")
            raise AppError(str(error))
        return self.config

    # ----------------------------------------------- статусы внешних сервисов

    def service_status_text(self, key) -> str:
        """Что показать в статусе сервиса до запуска потока."""
        if key in ("mmsi", "bulk"):
            return "ждёт запуска"
        var = getattr(self, f"var_use_{key}", None)
        enabled = bool(var.get()) if var is not None else False
        if not enabled:
            return "не подключен"
        if service_key_var(self, key) is not None and not service_key_value(self, key):
            return "нужен ключ API"
        return "ожидает запуска"

    def _on_service_toggle(self, key, var):
        self.feed_status[key].set(self.service_status_text(key))

    def _on_service_status(self, key, text):
        """Поток сервиса сообщает реальный статус — обновляем окно."""
        if key not in getattr(self, "feed_status", {}):
            return
        try:
            self.root.after(0, lambda: self.feed_status[key].set(text))
        except Exception:
            pass

    def save_settings(self) -> bool:
        try:
            self.collect_config()
        except AppError:
            return False
        self.log("Настройки сохранены.")
        self.redraw_map()
        self.start_bot(restart=True)
        if self.core.running():
            self.restart_core()
        return True

    def save_and_restart(self):
        if self.save_settings() and not self.core.running():
            self.start_core()

    def restart_core(self):
        self.core.stop()
        self.core.start()
        self.log("Поток AIS перезапущен.")

    def restart_connections(self):
        """Перезапускает все подключения: живые потоки и сервисы.

        Настройки не трогает — их сохраняет соседняя кнопка. Нужно, когда
        канал «залип» (нет сообщений, но и ошибки нет): соединения рвутся
        и открываются заново с теми же ключами.
        """
        if not self.core.running():
            self.start_core()
            self.log("Все подключения запущены.")
            return
        self.restart_core()
        self.log("Все подключения перезапущены: живые потоки и сервисы.")

    def start_core(self):
        try:
            self.collect_config()
        except AppError:
            return
        self.core.start()
        self.start_bot()
        self.log("Поток AIS запущен.")
        threading.Thread(target=self.core.ensure_quays, daemon=True).start()

    def stop_core(self):
        self.core.stop()
        self.log("Поток AIS остановлен.")

    def check_key(self):
        if getattr(self, "_key_checking", False):
            self.log("Проверка ключа уже идёт — подождите 15 секунд.")
            return
        try:
            self.collect_config()
        except AppError:
            return
        self._key_checking = True
        threading.Thread(target=self._check_key_worker, daemon=True).start()

    def check_openwaters(self):
        if getattr(self, "_ow_checking", False):
            self.log("Проверка Open Waters уже идёт — подождите 15 секунд.")
            return
        try:
            self.collect_config()
        except AppError:
            return
        self._ow_checking = True
        threading.Thread(target=self._check_openwaters_worker, daemon=True).start()

    def _check_openwaters_worker(self):
        ow_token = (self.config.get("openwaters_token") or "").strip()
        api_key = (self.config.get("api_key") or "").strip()
        token = ow_token or api_key or "public"
        if not (self.config.get("use_openwaters", True)):
            self._ow_checking = False
            self.log("Open Waters отключён в настройках.")
            return
        was_running = self.core.running()
        if was_running:
            self.core.stop()
            self.log("Проверка Open Waters: основной поток на время проверки остановлен.")
        self.log("Проверка Open Waters: подключаюсь на 15 секунд…")
        stop = threading.Event()
        received = {"count": 0, "ships": []}

        def on_event(event):
            received["count"] += 1
            name = (event.get("name") or "").strip()
            mmsi = event.get("mmsi") or ""
            if name and len(received["ships"]) < 3:
                received["ships"].append(f"{name} ({flags.flag_text(mmsi)}, MMSI {mmsi})")

        feed = None
        try:
            feed = ais_feed.AISStreamFeed(token, self.config.get("bounding_boxes"),
                                          self.config.get("message_types"), on_event,
                                          self.log, stop,
                                          stream_url=ais_feed.OPENWATERS_URL,
                                          name="ais-feed-ow-check")
            feed.start()
            deadline = time.time() + 15
            while time.time() < deadline and received["count"] == 0 and not feed.last_error:
                time.sleep(0.5)
            connected, error = feed.connected, feed.last_error
        finally:
            stop.set()
        try:
            if feed is not None:
                feed.join(timeout=5)
        except Exception:
            pass
        if connected and received["count"] > 0:
            self.log(f"Open Waters: подключение работает, получено сообщений {received['count']}.")
            for ship in received["ships"]:
                self.log(f"  реальное судно: {ship}")
        elif connected:
            self.log("Open Waters: подключение установлено, но за 15 секунд сообщений не было — возможно тихий район.")
        else:
            self.log(f"Open Waters: не подключился: {error or 'сервер закрыл соединение'}.")
        self._ow_checking = False
        if was_running:
            try:
                self.core.start()
                self.log("Основной поток снова запущен.")
            except Exception:
                pass


    def _check_key_worker(self):
        key = (self.config.get("api_key") or "").strip()
        if not key:
            self._key_checking = False
            self.log("Проверка ключа: ключ не задан.")
            return
        # AISStream разрешает 3 подключения на аккаунт: своё основное соединение
        # на время проверки освобождаем, иначе оба получают HTTP 429
        was_running = self.core.running()
        if was_running:
            self.core.stop()
            self.log("Проверка ключа: основной поток на время проверки остановлен.")
        self.log("Проверка ключа: подключаюсь к AISStream на 15 секунд…")
        stop = threading.Event()
        received = {"count": 0, "ships": []}

        def on_event(event):
            received["count"] += 1
            name = (event.get("name") or "").strip()
            mmsi = event.get("mmsi") or ""
            if name and len(received["ships"]) < 3:
                received["ships"].append(f"{name} ({flags.flag_text(mmsi)}, MMSI {mmsi})")

        feed = ais_feed.AISStreamFeed(key, self.config.get("bounding_boxes"),
                                      self.config.get("message_types"), on_event,
                                      self.log, stop)
        try:
            feed.start()
            deadline = time.time() + 15
            while time.time() < deadline and received["count"] == 0 and not feed.last_error:
                time.sleep(0.5)
            connected, error = feed.connected, feed.last_error
        finally:
            stop.set()
        feed.join(timeout=5)
        if connected and received["count"] > 0:
            self.log(f"Ключ рабочий: за сеанс получено сообщений {received['count']} — "
                     f"это живые данные настоящих судов.")
            for ship in received["ships"]:
                self.log(f"  реальное судно: {ship}")
        elif connected:
            self.log("Ключ принят, но сообщений за 15 секунд не было — "
                     "в этом районе сейчас тихо, попробуйте позже.")
        else:
            self.log(f"Ключ не принят: {error or 'сервер закрыл соединение'}.")
        self._key_checking = False
        # Проверка останавливала основной поток — возвращаем его на место,
        # иначе после проверки живой AIS остаётся выключенным
        if was_running:
            try:
                self.core.start()
                self.log("Основной поток AIS снова запущен.")
            except Exception as error2:
                self.log(f"Не удалось снова запустить поток AIS: {error2}")

    def test_telegram(self):
        """Проверка Telegram в фоне: окно не замирает на время сетевых запросов."""
        if getattr(self, "_tg_checking", False):
            self.log("Проверка Telegram уже идёт — подождите.")
            return
        try:
            self.collect_config()
        except AppError:
            return
        self._tg_checking = True
        threading.Thread(target=self._test_telegram_worker, daemon=True,
                         name="tg-test").start()

    def _test_telegram_worker(self):
        token = self.config.get("telegram_token")
        chat = str(self.config.get("telegram_chat_id") or "").strip()
        try:
            if not chat:
                if self.bot_process is not None and self.bot_process.poll() is None:
                    # бот уже слушает getUpdates — второй запрос даст 409
                    raise AppError("chat_id не задан. Напишите боту в Telegram команду /id — "
                                   "он пришлёт chat_id, вставьте его в поле и повторите.")
                updates = telegram_call(token, "getUpdates", params={"timeout": 1},
                                        timeout=15) or []
                chat_ids = []
                for update in updates:
                    message = update.get("message") or {}
                    chat_id = (message.get("chat") or {}).get("id")
                    if chat_id and chat_id not in chat_ids:
                        chat_ids.append(chat_id)
                if not chat_ids:
                    raise AppError("chat_id пуст, и сообщений боту ещё не было. "
                                   "Напишите боту любое сообщение и повторите.")
                chat = str(chat_ids[-1])
                self.root.after(0, lambda value=chat: self._apply_found_chat(value))
            targets = parse_chat_ids(chat) or [chat]
            for target in targets:
                send_telegram(token, target,
                              "✅ Ship Tracker на связи. Алерты будут приходить сюда.")
            if len(targets) > 1:
                self.log(f"Тест Telegram: отправлено в {len(targets)} чата.")
        except AppError as error:
            self.log(f"Тест Telegram: {net.brief_error(error)}")
            text = str(error)
            self.root.after(0, lambda: self.messagebox.showerror("Telegram", text))
        else:
            self.log("Тест Telegram: сообщение отправлено.")
            self.root.after(0, lambda: self.messagebox.showinfo(
                "Telegram", "Сообщение отправлено — проверьте чат с ботом."))
        finally:
            self._tg_checking = False

    def _apply_found_chat(self, chat):
        self.var_chat.set(str(chat))
        self.config["telegram_chat_id"] = str(chat)
        save_config(self.config, self.config_path)
        self.log(f"chat_id найден и сохранён: {chat}")

    # -- бот Telegram
    def start_bot(self, restart=False):
        """Поднимает полного бота отдельным процессом — при открытии приложения.

        Бот тот же, что запускают руками (telegram_bot/bot.py): его кнопки
        повторяют вкладки приложения, а данные он берёт из общей базы. Если
        бот уже запущен — руками или прошлым окном — data/bot.lock у него,
        и новый процесс молча выйдет: второго поллера не будет.
        """
        if getattr(sys, "frozen", False):
            self.log("Сборка exe: Telegram-бот запускается отдельно, не из окна.")
            return
        if not self.config.get("telegram_commands"):
            self.stop_bot_process()
            return
        if not (self.config.get("telegram_token") or "").strip():
            self.stop_bot_process()
            return
        process = self.bot_process
        if process is not None and process.poll() is None:
            if not restart:
                return
            self.stop_bot_process()
        try:
            log_path = DATA_DIR / "bot_run.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(log_path, "a", encoding="utf-8", errors="replace")
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            # PID окна в аргументах: бот сам выйдет, если окно закроют, и не
            # останется сиротой с занятыми data/bot.lock и data/feed.lock
            self.bot_process = subprocess.Popen(
                [sys.executable, "-X", "utf8",
                 str(APP_DIR.parent / "telegram_bot" / "bot.py"),
                 "--parent-pid", str(os.getpid())],
                cwd=str(APP_DIR.parent), stdout=handle, stderr=subprocess.STDOUT,
                creationflags=flags)
            # у дочернего процесса свой дескриптор — родителю файл больше не нужен
            handle.close()
            self.log("Бот Telegram запущен вместе с приложением.")
        except Exception as error:
            self.bot_process = None
            self.log(f"Бот Telegram не запущен: {net.brief_error(error)}")

    def stop_bot_process(self):
        """Останавливает только тот бот, который запустило это окно."""
        process = self.bot_process
        self.bot_process = None
        if process is None or process.poll() is not None:
            return
        try:
            process.terminate()
            process.wait(timeout=5)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass


    def check_snapshot(self):
        """Одна проверка снимка района: сколько судов вокруг портов сейчас известно."""
        if getattr(self, "_snap_checking", False):
            self.log("Проверка снимка района уже идёт — подождите.")
            return
        try:
            self.collect_config()
        except AppError:
            return
        self._snap_checking = True
        threading.Thread(target=self._check_snapshot_worker, daemon=True).start()
    def _check_snapshot_worker(self):
        boxes = ais_feed.tile_boxes(self.config.get("bounding_boxes"))
        if not boxes:
            self._snap_checking = False
            self.log("Снимок района: не задан район подписки.")
            return
        self.log(f"Снимок района ({len(boxes)} часть(ей) подписки): "
                 "запрашиваю последние позиции судов…")
        feed = ais_feed.SnapshotFeed(
            boxes, lambda event: None, self.log, threading.Event(),
            interval_minutes=self.config.get("snapshot_minutes") or 10,
            max_age_hours=self.config.get("snapshot_max_age_hours") or 6,
            name="snapshot-check")
        ships = feed.fetch_once()
        if feed.last_error:
            self.log(f"Снимок района: {feed.last_error}")
        elif ships:
            self.log(f"Снимок района: доступен, судов в районе сейчас {ships}.")
        else:
            self.log("Снимок района: доступен, но свежих судов в районе портов нет "
                     "(данные старше допустимого возраста пропущены).")
        self._snap_checking = False

    def check_service(self, key):
        """Одна проверка дополнительного подключения: один запрос и число судов."""
        checking = getattr(self, "_service_checking", None)
        if checking is None:
            checking = self._service_checking = set()
        title = services_feed.SERVICE_TITLES.get(key, key)
        if key in checking:
            self.log(f"Проверка {title} уже идёт — подождите.")
            return
        try:
            self.collect_config()
        except AppError:
            return
        checking.add(key)
        threading.Thread(target=self._check_service_worker, args=(key,),
                         daemon=True).start()

    def _check_service_worker(self, key):
        title = services_feed.SERVICE_TITLES.get(key, key)
        api_key = service_key_value(self, key) or (self.config.get(f"{key}_key") or "").strip()
        self._on_service_status(key, f"проверка {title.lower()}…")

        def finish(text):
            self._on_service_status(key, text)
            self._service_checking.discard(key)

        if services_feed.needs_key(key) and not api_key:
            self.log(f"{title}: не задан ключ API — проверка невозможна.")
            finish("нужен ключ API")
            return
        if key == "sfp":
            try:
                result = self.core.refresh_live_positions(limit=2)
                text = f"обновлено {result['updated']} из {result['checked']}"
            except Exception as error:
                text = f"ошибка: {net.brief_error(error)}"
            self.log(f"{title}: {text}.")
            finish(text)
            return
        if key == "mt":
            # частая ошибка: в поле MarineTraffic оказывается ключ VesselFinder
            # (или его первая часть) — сервер такой ключ не знает
            other = (self.config.get("vf_key") or "").strip()
            if other and len(other) >= 16 and other in api_key:
                self.log("MarineTraffic: в поле вставлен ключ VesselFinder, а не "
                         "MarineTraffic — их нельзя путать, сервер отвечает "
                         "«SERVICE KEY NOT FOUND».")
        # Список судов нужен всем сервисам, которые обогащают базу: без него
        # проверка отвечала «судов 0, нет судов для обогащения» и выглядела
        # как неработающее подключение.
        if key in ("srd", "mo", "sa", "mlink"):
            vessels = self.core.enrich_candidates
        elif key == "gfw":
            vessels = self.core.profile_candidates
        else:
            vessels = self.core.tracked_mmsis
        feed = services_feed.build(
            key, lambda event: None, self.log, threading.Event(),
            api_key=api_key, bboxes=self.config.get("bounding_boxes"),
            ports=self.config.get("ports"), vessels=vessels,
            # проверка не должна тратить кредиты и время: пара судов и 5 записей
            max_records=5, max_vessels=2)
        if feed is None:
            self.log(f"{title}: нет доступного API.")
            finish("нет доступного API")
            return
        self.log(f"{title}: проверяю подключение (один запрос)…")
        try:
            feed.poll_once()
        except Exception as error:
            text = net.brief_error(error)
            self.log(f"{title}: не подключился — {text}")
            finish(f"ошибка: {text[:60]}")
            return
        status = feed.status or f"подключен, судов {feed.events}"
        self.log(f"{title}: {status}.")
        finish(status)

    # -------------------------------------- источники без ключа: проверка

    @staticmethod
    def format_source_result(result) -> str:
        """«работает — судов 13 (07.11 23:50)» для окна и бота."""
        result = result or {}
        if result.get("ok"):
            state = "работает"
        elif result.get("warn"):
            state = "только в браузере"
        else:
            state = "не отвечает"
        detail = str(result.get("detail") or "")
        text = f"{state} — {detail}" if detail else state
        when = str(result.get("checked") or "").replace("T", " ")
        when = when[5:16] if when else ""
        return f"{text} ({when})" if when else text

    def source_status_text(self, key) -> str:
        result = portcalls.source_result(key)
        return self.format_source_result(result) if result else "не проверялось"

    def _store_source_result(self, result):
        """Складывает результат в кэш и обновляет подпись в окне."""
        key = (result or {}).get("key")
        items = [item for item in (portcalls.load_sources().get("sources") or [])
                 if isinstance(item, dict) and item.get("key") != key]
        items.append(result)
        try:
            portcalls.save_sources(items)
        except OSError as error:
            self.log(f"Не удалось сохранить результат проверки: {net.brief_error(error)}")
        if key not in getattr(self, "source_status", {}):
            return
        text = self.format_source_result(result)
        try:
            self.root.after(0, lambda: self.source_status[key].set(text))
        except Exception:
            pass

    def check_source(self, key):
        """Одна проверка источника без ключа — в своём потоке."""
        source = portcalls.SOURCES_BY_KEY.get(key)
        if not source:
            return
        checking = getattr(self, "_source_checking", None)
        if checking is None:
            checking = self._source_checking = set()
        if key in checking:
            self.log("Проверка этого источника уже идёт — подождите.")
            return
        checking.add(key)
        if key in getattr(self, "source_status", {}):
            self.source_status[key].set("проверяю…")
        threading.Thread(target=self._check_source_worker, args=(source,),
                         daemon=True).start()

    def _check_source_worker(self, source):
        try:
            result = portcalls.check_source(source, log=self.log)
        except Exception as error:                     # не должно случаться
            result = {"key": source["key"], "title": source["title"],
                      "ok": False, "warn": False,
                      "detail": net.brief_error(error),
                      "checked": datetime.now().isoformat(timespec="seconds")}
        finally:
            self._source_checking.discard(source["key"])
        self._store_source_result(result)

    def refresh_ui(self, tab=None):
        """Перечитывает вкладку и подтверждает нажатие в нижней строке окна."""
        self.refresh_tab(tab)
        self.action_var.set(f"вкладка обновлена в {datetime.now():%H:%M:%S}")

    def refresh_now(self, tab=None):
        """Кнопка «Обновить»: перерисовать вкладку и запросить свежие данные.

        Таблица перечитывает базу сразу, а все включённые источники получают
        запрос на внеочередной цикл — отвечают они одновременно, каждый в
        своём потоке, поэтому карта заполняется по мере ответов. Выбранное
        судно запрашивается вне очереди: его координаты обновляются сразу.
        """
        self.refresh_ui(tab)
        if self.selected:
            self.auto_refresh_selected(force=True)
        threading.Thread(target=self.ask_sources_now, daemon=True).start()

    def ask_sources_now(self):
        """Внеочередной опрос всех включённых источников — одним заходом."""
        try:
            asked = self.core.refresh_all_sources()
        except Exception as error:
            self.log(f"Обновление источников: {net.brief_error(error)}")
            return 0
        stamp = f"{datetime.now():%H:%M:%S}"
        if asked:
            self.log(f"Обновление данных запрошено у всех включённых источников ({asked}) — "
                     f"ответы придут одновременно.")
            self.events.put(("action", f"{stamp}: запрос отправлен источникам ({asked}), "
                                       f"данные придут по мере ответов"))
        elif getattr(self.core, "feeds", None):
            self.log(f"Свежие данные только что запрашивались: подождите "
                     f"{core_module.MIN_SOURCE_POLL_SECONDS:g} с и нажмите снова.")
            self.events.put(("action", f"{stamp}: источники опрошены только что, "
                                       f"повторите через "
                                       f"{core_module.MIN_SOURCE_POLL_SECONDS:g} с"))
        else:
            self.log("Нет запущенных источников: включите их галочками в «Источниках» "
                     "или проверьте ключи API.")
            self.events.put(("action", f"{stamp}: нет запущенных источников — "
                                       f"проверьте ключи на вкладке «Подключение»"))
        return asked

    def refresh_sources_now(self):
        """Кнопка на вкладке источников — то же обновление, но без перерисовки."""
        threading.Thread(target=self.ask_sources_now, daemon=True).start()

    def check_all_sources(self):
        if getattr(self, "_sources_busy", False):
            self.log("Проверка источников уже идёт — подождите.")
            return
        self._sources_busy = True
        threading.Thread(target=self._check_all_sources_worker, daemon=True).start()

    def _check_all_sources_worker(self):
        """Проверяет все источники без ключа одновременно, а не по очереди."""
        self.log(f"Проверяю источники без ключа ({len(portcalls.SOURCES)} сайтов) — все сразу…")
        try:
            from concurrent.futures import ThreadPoolExecutor

            def check(source):
                try:
                    return portcalls.check_source(source, log=self.log)
                except Exception as error:
                    return {"key": source["key"], "title": source["title"],
                            "ok": False, "warn": False,
                            "detail": net.brief_error(error),
                            "checked": datetime.now().isoformat(timespec="seconds")}

            workers = max(1, min(8, len(portcalls.SOURCES)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for result in pool.map(check, portcalls.SOURCES):
                    self._store_source_result(result)
        finally:
            self._sources_busy = False
        self.log("Проверка источников завершена.")

    def close(self):
        try:
            self.core.stop()
            self.stop_bot_process()
        except Exception:
            pass
        finally:
            self.store.close()
            self.root.destroy()


# ------------------------------------------------------------------------ вход

def gui():
    try:
        import tkinter as tk
        from tkinter import ttk, messagebox
    except ImportError:
        raise AppError("Не найден Tkinter — установите Python с python.org (галочка tcl/tk).")

    config_path = CONFIG_PATH
    config = load_config(config_path)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not config_path.exists():
        save_config(config, config_path)
    store = Store(DB_PATH)

    # Второе окно на одну базу не открываем: две копии AIS-потока дерутся
    # за базу, одно окно замирает, и кажется, что данные перестали приходить.
    app_lock = core_module.claim_app_lock(store)
    if app_lock is None:
        store.close()
        # Молча выходим: диалог поверх уже открытого окна только мешает,
        # а строка в консоли объясняет причину тем, кто запускает из bat-файла.
        print("Ship Tracker уже запущен — второе окно не открываю: "
              "две копии делят один приём AIS, и база начинает замирать.")
        return None

    root = tk.Tk()
    try:
        app = App(tk, ttk, messagebox, root, config, store, config_path)
    except Exception:
        store.close()
        raise
    root.mainloop()
    app_lock.close()
    return app


def report_startup_error(error: BaseException) -> Path:
    """Показывает причину сбоя запуска и пишет её в data/errors.log.

    Без этого окно приложения просто исчезает вместе с консолью, и по
    сообщению «мигнуло и закрылось» причину не найти.
    """
    import traceback

    text = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    log_path = DATA_DIR / "errors.log"
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} =====\n")
            handle.write(text)
    except OSError:
        pass
    console_log(f"ОШИБКА ЗАПУСКА: {error.__class__.__name__}: {net.brief_error(error)}")
    console_log(text.strip())

    summary = f"{error.__class__.__name__}: {net.brief_error(error)}"
    body = (f"Приложение не смогло запуститься.\n\n{summary}\n\n"
            f"Подробности сохранены в файл:\n{log_path}")
    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, body, "Ship Tracker — ошибка запуска", 0x10)
            return log_path
        except Exception:
            pass
    try:
        from tkinter import messagebox
        messagebox.showerror("Ship Tracker — ошибка запуска", body)
    except Exception:
        pass
    return log_path


def headless(args) -> int:
    config_path = Path(args.config) if args.config else CONFIG_PATH
    config = load_config(config_path)
    if args.api_key:
        config["api_key"] = args.api_key
    save_config(config, config_path)

    store = Store(Path(config_path).parent / DB_PATH.name)
    core = RadarCore(config, store, log=console_log,
                     on_alert=lambda alert: console_log(
                         f"АЛЕРТ: {alert['name']} {alert['origin']} → {alert['destination']} "
                         f"({fmt_number(alert.get('sog'))} уз)"
                         + (" [Telegram]" if alert.get("ok") else
                            f" [в окно: {alert.get('error')}]")))

    minutes = float(args.minutes or 1)
    console_log(f"Запуск без окна на {minutes:g} мин, источник: живой AISStream.")
    if not (config.get("api_key") or "").strip():
        console_log("Внимание: ключ AISStream не задан, живой поток не подключится.")
    core.start()
    deadline = time.time() + minutes * 60
    try:
        while time.time() < deadline:
            time.sleep(1)
    except KeyboardInterrupt:
        console_log("Остановка по Ctrl+C.")
    core.stop()

    counts = store.counts()
    targets = core.targets()
    console_log(f"Итог: судов {counts['vessels']}, позиций {counts['positions']}, "
                f"визитов в порты {counts['visits']}, целей сейчас {len(targets)}, "
                f"алертов поднято за сеанс {core.stats['alerts']}, "
                f"отправлено в Telegram сегодня {store.alerts_count_today()}.")
    for target in targets:
        console_log(f"  цель: {target['name']} ({target['mmsi']}) "
                    f"{target['origin']} → {target['destination']} "
                    f"{fmt_number(target['sog'])} уз, вышел {target.get('departed_at')}")
    for alert in store.alerts(5):
        console_log(f"  алерт: {alert['sent_at']} {alert['name']} "
                    f"{alert['origin']} → {alert['destination']} "
                    f"{'отправлен' if alert['ok'] else alert['error']}")
    store.close()
    return 0


def test_telegram_cli(config) -> int:
    try:
        send_telegram(config.get("telegram_token"), config.get("telegram_chat_id"),
                      "✅ Ship Tracker на связи.")
    except AppError as error:
        console_log(f"ОШИБКА: {net.brief_error(error)}")
        return 1
    console_log("Тестовое сообщение отправлено.")
    return 0


def refresh_mmsi_cli(args) -> int:
    """Обновляет указанные суда прямо сейчас, без окна и без потока AIS.

    Нужно, когда по конкретному судну (например, закреплённому STAR) надо
    получить самые свежие координаты и паспорт, не дожидаясь цикла источников.
    """
    config_path = Path(args.config) if args.config else CONFIG_PATH
    config = load_config(config_path)
    store = Store(Path(config_path).parent / DB_PATH.name)
    core = RadarCore(config, store, log=console_log)
    # события карточки сайта и обогащения идут через очередь: без потребителя
    # паспорт, полученный по кнопке в консоли, терялся и не попадал в базу
    core._start_consumer()
    mmsis = [part.strip() for part in str(args.refresh_mmsi).split(",") if part.strip()]
    if not mmsis:
        console_log("Не указан ни один MMSI.")
        store.close()
        return 2
    for mmsi in mmsis:
        row = store.vessel(mmsi) or {}
        console_log(f"Обновляю {row.get('name') or 'без имени'} ({mmsi})…")
        try:
            result = core.refresh_vessel_now(mmsi)
        except Exception as error:
            console_log(f"  ошибка: {net.brief_error(error)}")
            continue
        console_log(f"  {result.get('text')}")
        time.sleep(1.5)  # очередь успевает записать паспорт из карточки
        fresh = store.vessel(mmsi) or {}
        console_log(f"  в базе: {fmt_number(fresh.get('lat'))}, "
                    f"{fmt_number(fresh.get('lon'))} · ход "
                    f"{fmt_number(fresh.get('sog'))} уз · позиция "
                    f"{fmt_moment(parse_iso(core_module.position_stamp(fresh)))}")
    store.close()
    return 0


def main():
    # жёсткие падения (сегфолт, исчерпание памяти) не оставляют Python-ошибки:
    # faulthandler пишет трассировку в data/crash.log, и причина не теряется
    try:
        import faulthandler

        crash_log = (DATA_DIR / "crash.log").open("a", encoding="utf-8")
        faulthandler.enable(file=crash_log)
    except (OSError, ImportError):
        pass
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    parser = argparse.ArgumentParser(
        description="Ship Tracker — наблюдение за судами по живому AIS")
    parser.add_argument("--headless", action="store_true", help="без окна, только поток и база")
    parser.add_argument("--minutes", type=float, default=60,
                        help="сколько минут работать в режиме без окна")
    parser.add_argument("--api-key", help="ключ AISStream (сохранится в настройки)")
    parser.add_argument("--config", help="путь к своему config.json")
    parser.add_argument("--test-telegram", action="store_true", help="проверить Telegram")
    parser.add_argument("--refresh-mmsi",
                        help="обновить суда с этими MMSI (через запятую) и выйти")
    args = parser.parse_args()

    if args.test_telegram:
        path = Path(args.config) if args.config else CONFIG_PATH
        sys.exit(test_telegram_cli(load_config(path)))
    if args.refresh_mmsi:
        sys.exit(refresh_mmsi_cli(args))
    if args.headless:
        sys.exit(headless(args))
    try:
        gui()
    except KeyboardInterrupt:
        pass
    except SystemExit:
        raise
    except BaseException as error:
        # Любой сбой запуска должен быть виден, а не закрывать окно молча.
        report_startup_error(error)
        sys.exit(1)


if __name__ == "__main__":
    main()


