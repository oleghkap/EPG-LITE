#!/usr/bin/env python3

"""
EPG-LITE Mix: сборка облегчённого EPG из epg.one (основной) и iptvx.one
(дополнительный — только для каналов, не покрытых передачами из epg.one).

Оглавление разделов:
  1. НАСТРОЙКИ СКРИПТА — ссылки, имена файлов, окно дат, обрезка описаний, удаление пустых <channel>.
  2. СЛОВАРИ И ПРАВИЛА ОЧИСТКИ — регулярные выражения для качества/стран, провайдерские приставки и MANUAL_ALIASES.
  3. УТИЛИТЫ НОРМАЛИЗАЦИИ — функции очистки и проверки совместимости названий.
  4. РАБОТА С ПЛЕЙЛИСТОМ M3U — скачивание плейлиста и обновление channels.txt.
  5. ПОСТРОЕНИЕ ИНДЕКСОВ И СОПОСТАВЛЕНИЕ — логика поиска каналов отдельно для epg.one и iptvx.one.
  6. СКАЧИВАНИЕ EPG И ОЧИСТКА ТЕГОВ — загрузка XMLTV, перевод времени в МСК, удаление icon и обрезка desc.
  7. ПОТОКОВАЯ ОБРАБОТКА ИСТОЧНИКА — фильтрация элементов, буферизация пустых каналов и подмена ID.
  8. СБОРКА И ОТЧЁТ ПОКРЫТИЯ — объединение обоих источников и запись epg_mix_coverage.txt.
  9. ТОЧКА ВХОДА — последовательный вызов всех функций.
"""

import gzip
import os
import re
import shutil
import tempfile
import urllib.request
import xml.etree.ElementTree as ET

from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


# ============================================================
# 1. НАСТРОЙКИ СКРИПТА (ссылки, имена файлов, окно дат, обрезка)
# ============================================================

EPG_URL = "http://epg.one/epg2.xml.gz"
IPTVX_EPG_URL = "https://iptvx.one/epg/epg.xml.gz"
TVTEAM_EPG_URL = "http://epg.team/tvteam.xml.gz"

PLAYLIST_URL_ENV = "PLAYLIST_URL"
MAX_PLAYLIST_SIZE = 50 * 1024 * 1024
RAW_PLAYLIST_FILE = "raw_playlist_lite.m3u"

REFERENCE_FILE = "channels.txt"

OUTPUT_FILE = "epg_mix.xml.gz"
RAW_FILE = "raw_epg_mix.xml.gz"
RAW_FILE_IPTVX = "raw_epg_mix_iptvx.xml.gz"
RAW_FILE_TVTEAM = "raw_epg_mix_tvteam.xml.gz"
COVERAGE_FILE = "epg_mix_coverage.txt"

# Окно дат относительно текущего дня по Москве (1 и 1 = вчера, сегодня, завтра)
DAYS_BEFORE = 1
DAYS_AFTER = 1

# Максимальная длина описания передачи (<desc>). None — не обрезать.
MAX_DESC_CHARS = 400

# Не записывать в итоговый XML пустые теги <channel>, у которых нет ни одной
# передачи в окне дат (уменьшает размер файла и убирает пустые карточки).
DROP_EMPTY_CHANNELS = True

# Теги, которые удаляются из <channel> и <programme> для экономии места
REMOVED_CHANNEL_TAGS = {"icon"}
REMOVED_PROGRAMME_TAGS = {"icon"}

MOSCOW = ZoneInfo("Europe/Moscow")

DOWNLOAD_TIMEOUT = 90
GZIP_LEVEL = 6
BUFFER_SIZE = 1024 * 1024


# ============================================================
# 2. СЛОВАРИ И ПРАВИЛА ОЧИСТКИ НАЗВАНИЙ КАНАЛОВ
#    (маркеры качества, коды стран, провайдерские приставки, алиасы)
# ============================================================

QUALITY_RE = re.compile(
    r"\b(ultra\s+hd|full\s+hd|fhd|hdr|uhd|4k|hevc|h\.?265|h\.?264|hd|sd|orig)\b",
    re.IGNORECASE,
)

# Коды стран в начале ("US: ...") или конце ("... HD US", "... [US]")
COUNTRY_CODES = (
    "RU|UA|UK|GB|US|DE|IL|TR|RO|PL|FR|CA|GE|AM|BY|LT|LV|RS|AZ|KZ|"
    "IT|ES|NL|BE|CH|AT|FI|SE|NO|DK|HU|CZ|BG|GR|HR|SI|SK|PT|IE|AU|NZ|"
    "IN|JP|KR|BR|AR|MX|MD"
)
COUNTRY_PREFIX_RE = re.compile(rf"^(?:{COUNTRY_CODES})\s*[-–—:]\s*", re.IGNORECASE)
COUNTRY_SUFFIX_RE = re.compile(rf"\s*[\[\(]?\s*(?:{COUNTRY_CODES})\s*[\]\)]?\s*$", re.IGNORECASE)

# Приставки-бренды провайдеров, которые отрезаются при поиске в iptvx.one
PROVIDER_PREFIXES = ("StrahTV", "Tviksel", "Red TV", "FRESH", "PG")
PROVIDER_PREFIX_RE = re.compile(
    r"^(?:" + "|".join(re.escape(p) for p in PROVIDER_PREFIXES) + r")\s+",
    re.IGNORECASE,
)

# Маркеры качества, которые считаются одинаковыми в epg.one
QUALITY_EQUIVALENTS = {
    "uhd": "4k",
    "ultrahd": "4k",
}

# Ручные алиасы для iptvx.one:
# "Название как в вашем плейлисте": {"Название(я) как в iptvx.one"}
MANUAL_ALIASES = {
    # Для iptvx.one
    "BCU Media HD OLD": {"BCU Media HD"},
    "ESPNU HD US": {"ESPN U HD"},
    "FilmUA Drama UA": {"Film.Ua Drama"},
    # Для tvteam.xml.gz
    "Cinemax Hits HD US": {"US: Cinemax Hits HD"},
    "Comedy Central HD US": {"US: Comedy Central HD"},
    "Cooking Channel HD US": {"US: Cooking Channel HD"},
    "Crime + Investigation HD US": {"Crime Investigation HD"},
    "Disney XD HD US": {"US: Disney XD HD"},
    "Duo 3 HD LT": {"EE: Duo 3"},
    "Fox 5 WNYW HD US": {"US: FOX New York HD"},
    "Fox Sports 1 HD US": {"US: FOX Sports 1 HD"},
    "Justice Central.TV HD US": {"US: Justice Central HD"},
    "Lifetime HD US": {"US: Lifetime HD"},
    "MeTV HD US": {"US: MeTV HD"},
    "NBC New York HD US": {"US: NBC New York HD"},
    "NFL Redzone HD US": {"US: NFL Red Zone HD"},
    "Playboy LA": {"Playboy"},
    "Playboy Plus": {"Playboy"},
    "SportsNet New York HD US": {"US: SportsNet New York HD"},
    "StrahTV Коломбо": {"Joker:Коломбо"},
    "StrahTV Том и Джерри": {"Velilla TV Том и Джерри HD"},
    "TBS HD US": {"US: TBS HD"},
    "TBS US": {"US: TBS HD"},
    "Tivibu Spor 1 HD TR": {"TR: Tivibu Spor 1 HD"},
    "TNT HD US": {"US: TNT HD"},
    "USA HD US": {"US: USA Network HD"},
    "USA US": {"US: USA Network HD"},
    "Willow HD US": {"US: Willow Sports HD"},
    "Перший Міський (Одеса) HD UA": {"UA: Перший міський (Одеса)"},
}


# ============================================================
# 3. УТИЛИТЫ НОРМАЛИЗАЦИИ И СРАВНЕНИЯ ИМЁН КАНАЛОВ
# ============================================================

def strip_provider_prefix(value):
    """Отрезает приставку провайдера (PG, StrahTV и др.) в начале названия."""
    return PROVIDER_PREFIX_RE.sub("", value or "", count=1).strip()


def normalize_name(value):
    """Приводит название к нижнему регистру, убирает спецсимволы и лишние пробелы."""
    value = (value or "").casefold().replace("ё", "е")
    value = re.sub(r"\+\s*(\d+)\b", r" plus \1 ", value)
    value = value.replace("+", " plus ")
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


def normalize_base_name(value):
    """Очищает название от маркеров качества (HD, FHD, 4K, orig) для базового поиска."""
    value = re.sub(r"\b(?:hd|fhd|uhd)\s+(?:50|60)\b", " ", value or "", flags=re.IGNORECASE)
    return normalize_name(QUALITY_RE.sub(" ", value))


def strip_country_prefix(value):
    """Убирает код страны в начале названия."""
    return COUNTRY_PREFIX_RE.sub("", value or "").strip()


def strip_country_suffix(value):
    """Убирает код страны в конце названия (в том числе в скобках [US] / (RU))."""
    return COUNTRY_SUFFIX_RE.sub("", value or "").strip()


def edge_country_codes(value):
    """Извлекает коды стран с краёв названия (для защиты от смешивания регионов)."""
    value = (value or "").strip()
    found = set()

    prefix = re.match(rf"^({COUNTRY_CODES})\s*[-–—:]\s*", value, re.IGNORECASE)
    suffix = re.search(rf"\s*[\[\(]?\s*({COUNTRY_CODES})\s*[\]\)]?$", value, re.IGNORECASE)

    if prefix:
        found.add(prefix.group(1).upper())
    if suffix:
        found.add(suffix.group(1).upper())

    return found


def quality_markers(value):
    """Возвращает набор маркеров качества из названия канала."""
    markers = set()
    for match in QUALITY_RE.finditer(value or ""):
        marker = match.group(1).casefold().replace(" ", "")
        markers.add(QUALITY_EQUIVALENTS.get(marker, marker))
    return markers


def base_names_compatible(source_name, reference_name):
    """Проверка совместимости для epg.one: качество и страна должны совпадать."""
    if quality_markers(source_name) != quality_markers(reference_name):
        return False

    source_countries = edge_country_codes(source_name)
    reference_countries = edge_country_codes(reference_name)
    if source_countries and reference_countries and source_countries.isdisjoint(reference_countries):
        return False

    return True


def base_names_compatible_iptvx(source_name, reference_name):
    """Проверка совместимости для iptvx.one: качество игнорируем, проверяем только страну."""
    source_countries = edge_country_codes(source_name)
    reference_countries = edge_country_codes(reference_name)
    if source_countries and reference_countries and source_countries.isdisjoint(reference_countries):
        return False

    return True


def _normalized_manual_aliases(raw_aliases):
    """Приводит ключи и значения MANUAL_ALIASES к очищенному базовому виду."""
    normalized = {}
    for key, values in raw_aliases.items():
        clean_key = strip_country_suffix(strip_country_prefix(key))
        normalized_key = normalize_base_name(clean_key)
        normalized_values = {
            normalize_base_name(strip_country_suffix(strip_country_prefix(value)))
            for value in values
        }
        normalized.setdefault(normalized_key, set()).update(normalized_values)
    return normalized


MANUAL_ALIASES_NORMALIZED = _normalized_manual_aliases(MANUAL_ALIASES)


def local_name(tag):
    """Убирает XML namespace из имени тега."""
    return tag.rsplit("}", 1)[-1]


# ============================================================
# 4. РАБОТА С ПЛЕЙЛИСТОМ M3U И ФАЙЛОМ channels.txt
#    (скачивание M3U, разбор #EXTINF, обновление эталонного списка)
# ============================================================

def find_m3u_title_separator(value):
    """Находит запятую перед названием канала в строке #EXTINF (вне кавычек)."""
    quote = None
    for index, char in enumerate(value):
        if quote:
            if char == quote:
                quote = None
        elif char in ('"', "'"):
            quote = char
        elif char == ",":
            return index
    return -1


def download_playlist(url, destination, max_size):
    """Скачивает M3U-плейлист по ссылке из переменной окружения PLAYLIST_URL."""
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; EPG-LITE-mix/1.0)"},
    )
    with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
        total = 0
        with open(destination, "wb") as output:
            while True:
                chunk = response.read(BUFFER_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_size:
                    raise RuntimeError("playlist download size limit exceeded")
                output.write(chunk)
    if total == 0:
        raise RuntimeError("empty playlist response")


def parse_m3u_playlist(path):
    """Извлекает из M3U список каналов: название, tvg-id и группу."""
    raw = Path(path).read_bytes()
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = raw.decode("cp1251")

    lines = content.splitlines()
    attribute_re = re.compile(r'([\w-]+)\s*=\s*"([^"]*)"')

    channels = []
    current_group = ""
    pending_index = None

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#EXTGRP:"):
            parts = line.partition(":")
            group = parts[-1].strip()
            if pending_index is not None and not channels[pending_index]["group_from_attribute"]:
                channels[pending_index]["group"] = group
            current_group = group
            continue

        if line.startswith("#EXTINF:"):
            separator = find_m3u_title_separator(line)
            if separator < 0:
                continue

            metadata = line[len("#EXTINF:"):separator]
            title = line[separator + 1:].strip()
            if not title:
                continue

            attributes = {
                key.casefold(): value.strip()
                for key, value in attribute_re.findall(metadata)
            }
            group_title = attributes.get("group-title", "")
            group = group_title or current_group
            tvg_id = attributes.get("tvg-id", "").strip()

            channels.append({
                "title": title.replace("|", "｜"),
                "tvg_id": tvg_id.replace("|", "｜"),
                "group": group.replace("|", "｜"),
                "group_from_attribute": bool(group_title),
            })
            pending_index = len(channels) - 1
            continue

        if not line.startswith("#"):
            pending_index = None

    if not channels:
        raise RuntimeError("playlist contains no #EXTINF channel records")

    return channels


def render_reference_channels(channels):
    """Форматирует список каналов в таблицу № | CHANNEL | TVG-ID | GRP."""
    lines = [
        "№    | CHANNEL                                 | TVG-ID                           | GRP            ",
        "-----+-----------------------------------------+----------------------------------+----------------",
    ]
    for number, channel in enumerate(channels, start=1):
        title = channel["title"].strip()
        tvg_id = (channel.get("tvg_id") or "").strip()
        group = (channel.get("group") or "").strip() or "Без категории"
        lines.append(f"{number:<5}| {title:<39} | {tvg_id:<32} | {group:<14}")
    return "\n".join(lines) + "\n"


def sync_reference_channels():
    """Обновляет channels.txt из плейлиста, только если в нём появились изменения."""
    path = Path(REFERENCE_FILE)
    playlist_url = os.environ.get(PLAYLIST_URL_ENV, "").strip()

    if not playlist_url:
        if path.is_file():
            print(f"{PLAYLIST_URL_ENV} не задан — использую существующий {REFERENCE_FILE}.")
            return
        raise RuntimeError(f"{PLAYLIST_URL_ENV} не задан, а {REFERENCE_FILE} не существует.")

    try:
        download_playlist(playlist_url, RAW_PLAYLIST_FILE, MAX_PLAYLIST_SIZE)
        channels = parse_m3u_playlist(RAW_PLAYLIST_FILE)
    except Exception as exc:
        if path.is_file():
            print(f"Не удалось обновить {REFERENCE_FILE} ({exc}); использую прежний список.")
            return
        raise RuntimeError(f"Не удалось получить список каналов из плейлиста: {exc}") from exc
    finally:
        if os.path.exists(RAW_PLAYLIST_FILE):
            os.remove(RAW_PLAYLIST_FILE)

    updated_content = render_reference_channels(channels)
    previous_content = path.read_text(encoding="utf-8-sig") if path.exists() else None

    if previous_content == updated_content:
        print(f"Плейлист: {len(channels)} каналов; {REFERENCE_FILE} уже актуален.")
        return

    temporary_path = path.with_name(path.name + ".pending")
    try:
        temporary_path.write_text(updated_content, encoding="utf-8")
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()

    print(f"Плейлист: {len(channels)} каналов; {REFERENCE_FILE} обновлён.")


def load_reference_channels(path):
    """Загружает эталонный список каналов из channels.txt."""
    file_path = Path(path)
    if not file_path.is_file():
        raise RuntimeError(f"Не найден {path}.")

    channels = []
    idx1, idx2, idx3 = 1, 2, 3

    with file_path.open("r", encoding="utf-8-sig") as file:
        for line_number, raw_line in enumerate(file, start=1):
            line = raw_line.strip()
            if not line or line.startswith("---"):
                continue
            if line_number == 1 and "CHANNEL" in line.upper():
                continue
            if not re.match(r"^\s*\d+\s*\|", line):
                continue

            columns = [part.strip() for part in line.split("|")]
            if len(columns) < 2 or not columns[idx1]:
                continue

            channels.append({
                "title": columns[idx1],
                "tvg_id": columns[idx2] if len(columns) > 2 else "",
                "group": columns[idx3] if len(columns) > 3 else "",
            })

    if not channels:
        raise RuntimeError(f"{path} не содержит ни одной строки с каналом.")

    return channels


# ============================================================
# 5. ПОСТРОЕНИЕ ИНДЕКСОВ И СОПОСТАВЛЕНИЕ КАНАЛОВ
#    (отдельные правила поиска для epg.one и iptvx.one)
# ============================================================

def build_reference_index(channels):
    """
    Индекс для epg.one (основной источник).
    Если у канала нечисловой tvg-id (от iptvx.one), он не добавляется в поиск
    по именам для epg.one, чтобы epg.one не перехватил его с чужой программой.
    """
    by_name = {}
    by_base_name = {}
    by_tvg_id = {}

    for channel in channels:
        title = channel["title"]
        tvg_id = (channel.get("tvg_id") or "").strip()

        if tvg_id:
            by_tvg_id.setdefault(tvg_id.casefold(), []).append(title)
            if not tvg_id.isdigit():
                continue

        normalized = normalize_name(title)
        if normalized:
            by_name.setdefault(normalized, []).append(title)

        countryless = strip_country_suffix(strip_country_prefix(title))
        base = normalize_base_name(countryless)
        if base:
            by_base_name.setdefault(base, []).append(title)

    return by_name, by_base_name, by_tvg_id


def build_iptvx_base_name_index(channels):
    """Базовый индекс для iptvx.one (с отрезанием приставок и ручными алиасами)."""
    by_base_name = {}

    for channel in channels:
        title = channel["title"]
        countryless = strip_country_suffix(strip_country_prefix(title))
        base = normalize_base_name(countryless)
        if base:
            by_base_name.setdefault(base, []).append(title)

            without_provider = strip_provider_prefix(countryless)
            if without_provider != countryless:
                base_without_provider = normalize_base_name(without_provider)
                if base_without_provider and base_without_provider != base:
                    by_base_name.setdefault(base_without_provider, []).append(title)

            for alias_base in MANUAL_ALIASES_NORMALIZED.get(base, ()):
                by_base_name.setdefault(alias_base, []).append(title)

    return by_base_name


def match_reference_titles(channel_id, display_names, by_name, by_base_name, by_tvg_id):
    """Сопоставление канала для epg.one: tvg-id -> точное имя -> базовое имя + качество."""
    if channel_id:
        tvg_matches = by_tvg_id.get(channel_id.strip().casefold())
        if tvg_matches:
            return set(tvg_matches)

    matched = set()
    for name in display_names:
        if name:
            normalized = normalize_name(name)
            if normalized in by_name:
                matched.update(by_name[normalized])

    if matched:
        return matched

    for name in display_names:
        if not name:
            continue
        countryless = strip_country_suffix(strip_country_prefix(name))
        base = normalize_base_name(countryless)
        for candidate_title in by_base_name.get(base, []):
            if base_names_compatible(name, candidate_title):
                matched.add(candidate_title)

    return matched


def match_reference_titles_iptvx(channel_id, display_names, by_name, by_base_name_iptvx, by_tvg_id):
    """Сопоставление канала для iptvx.one: tvg-id -> точное имя + базовое имя без качества."""
    if channel_id:
        tvg_matches = by_tvg_id.get(channel_id.strip().casefold())
        if tvg_matches:
            return set(tvg_matches)

    matched = set()
    for name in display_names:
        if name:
            normalized = normalize_name(name)
            if normalized in by_name:
                matched.update(by_name[normalized])

    for name in display_names:
        if not name:
            continue
        countryless = strip_country_suffix(strip_country_prefix(name))
        base = normalize_base_name(countryless)
        for candidate_title in by_base_name_iptvx.get(base, []):
            if base_names_compatible_iptvx(name, candidate_title):
                matched.add(candidate_title)

    return matched


# ============================================================
# 6. СКАЧИВАНИЕ EPG, РАЗБОР ДАТ И ОЧИСТКА ТЕГОВ XMLTV
# ============================================================

def download_file(url, destination):
    """Скачивает и проверяет целостность GZIP-архива с телепрограммой."""
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; EPG-LITE-mix/1.0)"},
    )
    try:
        print(f"Скачивание: {url}")
        if os.path.exists(destination):
            os.remove(destination)

        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
            with open(destination, "wb") as output:
                shutil.copyfileobj(response, output, BUFFER_SIZE)

        file_size = os.path.getsize(destination)
        if file_size < 100:
            raise RuntimeError(f"Слишком маленький файл: {file_size} байт.")

        with open(destination, "rb") as source:
            if source.read(2) != b"\x1f\x8b":
                raise RuntimeError("Полученный файл не является GZIP-архивом.")

        with gzip.open(destination, "rb") as source:
            while source.read(BUFFER_SIZE):
                pass

        print(f"Скачивание завершено: {file_size / 1024 / 1024:.2f} МБ")
        return True
    except Exception as exc:
        print(f"Ошибка скачивания: {exc}")
        if os.path.exists(destination):
            os.remove(destination)
        return False


XMLTV_DATETIME_PATTERN = re.compile(r"^\s*(\d{14})(?:\s*([+-])(\d{2}):?(\d{2}))?\s*$")


def parse_xmltv_datetime(value):
    """Парсит дату XMLTV и переводит её в московский часовой пояс."""
    if not value:
        return None
    match = XMLTV_DATETIME_PATTERN.fullmatch(value)
    if not match:
        return None
    try:
        parsed = datetime.strptime(match.group(1), "%Y%m%d%H%M%S")
        sign = match.group(2)
        if sign:
            hours = int(match.group(3))
            minutes = int(match.group(4))
            if hours > 23 or minutes > 59:
                return None
            offset_minutes = hours * 60 + minutes
            if sign == "-":
                offset_minutes = -offset_minutes
            return parsed.replace(tzinfo=timezone(timedelta(minutes=offset_minutes))).astimezone(MOSCOW)
        return parsed.replace(tzinfo=MOSCOW)
    except (ValueError, OverflowError):
        return None


def get_programme_times(element):
    """Возвращает (start, stop) передачи или (None, None), если даты некорректны."""
    start_value = element.get("start")
    if not start_value:
        return None, None
    start = parse_xmltv_datetime(start_value)
    if start is None:
        return None, None

    stop_value = element.get("stop")
    if stop_value is None:
        return start, None
    stop = parse_xmltv_datetime(stop_value)
    if stop is None or stop <= start:
        return None, None
    return start, stop


def programme_is_in_window(start, stop, window_start, window_end):
    """Проверяет, попадает ли передача в заданное окно дат."""
    if start is None:
        return False
    if stop is None:
        return window_start <= start < window_end
    return start < window_end and stop > window_start


def remove_unneeded_tags(element, tags_to_remove):
    """Удаляет ненужные дочерние теги (например, icon) из элемента."""
    for child in list(element):
        if local_name(child.tag) in tags_to_remove:
            element.remove(child)


def truncate_description(element, limit):
    """Обрезает текст описания <desc> до заданного лимита символов."""
    if limit is None:
        return
    for child in element:
        if local_name(child.tag) == "desc":
            text = child.text or ""
            if len(text) > limit:
                child.text = text[:limit]
            return


def get_display_names(element):
    """Возвращает список названий канала из тегов <display-name>."""
    return [
        "".join(child.itertext()).strip()
        for child in element
        if local_name(child.tag) == "display-name"
    ]


# ============================================================
# 7. ПОТОКОВАЯ ОБРАБОТКА ОДНОГО ИСТОЧНИКА EPG
#    (фильтрация каналов/передач, буферизация пустых, подмена ID)
# ============================================================

def process_epg_source(
    source_path,
    programmes_output,
    match_titles_fn,
    title_filter,
    window_start,
    window_end,
    tag_tally,
    title_to_output_id=None,
):
    """
    Читает XMLTV-поток одного источника:
      - теги <programme> сразу пишет в programmes_output;
      - теги <channel> возвращает списком байтов (только те, у которых
        нашлась хотя бы 1 передача, если DROP_EMPTY_CHANNELS=True);
      - попутно собирает статистику по ненулевым тегам в tag_tally.
    """
    stats = {
        "xml_channels_seen": 0,
        "channels_kept": 0,
        "channels_dropped": 0,
        "total_programmes": 0,
        "kept_programmes": 0,
        "matched_reference_titles": set(),
        "channel_id_to_titles": {},
        "channels_with_kept_programme": set(),
    }

    channel_id_to_output_ids = {}
    pending_channels = {}
    kept_channel_chunks = []
    flushed_channel_ids = set()

    root_element = None
    root_attrib = {}
    root_tag = "tv"
    depth = 0

    with gzip.open(source_path, "rb") as source:
        for event, element in ET.iterparse(source, events=("start", "end")):
            if event == "start":
                depth += 1
                if depth == 1:
                    root_element = element
                    root_tag = element.tag
                    root_attrib = dict(element.attrib)
                continue

            if depth == 2:
                tag = local_name(element.tag)

                if tag == "channel":
                    stats["xml_channels_seen"] += 1
                    channel_id = element.get("id", "").strip()
                    display_names = get_display_names(element)

                    matched_titles = match_titles_fn(channel_id, display_names)
                    if title_filter is not None:
                        matched_titles = matched_titles & title_filter

                    if matched_titles and channel_id:
                        stats["channel_id_to_titles"].setdefault(channel_id, set()).update(matched_titles)
                        stats["matched_reference_titles"].update(matched_titles)

                        if title_to_output_id is not None:
                            output_ids = {
                                title_to_output_id.get(t)
                                for t in matched_titles
                                if title_to_output_id.get(t)
                            }
                        else:
                            output_ids = set()

                        if not output_ids:
                            output_ids = {channel_id}

                        channel_id_to_output_ids.setdefault(channel_id, set()).update(output_ids)

                        # Учитываем теги канала (только для сохраняемых каналов)
                        raw_ch_tags = {}
                        for child in element:
                            ctag = local_name(child.tag)
                            raw_ch_tags[ctag] = raw_ch_tags.get(ctag, 0) + len(ET.tostring(child, encoding="utf-8"))

                        remove_unneeded_tags(element, REMOVED_CHANNEL_TAGS)

                        final_ch_tags = {}
                        for child in element:
                            ctag = local_name(child.tag)
                            final_ch_tags[ctag] = final_ch_tags.get(ctag, 0) + len(ET.tostring(child, encoding="utf-8"))

                        serialized_list = []
                        for out_id in sorted(output_ids):
                            element.set("id", out_id)
                            serialized_list.append(
                                ET.tostring(element, encoding="utf-8", short_empty_elements=True)
                            )

                        if DROP_EMPTY_CHANNELS:
                            pending_channels.setdefault(channel_id, []).append(
                                (serialized_list, raw_ch_tags, final_ch_tags)
                            )
                        else:
                            for chunk in serialized_list:
                                kept_channel_chunks.append(chunk)
                            stats["channels_kept"] += 1
                            for ctag, b_cnt in raw_ch_tags.items():
                                rec = tag_tally["channel"].setdefault(ctag, [0, 0, 0])
                                rec[0] += 1
                                rec[1] += b_cnt
                                rec[2] += final_ch_tags.get(ctag, 0)
                    else:
                        stats["channels_dropped"] += 1

                elif tag == "programme":
                    stats["total_programmes"] += 1
                    channel_id = element.get("channel", "").strip()

                    if channel_id in channel_id_to_output_ids:
                        start, stop = get_programme_times(element)
                        if start is not None and programme_is_in_window(start, stop, window_start, window_end):
                            if DROP_EMPTY_CHANNELS and channel_id not in flushed_channel_ids:
                                for serialized_list, raw_ch_tags, final_ch_tags in pending_channels.pop(channel_id, ()):
                                    kept_channel_chunks.extend(serialized_list)
                                    for ctag, b_cnt in raw_ch_tags.items():
                                        rec = tag_tally["channel"].setdefault(ctag, [0, 0, 0])
                                        rec[0] += 1
                                        rec[1] += b_cnt
                                        rec[2] += final_ch_tags.get(ctag, 0)
                                flushed_channel_ids.add(channel_id)
                                stats["channels_kept"] += 1

                            for child in element:
                                ptag = local_name(child.tag)
                                rec = tag_tally["programme"].setdefault(ptag, [0, 0, 0])
                                rec[0] += 1
                                rec[1] += len(ET.tostring(child, encoding="utf-8"))

                            remove_unneeded_tags(element, REMOVED_PROGRAMME_TAGS)
                            truncate_description(element, MAX_DESC_CHARS)

                            for child in element:
                                ptag = local_name(child.tag)
                                tag_tally["programme"][ptag][2] += len(ET.tostring(child, encoding="utf-8"))

                            stats["kept_programmes"] += 1
                            stats["channels_with_kept_programme"].add(channel_id)

                            for out_id in sorted(channel_id_to_output_ids[channel_id]):
                                element.set("channel", out_id)
                                programmes_output.write(
                                    ET.tostring(element, encoding="utf-8", short_empty_elements=True)
                                )

                if root_element is not None:
                    root_element.remove(element)
                element.clear()

            depth -= 1

    if DROP_EMPTY_CHANNELS:
        stats["channels_dropped"] += len(pending_channels)

    return stats, kept_channel_chunks, root_tag, root_attrib


# ============================================================
# 8. СБОРКА ИТОГОВОГО ФАЙЛА И ФОРМИРОВАНИЕ ОТЧЁТА ПОКРЫТИЯ
# ============================================================

def build_mix_epg(epgone_path, iptvx_path, tvteam_path, output_path, reference_channels):
    """Объединяет epg.one и iptvx.one в epg_mix.xml.gz и пишет epg_mix_coverage.txt."""
    reference_titles = [channel["title"] for channel in reference_channels]
    by_name, by_base_name, by_tvg_id = build_reference_index(reference_channels)
    by_base_name_iptvx = build_iptvx_base_name_index(reference_channels)

    title_to_tvg_id = {
        channel["title"]: (channel.get("tvg_id") or "").strip()
        for channel in reference_channels
    }

    today = datetime.now(MOSCOW).date()
    first_day = today - timedelta(days=DAYS_BEFORE)
    last_day = today + timedelta(days=DAYS_AFTER)

    window_start = datetime.combine(first_day, time.min, tzinfo=MOSCOW)
    window_end = datetime.combine(last_day + timedelta(days=1), time.min, tzinfo=MOSCOW)
    total_window_days = DAYS_BEFORE + DAYS_AFTER + 1

    print()
    print("=" * 55)
    print("EPG-LITE mix: epg.one + iptvx.one")
    print("=" * 55)
    print(f"Эталонных каналов ({REFERENCE_FILE}): {len(reference_titles)}")
    print(f"Окно дат: {first_day} — {last_day} ({total_window_days} дн.)")

    epgone_source_size = os.path.getsize(epgone_path)
    iptvx_source_size = os.path.getsize(iptvx_path)
    tvteam_source_size = os.path.getsize(tvteam_path)

    output_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(output_dir, exist_ok=True)

    fd, temporary_output = tempfile.mkstemp(prefix="epg_mix_", suffix=".xml.gz", dir=output_dir)
    os.close(fd)

    fd_prog, temp_programmes = tempfile.mkstemp(prefix="epg_prog_", suffix=".bin", dir=output_dir)
    os.close(fd_prog)

    # Словарь тегов: {tag: [count, raw_bytes, final_bytes]}
    tag_tally = {"programme": {}, "channel": {}}

    try:
        with open(temp_programmes, "wb") as prog_out:
            print(f"Источник 1 (основной): {EPG_URL}")
            stats_epgone, ch_chunks_1, root_tag, root_attrib = process_epg_source(
                epgone_path,
                prog_out,
                match_titles_fn=lambda ch_id, names: match_reference_titles(
                    ch_id, names, by_name, by_base_name, by_tvg_id
                ),
                title_filter=None,
                window_start=window_start,
                window_end=window_end,
                tag_tally=tag_tally,
            )

            titles_with_programme_epgone = {
                title
                for ch_id in stats_epgone["channels_with_kept_programme"]
                for title in stats_epgone["channel_id_to_titles"].get(ch_id, ())
            }
            remaining_titles = set(reference_titles) - titles_with_programme_epgone

            print(f"Источник 2 (дополнительный): {IPTVX_EPG_URL}")
            print(f"Каналов для добора в источнике 2: {len(remaining_titles)}")

            stats_iptvx, ch_chunks_2, _, _ = process_epg_source(
                iptvx_path,
                prog_out,
                match_titles_fn=lambda ch_id, names: match_reference_titles_iptvx(
                    ch_id, names, by_name, by_base_name_iptvx, by_tvg_id
                ),
                title_filter=remaining_titles,
                window_start=window_start,
                window_end=window_end,
                tag_tally=tag_tally,
                title_to_output_id=title_to_tvg_id,
            )
            titles_with_programme_iptvx = {
                title
                for ch_id in stats_iptvx["channels_with_kept_programme"]
                for title in stats_iptvx["channel_id_to_titles"].get(ch_id, ())
            }
            remaining_after_2 = remaining_titles - titles_with_programme_iptvx

            print(f"Источник 3 (дополнительный): {TVTEAM_EPG_URL}")
            print(f"Каналов для добора в источнике 3: {len(remaining_after_2)}")

            stats_tvteam, ch_chunks_3, _, _ = process_epg_source(
                tvteam_path,
                prog_out,
                match_titles_fn=lambda ch_id, names: match_reference_titles_iptvx(
                    ch_id, names, by_name, by_base_name_iptvx, by_tvg_id
                ),
                title_filter=remaining_after_2,
                window_start=window_start,
                window_end=window_end,
                tag_tally=tag_tally,
                title_to_output_id=title_to_tvg_id,
            )

        with gzip.open(temporary_output, "wb", compresslevel=GZIP_LEVEL) as output:
            output.write(b'<?xml version="1.0" encoding="utf-8"?>\n')
            root_shell = ET.Element(root_tag, root_attrib)
            opening_tag, closing_part = ET.tostring(
                root_shell, encoding="utf-8", short_empty_elements=False
            ).rsplit(b"</", 1)
            output.write(opening_tag)

            for chunk in ch_chunks_1:
                output.write(chunk)
            for chunk in ch_chunks_2:
                output.write(chunk)
            for chunk in ch_chunks_3:
                output.write(chunk)

            with open(temp_programmes, "rb") as prog_in:
                shutil.copyfileobj(prog_in, output, BUFFER_SIZE)

            output.write(b"</" + closing_part)

        print("Проверка итогового GZIP и XML...")
        checked_elements = 0
        with gzip.open(temporary_output, "rb") as check_file:
            for _, _ in ET.iterparse(check_file, events=("end",)):
                checked_elements += 1

        total_channels_kept = stats_epgone["channels_kept"] + stats_iptvx["channels_kept"] + stats_tvteam["channels_kept"]
        total_programmes_kept = stats_epgone["kept_programmes"] + stats_iptvx["kept_programmes"] + stats_tvteam["kept_programmes"]

        if checked_elements == 0 or total_channels_kept == 0 or total_programmes_kept == 0:
            raise ValueError("Итоговый XML пуст или не содержит передач.")

        os.replace(temporary_output, output_path)

    except Exception:
        if os.path.exists(temporary_output):
            os.remove(temporary_output)
        raise
    finally:
        if os.path.exists(temp_programmes):
            os.remove(temp_programmes)

    # --- Подсчёт статистики и запись epg_mix_coverage.txt ---

    title_to_group = {
        ch["title"]: (ch.get("group") or "").strip() or "Без категории"
        for ch in reference_channels
    }
    title_to_number = {
        ch["title"]: num
        for num, ch in enumerate(reference_channels, start=1)
    }

    titles_with_programme_iptvx = {
        title
        for ch_id in stats_iptvx["channels_with_kept_programme"]
        for title in stats_iptvx["channel_id_to_titles"].get(ch_id, ())
    }
    titles_with_programme_tvteam = {
        title
        for ch_id in stats_tvteam["channels_with_kept_programme"]
        for title in stats_tvteam["channel_id_to_titles"].get(ch_id, ())
    }
    titles_with_programme_total = (
        titles_with_programme_epgone
        | titles_with_programme_iptvx
        | titles_with_programme_tvteam
    )

    matched_titles_epgone = stats_epgone["matched_reference_titles"]
    titles_without_programme_epgone = matched_titles_epgone - titles_with_programme_epgone
    unmatched_titles_epgone = set(reference_titles) - matched_titles_epgone

    matched_titles_iptvx = stats_iptvx["matched_reference_titles"]
    titles_without_programme_iptvx = matched_titles_iptvx - titles_with_programme_iptvx
    unmatched_titles_iptvx = remaining_titles - matched_titles_iptvx

    still_without_programme = sorted(
        set(reference_titles) - titles_with_programme_total,
        key=lambda t: title_to_number.get(t, 0),
    )
    covered_by_iptvx = sorted(
        titles_with_programme_iptvx,
        key=lambda t: title_to_number.get(t, 0),
    )
    matched_titles_tvteam = stats_tvteam["matched_reference_titles"]
    titles_without_programme_tvteam = matched_titles_tvteam - titles_with_programme_tvteam
    unmatched_titles_tvteam = remaining_after_2 - matched_titles_tvteam

    covered_by_tvteam = sorted(
        titles_with_programme_tvteam,
        key=lambda t: title_to_number.get(t, 0),
    )

    rem_ref_3 = len(remaining_after_2) or 1
    matched_xml_tvteam = len(stats_tvteam["channel_id_to_titles"])
    empty_xml_tvteam = matched_xml_tvteam - stats_tvteam["channels_kept"]

    total_ref = len(reference_titles) or 1
    rem_ref = len(remaining_titles) or 1

    matched_xml_epgone = len(stats_epgone["channel_id_to_titles"])
    empty_xml_epgone = matched_xml_epgone - stats_epgone["channels_kept"]
    matched_xml_iptvx = len(stats_iptvx["channel_id_to_titles"])
    empty_xml_iptvx = matched_xml_iptvx - stats_iptvx["channels_kept"]

    output_compressed_size = os.path.getsize(output_path)
    with gzip.open(output_path, "rb") as out_f:
        output_uncompressed_size = sum(len(c) for c in iter(lambda: out_f.read(BUFFER_SIZE), b""))

    report_lines = [
        "=" * 60,
        "РЕЗУЛЬТАТ",
        "=" * 60,
        "",
        f"Сегодня по Москве: {today}",
        f"Окно дат: {first_day} — {last_day} ({total_window_days} дн., DAYS_BEFORE={DAYS_BEFORE}, DAYS_AFTER={DAYS_AFTER})",
        f"Обрезка desc: {MAX_DESC_CHARS if MAX_DESC_CHARS else 'выключена'} символов",
        f"Удалять пустые каналы <channel>: {'да' if DROP_EMPTY_CHANNELS else 'нет'}",
        "",
        "ИСТОЧНИК 1 (основной) epg.one:",
        f"  Всего непокрытых каналов из {REFERENCE_FILE}:  {len(reference_titles)}",
        f"    - сопоставлено каналов:                  {len(matched_titles_epgone)} ({len(matched_titles_epgone) / total_ref:.1%})",
        f"      * с передачами в окне дат:             {len(titles_with_programme_epgone)}",
        f"      * без передач в окне дат:              {len(titles_without_programme_epgone)}",
        f"    - не найдено в источнике 1:              {len(unmatched_titles_epgone)}",
        f"  Всего карточек каналов в epg.one:          {stats_epgone['xml_channels_seen']}",
        f"    - совпало с плейлистом:                  {matched_xml_epgone} (без дублей SD/HD/orig)",
        f"    - записано в итоговый файл:              {stats_epgone['channels_kept']} (с передачами)",
        f"    - отброшено пустых:                      {empty_xml_epgone} (без передач)",
        f"  Всего передач в источнике epg.one:         {stats_epgone['total_programmes']}",
        f"  Передач сохранено:                         {stats_epgone['kept_programmes']}",
        "",
        "ИСТОЧНИК 2 (дополнительный) iptvx.one:",
        f"  Непокрытых каналов источником 1:           {len(remaining_titles)}",
        f"    - сопоставлено каналов:                  {len(matched_titles_iptvx)} ({len(matched_titles_iptvx) / rem_ref:.1%})",
        f"      * с передачами в окне дат:             {len(titles_with_programme_iptvx)}",
        f"      * без передач в окне дат:              {len(titles_without_programme_iptvx)}",
        f"    - не найдено в источнике 2:              {len(unmatched_titles_iptvx)}",
        f"  Всего карточек каналов в iptvx.one:        {stats_iptvx['xml_channels_seen']}",
        f"    - совпало с плейлистом:                  {matched_xml_iptvx}",
        f"    - записано в итоговый файл:              {stats_iptvx['channels_kept']} (с передачами)",
        f"    - отброшено пустых:                      {empty_xml_iptvx} (без передач)",
        f"  Всего передач в источнике iptvx.one:       {stats_iptvx['total_programmes']}",
        f"  Передач сохранено:                         {stats_iptvx['kept_programmes']}",
        "",
        "ИСТОЧНИК 3 (дополнительный) tvteam:",
        f"  Непокрытых после источников 1 и 2:         {len(remaining_after_2)}",
        f"    - сопоставлено каналов:                  {len(matched_titles_tvteam)} ({len(matched_titles_tvteam) / rem_ref_3:.1%})",
        f"      * с передачами в окне дат:             {len(titles_with_programme_tvteam)}",
        f"      * без передач в окне дат:              {len(titles_without_programme_tvteam)}",
        f"    - не найдено в источнике 3:              {len(unmatched_titles_tvteam)}",
        f"  Всего карточек каналов в tvteam:           {stats_tvteam['xml_channels_seen']}",
        f"    - совпало с плейлистом:                  {matched_xml_tvteam}",
        f"    - записано в итоговый файл:              {stats_tvteam['channels_kept']} (с передачами)",
        f"    - отброшено пустых:                      {empty_xml_tvteam} (без передач)",
        f"  Всего передач в источнике tvteam:          {stats_tvteam['total_programmes']}",
        f"  Передач сохранено:                         {stats_tvteam['kept_programmes']}",
        "",
        "ИТОГО ПО ВСЕМ ИСТОЧНИКАМ:",
        f"  Эталонных каналов в плейлисте:             {len(reference_titles)}",
        f"  Покрыто передачами (всего):                {len(titles_with_programme_total)} ({len(titles_with_programme_total) / total_ref:.1%})",
        f"    - из них источником 1:                   {len(titles_with_programme_epgone)}",
        f"    - добавил источник 2:                    {len(titles_with_programme_iptvx)}",
        f"    - добавил источник 3:                    {len(titles_with_programme_tvteam)}",
        f"  Остались без передач:                      {len(still_without_programme)}",
        f"  Уникальных <channel> в итоговом XML:       {total_channels_kept}",
        f"  Передач <programme> в итоговом XML:        {total_programmes_kept}",
        "",
        "РАЗМЕРЫ:",
        f"  Источник epg.one (GZIP):     {epgone_source_size / 1024 / 1024:.2f} МБ",
        f"  Источник iptvx.one (GZIP):   {iptvx_source_size / 1024 / 1024:.2f} МБ",
        f"  Источник tvteam (GZIP):      {tvteam_source_size / 1024 / 1024:.2f} МБ",
        f"  Итоговый GZIP:               {output_compressed_size / 1024 / 1024:.2f} МБ",
        f"  Итоговый XML:                {output_uncompressed_size / 1024 / 1024:.2f} МБ",
        "",
        f"Готово: {output_path}",
        "=" * 60,
    ]

    print()
    for line in report_lines:
        print(line)

    coverage_path = os.path.join(output_dir or ".", COVERAGE_FILE)
    with open(coverage_path, "w", encoding="utf-8") as coverage_file:
        coverage_file.write("\n".join(report_lines) + "\n\n")

        # Короткая таблица только ненулевых тегов передач и каналов
        for section_title, tally_key, removed_set in (
            ("ТЕГИ ПЕРЕДАЧ:", "programme", REMOVED_PROGRAMME_TAGS),
            ("ТЕГИ КАНАЛОВ:", "channel", REMOVED_CHANNEL_TAGS),
        ):
            items = tag_tally[tally_key]
            total_raw = sum(v[1] for v in items.values()) or 1
            coverage_file.write(f"{section_title}\n")
            coverage_file.write(f"{'тег':<16}{'статус':>10}{'раз':>9}{'было МБ':>12}{'в файле МБ':>13}{'% объёма':>10}\n")
            for tname, (cnt, raw_b, fin_b) in sorted(items.items(), key=lambda x: x[1][1], reverse=True):
                if tname == "desc" and MAX_DESC_CHARS is not None:
                    status = "обрезан"
                elif tname in removed_set:
                    status = "нет"
                else:
                    status = "да"
                coverage_file.write(
                    f"{tname:<16}{status:>10}{cnt:>9}{raw_b / 1024 / 1024:>9.2f} МБ{fin_b / 1024 / 1024:>10.2f} МБ{raw_b / total_raw:>10.1%}\n"
                )
            coverage_file.write("\n")
        
        # Сводка: из чего складывается весь объём итогового несжатого XML
        idx_final = 2
        prog_tags_bytes = sum(v[idx_final] for v in tag_tally["programme"].values())
        chan_tags_bytes = sum(v[idx_final] for v in tag_tally["channel"].values())
        wrappers_bytes = max(0, output_uncompressed_size - prog_tags_bytes - chan_tags_bytes)
        total_xml = output_uncompressed_size or 1

        coverage_file.write(
            f"ИТОГОВЫЙ XML ({output_uncompressed_size / 1024 / 1024:.2f} МБ):\n"
            f"  - внутренние теги передач (<title>, <desc>, ...): "
            f"{prog_tags_bytes / 1024 / 1024:>6.2f} МБ ({prog_tags_bytes / total_xml:.1%})\n"
            f"  - внутренние теги каналов (<display-name>):        "
            f"{chan_tags_bytes / 1024 / 1024:>6.2f} МБ ({chan_tags_bytes / total_xml:.1%})\n"
            f"  - обёртки <programme>/<channel> и их атрибуты:     "
            f"{wrappers_bytes / 1024 / 1024:>6.2f} МБ ({wrappers_bytes / total_xml:.1%})\n\n"
        )
        coverage_file.write(   
            f"КАНАЛЫ, ДОБАВЛЕННЫЕ ИСТОЧНИКОМ 2 (iptvx.one) — {len(covered_by_iptvx)}:\n"
        )
        for title in covered_by_iptvx:
            coverage_file.write(
                f"  {title_to_number.get(title, 0)}. {title} ({title_to_tvg_id.get(title, '')}, {title_to_group.get(title, '')})\n"
            )
        coverage_file.write(
            f"\nКАНАЛЫ, ДОБАВЛЕННЫЕ ИСТОЧНИКОМ 3 (tvteam) — {len(covered_by_tvteam)}:\n"
        )
        for title in covered_by_tvteam:
            coverage_file.write(
                f"  {title_to_number.get(title, 0)}. {title} ({title_to_tvg_id.get(title, '')}, {title_to_group.get(title, '')})\n"
            )
        coverage_file.write(
            f"\nКАНАЛЫ БЕЗ ЕДИНОЙ ПЕРЕДАЧИ В ЭТОМ ОКНЕ ДАТ ({len(still_without_programme)}):\n"
        )
        for title in still_without_programme:
            coverage_file.write(
                f"  {title_to_number.get(title, 0)}. {title} ({title_to_tvg_id.get(title, '')}, {title_to_group.get(title, '')})\n"
            )

# ============================================================
# 9. ТОЧКА ВХОДА (запуск всех этапов по очереди)
# ============================================================

def main():
    sync_reference_channels()
    reference_channels = load_reference_channels(REFERENCE_FILE)

    if not download_file(EPG_URL, RAW_FILE):
        raise RuntimeError("Не удалось скачать основной источник EPG (epg.one).")

    if not download_file(IPTVX_EPG_URL, RAW_FILE_IPTVX):
        raise RuntimeError("Не удалось скачать дополнительный источник EPG (iptvx.one).")

    if not download_file(TVTEAM_EPG_URL, RAW_FILE_TVTEAM):
        raise RuntimeError("Не удалось скачать дополнительный источник EPG (tvteam).")

    try:
        build_mix_epg(RAW_FILE, RAW_FILE_IPTVX, RAW_FILE_TVTEAM, OUTPUT_FILE, reference_channels)
    finally:
        for path in (RAW_FILE, RAW_FILE_IPTVX, RAW_FILE_TVTEAM):
            if os.path.exists(path):
                os.remove(path)

if __name__ == "__main__":
    main()
