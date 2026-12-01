#!/usr/bin/env python3

"""
EPG-LITE Mix.

Что делает:
  1. Сам скачивает ваш M3U-плейлист (PLAYLIST_URL) и строит из него
     СОБСТВЕННЫЙ список каналов — channels.txt, формат:
         № | CHANNEL | TVG-ID | GRP
     При первом запуске файл создаётся. При каждом следующем запуске
     плейлист скачивается заново и сравнивается с уже сохранённым
     channels.txt: если ничего не изменилось — файл не
     перезаписывается; если состав/tvg-id/группы изменились —
     перезаписывается целиком.
  2. Скачивает ДВА источника EPG:
       - epg.one (ОСНОВНОЙ) — обрабатывается ровно так же, как в
         epg_lite.py: tvg-id → точное имя → базовое имя с ОБЯЗАТЕЛЬНЫМ
         совпадением маркера качества (UHD/4K считаются одним и тем же,
         см. QUALITY_EQUIVALENTS). Эта логика не менялась.
       - iptvx.one (ДОПОЛНИТЕЛЬНЫЙ) — используется ТОЛЬКО для каналов,
         которые основной источник не смог покрыть передачами (не нашёл
         вовсе, либо нашёл, но без единой передачи в окне дат) —
         пересечений с epg.one быть не должно. Сопоставление для этого
         источника отдельное: tvg-id (у части каналов в плейлисте он
         случайно совпадает с id из iptvx.one) → точное имя → базовое
         имя БЕЗ учёта маркера качества (он у iptvx.one и в плейлисте
         расставлен непоследовательно), с отрезанием известных
         провайдерских приставок бренда (PROVIDER_PREFIXES — PG,
         StrahTV, Tviksel, FRESH, Red TV), которых у iptvx.one в
         названии нет, + ручные алиасы MANUAL_ALIASES для каналов,
         которые iptvx.one называет совсем иначе (не просто без
         приставки бренда), а также для случаев, когда ОДИН И ТОТ ЖЕ
         физический канал прописан в вашем плейлисте дважды под разными
         tvg-id с разными суффиксами типа "OLD" (например, BCU Media HD
         и BCU Media HD OLD) — такие пары тоже регистрируются как
         алиасы, чтобы программа дублировалась на оба.
  3. Оставляет только те каналы источников, которые реально есть в
     channels.txt (детали сопоставления — см. match_reference_titles
     для epg.one и match_reference_titles_iptvx для iptvx.one выше).
  4. ВАЖНО для совместимости с ТВ-плеерами: для каналов, добавленных
     ИСТОЧНИКОМ 2 (iptvx.one), итоговый <channel id="..."> и
     <programme channel="..."> переписываются на tvg-id ИЗ ВАШЕГО
     ПЛЕЙЛИСТА (channels.txt), а не оставляются как собственный
     внутренний id iptvx.one. Иначе плеер сопоставляет программу с
     каналом строго по tvg-id из M3U == id в XMLTV, а raw-id iptvx.one
     (например, "5kanal-ru") с этим tvg-id не совпадает — и часть
     ТВ-приложений (строгих в этом смысле) просто не покажет программу
     для таких каналов, хотя данные в файле есть. Подробности — см.
     process_epg_source(title_to_output_id=...) ниже.
  5. Для оставшихся каналов обрезает программы по датам
     (DAYS_BEFORE/DAYS_AFTER вокруг текущего дня по Москве — сейчас
     3 дня: вчера/сегодня/завтра) — одно и то же окно для обоих
     источников.
  6. Удаляет из передач только icon (картинку конкретной
     передачи), а также логотип канала (<icon> внутри <channel> — свои
     логотипы и так подтягиваются из плейлиста). credits, rating,
     star-rating, country, date, episode-num, url сохраняются как есть.
  7. Обрезает длину <desc> до MAX_DESC_CHARS (сейчас 400 символов).
  8. Каналы без единой передачи в итоговом окне дат ОСТАЮТСЯ в выводе —
     просто отдельно считаются и показываются в статистике и в
     COVERAGE_FILE, чтобы было видно масштаб проблемы, без выбрасывания
     таких каналов.
  9. Оба источника пишутся в ОДИН итоговый epg_mix.xml.gz (сначала блок
     epg.one, затем добавочный блок iptvx.one — порядок тегов внутри
     <tv>...</tv> для XMLTV не важен, плееры сопоставляют по id).

Диагностика (epg_mix_coverage.txt) последовательно различает ДВЕ единицы
счёта, чтобы не путать:
  - "названия" — строки из вашего channels.txt (как в epg_lite_coverage.txt:
    "Найдено в epg.one: N");
  - "потоки" — физические теги <channel> в сыром фиде источника
    (channel_id/tvg-id). Один поток источника может покрывать несколько
    названий (дубли вида "канал" / "канал orig" под одним tvg-id), поэтому
    эти два числа могут не совпадать — и это нормально, просто про разное.
"""

import gzip
import os
import re
import shutil
import tempfile
import urllib.request
import xml.etree.ElementTree as ET

from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


# ============================================================
# CONFIGURATION
# ============================================================

EPG_URL = "http://epg.one/epg2.xml.gz"
IPTVX_EPG_URL = "https://iptvx.one/epg/epg.xml.gz"

PLAYLIST_URL_ENV = "PLAYLIST_URL"
MAX_PLAYLIST_SIZE = 50 * 1024 * 1024
RAW_PLAYLIST_FILE = "raw_playlist_lite.m3u"

REFERENCE_FILE = "channels.txt"

OUTPUT_FILE = "epg_mix.xml.gz"
RAW_FILE = "raw_epg_mix.xml.gz"
RAW_FILE_IPTVX = "raw_epg_mix_iptvx.xml.gz"
COVERAGE_FILE = "epg_mix_coverage.txt"

DAYS_BEFORE = 1
DAYS_AFTER = 1

# Обрезка длинных описаний. None — не обрезать.
MAX_DESC_CHARS = 400

# Подбор кандидатов из iptvx.one для пустых каналов (подсказки для MANUAL_ALIASES)
ENABLE_ALIAS_SUGGESTIONS = False

# Теги channel-level логотипа (не путать с tvg-id!) — свои логотипы и так
# подтягиваются из плейлиста, поэтому логотип из источников не нужен.
REMOVED_CHANNEL_TAGS = {
    "icon",
}

MOSCOW = ZoneInfo("Europe/Moscow")

DOWNLOAD_TIMEOUT = 90
GZIP_LEVEL = 6
BUFFER_SIZE = 1024 * 1024

REMOVED_PROGRAMME_TAGS = {
    "icon",
}

# Полный список тегов, которые вообще допускает формат XMLTV внутри
# <programme> (по спецификации). Нужен только для диагностики в
# epg_mix_coverage.txt — чтобы показать явно, каких тегов в реальных
# фидах попросту нет (0 раз, 0.00 МБ), а не молчать о них.
KNOWN_PROGRAMME_TAGS = [
    "title", "sub-title", "desc", "category", "credits", "date", "country",
    "episode-num", "rating", "star-rating", "icon", "url", "language",
    "orig-language", "length", "video", "audio", "previously-shown",
    "premiere", "last-chance", "new", "subtitles", "keyword", "review",
]

# Краткое описание каждого тега на русском — для коверидж-файла.
TAG_DESCRIPTIONS = {
    "title": "название передачи",
    "sub-title": "название эпизода/серии",
    "desc": "описание передачи",
    "category": "жанр/категория",
    "credits": "создатели (режиссёр, актёры...)",
    "date": "год выпуска",
    "country": "страна производства",
    "episode-num": "номер серии/эпизода",
    "rating": "возрастной рейтинг",
    "star-rating": "оценка/рейтинг (звёзды)",
    "icon": "картинка конкретно этой передачи",
    "url": "ссылка на доп. информацию",
    "language": "язык показа",
    "orig-language": "язык оригинала",
    "length": "длительность в доп. единицах",
    "video": "технические видео-параметры",
    "audio": "технические аудио-параметры",
    "previously-shown": "пометка \"повтор показа\"",
    "premiere": "пометка \"премьера\"",
    "last-chance": "пометка \"последний показ\"",
    "new": "пометка \"новый выпуск\"",
    "subtitles": "наличие субтитров",
    "keyword": "ключевые слова",
    "review": "рецензия/обзор",
}

# То же самое, но для тегов внутри <channel> (не <programme>!).
KNOWN_CHANNEL_TAGS = ["display-name", "icon", "url"]

CHANNEL_TAG_DESCRIPTIONS = {
    "display-name": "название канала",
    "icon": "логотип канала",
    "url": "ссылка на канал/сайт",
}


# ============================================================
# ПОДБОР ИМЁН КАНАЛОВ — общие утилиты для обоих источников
# ============================================================

QUALITY_RE = re.compile(
    r"\b(ultra\s+hd|full\s+hd|fhd|hdr|uhd|4k|hevc|h\.?265|h\.?264|hd|sd|orig)\b",
    re.IGNORECASE,
)
COUNTRY_CODES = (
    "RU|UA|UK|GB|US|DE|IL|TR|RO|PL|FR|CA|GE|AM|BY|LT|LV|RS|AZ|KZ|"
    "IT|ES|NL|BE|CH|AT|FI|SE|NO|DK|HU|CZ|BG|GR|HR|SI|SK|PT|IE|AU|NZ|"
    "IN|JP|KR|BR|AR|MX|MD"
)
COUNTRY_PREFIX_RE = re.compile(
    rf"^(?:{COUNTRY_CODES})\s*[-–—:]\s*",
    re.IGNORECASE,
)
COUNTRY_SUFFIX_RE = re.compile(
    rf"\s*[\[\(]?\s*(?:{COUNTRY_CODES})\s*[\]\)]?\s*$",
    re.IGNORECASE,
)

# Провайдерские приставки-бренды, которые ваш плейлист добавляет к
# названию канала, а iptvx.one — нет (например, в плейлисте канал
# называется "PG Insomnia HD", а у iptvx.one он же — просто
# "Insomnia HD"). Используется ТОЛЬКО для сопоставления с iptvx.one
# (см. build_iptvx_base_name_index) — на epg.one это никак не влияет,
# там названия с этими приставками не встречаются либо не мешают.
PROVIDER_PREFIXES = (
    "StrahTV",
    "Tviksel",
    "Red TV",
    "FRESH",
    "PG",
)
PROVIDER_PREFIX_RE = re.compile(
    r"^(?:" + "|".join(re.escape(prefix) for prefix in PROVIDER_PREFIXES) + r")\s+",
    re.IGNORECASE,
)


def strip_provider_prefix(value):
    return PROVIDER_PREFIX_RE.sub("", value or "", count=1).strip()


def normalize_name(value):
    value = (value or "").casefold().replace("ё", "е")
    value = re.sub(r"\+\s*(\d+)\b", r" plus \1 ", value)
    value = value.replace("+", " plus ")
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


def normalize_base_name(value):
    value = re.sub(
        r"\b(?:hd|fhd|uhd)\s+(?:50|60)\b",
        " ",
        value or "",
        flags=re.IGNORECASE,
    )
    return normalize_name(QUALITY_RE.sub(" ", value))


def strip_country_prefix(value):
    return COUNTRY_PREFIX_RE.sub("", value or "").strip()


def strip_country_suffix(value):
    return COUNTRY_SUFFIX_RE.sub("", value or "").strip()


def edge_country_codes(value):
    value = (value or "").strip()
    found = set()

    prefix = re.match(
        rf"^({COUNTRY_CODES})\s*[-–—:]\s*",
        value,
        re.IGNORECASE,
    )
    suffix = re.search(
        rf"\s*[\[\(]?\s*({COUNTRY_CODES})\s*[\]\)]?$",
        value,
        re.IGNORECASE,
    )

    if prefix:
        found.add(prefix.group(1).upper())
    if suffix:
        found.add(suffix.group(1).upper())

    return found


# В русскоязычных плейлистах/источниках "UHD" и "4K" обозначают одно и то
# же качество и используются непоследовательно (один и тот же канал может
# называться по-разному в плейлисте и в epg.one). Приводим их к одному
# маркеру, иначе такие каналы будут ошибочно сочтены разным качеством
# и отброшены как несовместимые. Используется ТОЛЬКО сопоставлением с
# epg.one (quality_markers/base_names_compatible) — у iptvx.one качество
# вообще не участвует в сравнении, см. base_names_compatible_iptvx.
QUALITY_EQUIVALENTS = {
    "uhd": "4k",
    "ultrahd": "4k",
}


def quality_markers(value):
    markers = set()

    for match in QUALITY_RE.finditer(value or ""):
        marker = match.group(1).casefold().replace(" ", "")
        markers.add(QUALITY_EQUIVALENTS.get(marker, marker))

    return markers


def base_names_compatible(source_name, reference_name):
    """Используется ТОЛЬКО для epg.one (основной источник) — логика не
    менялась: не объединяем явно разные маркеры качества или страны."""
    if quality_markers(source_name) != quality_markers(reference_name):
        return False

    source_countries = edge_country_codes(source_name)
    reference_countries = edge_country_codes(reference_name)

    if (
        source_countries
        and reference_countries
        and source_countries.isdisjoint(reference_countries)
    ):
        return False

    return True


def base_names_compatible_iptvx(source_name, reference_name):
    """Используется ТОЛЬКО для iptvx.one (дополнительный источник).
    Качество не учитываем вовсе (у iptvx.one и в плейлисте оно
    расставлено непоследовательно — один и тот же канал может быть
    "orig" в одном месте и "HD" в другом) — объединяем по совпадению
    базового названия и совместимости по стране."""
    source_countries = edge_country_codes(source_name)
    reference_countries = edge_country_codes(reference_name)

    if (
        source_countries
        and reference_countries
        and source_countries.isdisjoint(reference_countries)
    ):
        return False

    return True


# Ручные алиасы для iptvx.one. Используются для двух разных ситуаций
# (ключ и значение можно писать как угодно — с большой буквы, с
# суффиксом качества — при старте они автоматически приводятся к
# нормализованному базовому виду, см. MANUAL_ALIASES_NORMALIZED ниже):
#
#   1. Канал, который iptvx.one называет совершенно другим базовым
#      словом (не просто другой маркер качества/страны/провайдерской
#      приставки — для приставок есть отдельный общий механизм, см.
#      PROVIDER_PREFIXES выше): ключ — название ровно как в вашем
#      плейлисте, значение — название(я), под которым(и) канал известен
#      у iptvx.one.
#
#   2. Один и тот же физический канал прописан в вашем плейлисте ДВАЖДЫ
#      под РАЗНЫМИ tvg-id с разными суффиксами (например, из-за
#      переименования канала провайдером — "BCU Media HD" и
#      "BCU Media HD OLD"): ключ — вторая (дублирующая) запись, значение
#      — основная запись, под которой канал реально находится у
#      iptvx.one. Тогда программа дублируется на оба tvg-id.
#
# Пополняется вручную по мере обнаружения несовпадений/дублей в
# epg_mix_coverage.txt.

MANUAL_ALIASES = {
    "BCU Media HD OLD": {"BCU Media HD"},
    "ESPNU HD US": {"ESPN U HD"},
    "FilmUA Drama UA": {"Film.Ua Drama"},
}

def _normalized_manual_aliases(raw_aliases):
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
    return tag.rsplit("}", 1)[-1]


# ============================================================
# СОБСТВЕННЫЙ СПИСОК КАНАЛОВ: channels.txt
# (№ | CHANNEL | TVG-ID | GRP) — строится и обновляется этим же
# скриптом из вашего M3U-плейлиста.
# ============================================================

def find_m3u_title_separator(value):
    """Первая запятая вне кавычек атрибутов EXTINF."""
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
    """
    Разбирает #EXTINF-записи M3U: название, tvg-id, группа (group-title,
    либо предшествующий #EXTGRP).
    """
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

    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#EXTGRP:"):
            group = line.partition(":")[2].strip()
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
    """Текстовая таблица channels.txt: № | CHANNEL | TVG-ID | GRP."""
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
    """
    Создаёт channels.txt при первом запуске. При следующих запусках
    скачивает плейлист заново и перезаписывает файл только если состав
    каналов/tvg-id/групп реально изменился — иначе оставляет файл как есть
    (не плодим лишние изменения в git).
    """
    path = Path(REFERENCE_FILE)
    playlist_url = os.environ.get(PLAYLIST_URL_ENV, "").strip()

    if not playlist_url:
        if path.is_file():
            print(f"{PLAYLIST_URL_ENV} не задан — использую существующий {REFERENCE_FILE} без обновления.")
            return
        raise RuntimeError(
            f"{PLAYLIST_URL_ENV} не задан, а {REFERENCE_FILE} ещё не существует — "
            "для первого запуска нужен доступ к плейлисту."
        )

    try:
        download_playlist(playlist_url, RAW_PLAYLIST_FILE, MAX_PLAYLIST_SIZE)
        channels = parse_m3u_playlist(RAW_PLAYLIST_FILE)
    except Exception as exc:
        if path.is_file():
            print(f"Не удалось обновить {REFERENCE_FILE} из плейлиста ({exc}); использую прежний список.")
            return
        raise RuntimeError(f"Не удалось получить список каналов из плейлиста: {exc}") from exc
    finally:
        if os.path.exists(RAW_PLAYLIST_FILE):
            os.remove(RAW_PLAYLIST_FILE)

    updated_content = render_reference_channels(channels)
    previous_content = path.read_text(encoding="utf-8-sig") if path.exists() else None

    if previous_content == updated_content:
        print(f"Плейлист: {len(channels)} каналов; {REFERENCE_FILE} уже актуален, не перезаписан.")
        return

    temporary_path = path.with_name(path.name + ".pending")
    try:
        temporary_path.write_text(updated_content, encoding="utf-8")
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()

    print(f"Плейлист: {len(channels)} каналов; {REFERENCE_FILE} обновлён (были изменения).")


def load_reference_channels(path):
    """Читает channels.txt обратно: [{title, tvg_id, group}, ...]."""
    file_path = Path(path)

    if not file_path.is_file():
        raise RuntimeError(f"Не найден {path} — sync_reference_channels должен был его создать.")

    channels = []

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

            if len(columns) < 2 or not columns[1]:
                continue

            channels.append({
                "title": columns[1],
                "tvg_id": columns[2] if len(columns) > 2 else "",
                "group": columns[3] if len(columns) > 3 else "",
            })

    if not channels:
        raise RuntimeError(f"{path} не содержит ни одной строки с каналом.")

    return channels

def build_reference_index(channels):
    """Индекс для epg.one (основной источник).
    Если у канала в плейлисте задан нечисловой tvg-id (например, от
    iptvx.one), он НЕ добавляется в поиск по именам для epg.one —
    чтобы epg.one не перехватил канал с неправильной программой и
    отдал его напрямую в iptvx.one."""
    by_name = {}
    by_base_name = {}
    by_tvg_id = {}

    for channel in channels:
        title = channel["title"]
        tvg_id = (channel.get("tvg_id") or "").strip()

        if tvg_id:
            by_tvg_id.setdefault(tvg_id.casefold(), []).append(title)
            # У epg.one все ID строго числовые. Если tvg-id нечисловой,
            # значит канал привязан к другому источнику (iptvx.one) —
            # не ищем его в epg.one по названию.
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
    """Базовый индекс по названию ТОЛЬКО для iptvx.one (дополнительный
    источник): тот же принцип, что в build_reference_index(), но
    дополнительно регистрирует:
      - вариант БЕЗ провайдерской приставки бренда (PROVIDER_PREFIXES —
        PG, StrahTV, Tviksel, FRESH, Red TV), которой у iptvx.one в
        названии нет (например, "PG Insomnia HD" -> ключ ещё и под
        "insomnia");
      - ручные алиасы из MANUAL_ALIASES_NORMALIZED — для каналов,
        которые iptvx.one называет совсем иначе, и для дублей вида
        "канал OLD" -> "канал".
    Основной ключ (с приставкой, если она есть) тоже остаётся
    зарегистрированным — на случай, если для какого-то канала iptvx.one
    вдруг сохраняет её."""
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
    """
    epg.one (ОСНОВНОЙ источник) — логика ровно та же, что в epg_lite.py,
    без изменений. Возвращает множество названий из channels.txt,
    которым соответствует канал источника.

    Порядок проверки:
      1. tvg-id из channels.txt == id канала в epg.one (вы сами
         прописываете в плейлисте tvg-id именно от epg.one — самый
         надёжный способ, без эвристик).
      2. Точное совпадение нормализованного названия.
      3. Совпадение по базовому названию (без HD/FHD/UHD/4K) при
         совместимом качестве и стране (UHD и 4K считаются одним
         и тем же качеством, см. QUALITY_EQUIVALENTS).
    """
    if channel_id:
        tvg_matches = by_tvg_id.get(channel_id.strip().casefold())

        if tvg_matches:
            return set(tvg_matches)

    matched = set()

    for name in display_names:
        if not name:
            continue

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
    """
    iptvx.one (ДОПОЛНИТЕЛЬНЫЙ источник) — своя логика сопоставления:

      1. tvg-id из channels.txt == id канала в iptvx.one (у части
         каналов в плейлисте этот tvg-id случайно/намеренно совпадает
         именно с id iptvx.one — используется первым, без эвристик).
      2. Точное совпадение нормализованного названия.
      3. Совпадение по базовому названию БЕЗ учёта маркера качества
         (используется by_base_name_iptvx — с учётом отрезанных
         провайдерских приставок и ручных алиасов из
         MANUAL_ALIASES_NORMALIZED), только по совместимости стран.

    Шаги 2 и 3 выполняются ОБА всегда и объединяются — не
    останавливаемся после первого же точного совпадения: иначе, если
    среди записей канала в плейлисте есть ровно одна без суффикса
    качества, она "съедает" совпадение, а вариант с суффиксом качества
    (orig/HD/UHD и т.п.) под тем же каналом остаётся несопоставленным —
    это была реальная проблема в epg_trim.py.
    """
    if channel_id:
        tvg_matches = by_tvg_id.get(channel_id.strip().casefold())

        if tvg_matches:
            return set(tvg_matches)

    matched = set()

    for name in display_names:
        if not name:
            continue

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
# ПОИСК КАНДИДАТОВ ДЛЯ MANUAL_ALIASES В IPTVX.ONE
# ============================================================

STOP_WORDS_FOR_CANDIDATES = {
    "tv", "тв", "channel", "канал", "hd", "fhd", "uhd", "4k", "orig",
    "sd", "plus", "live", "sport", "sports", "спорт", "кино", "cinema",
    "movie", "movies", "music", "музыка", "news", "новости", "kids",
    "детский", "the", "and", "of", "in", "on", "for", "new",
    "ru", "ua", "us", "uk", "gb", "de", "it", "fr", "es", "tr", "pl", "by", "kz",
}


def extract_keywords(value):
    clean = strip_country_suffix(strip_country_prefix(strip_provider_prefix(value)))
    base = normalize_base_name(clean)
    words = {
        word for word in base.split()
        if len(word) >= 2 and word not in STOP_WORDS_FOR_CANDIDATES and not word.isdigit()
    }
    return words


def find_iptvx_candidates(unmatched_titles, iptvx_catalog, used_iptvx_ids, covered_ref_titles):
    """
    Для каждого непокрытого канала ищет в каталоге iptvx.one похожие
    варианты по ключевым словам, ИСКЛЮЧАЯ:
      - каналы без передач;
      - channel_id из iptvx.one, которые уже были использованы;
      - каналы, чьи названия совпадают с уже покрытыми каналами из
        вашего плейлиста (через epg.one или iptvx.one).
    """
    # Собираем нормализованные базовые имена всех уже покрытых каналов плейлиста
    covered_base_names = set()
    for t in covered_ref_titles:
        clean = strip_country_suffix(strip_country_prefix(t))
        base = normalize_base_name(clean)
        if base:
            covered_base_names.add(base)

    word_to_ids = defaultdict(set)
    for ch_id, info in iptvx_catalog.items():
        if info["programmes"] == 0 or ch_id in used_iptvx_ids:
            continue

        # Проверяем, не дублирует ли этот канал уже покрытый канал из epg.one
        already_covered = False
        for name in info["names"]:
            clean = strip_country_suffix(strip_country_prefix(name))
            base = normalize_base_name(clean)
            if base in covered_base_names:
                already_covered = True
                break
        if already_covered:
            continue

        for name in info["names"]:
            for kw in extract_keywords(name):
                word_to_ids[kw].add(ch_id)

    suggestions = []

    for title in unmatched_titles:
        ref_keywords = extract_keywords(title)
        if not ref_keywords:
            continue

        ref_countries = edge_country_codes(title)
        candidate_scores = defaultdict(int)

        for kw in ref_keywords:
            for ch_id in word_to_ids.get(kw, ()):
                candidate_scores[ch_id] += 1

        if not candidate_scores:
            continue

        valid_candidates = []
        for ch_id, score in candidate_scores.items():
            info = iptvx_catalog[ch_id]
            compatible_name = None
            for src_name in info["names"]:
                src_countries = edge_country_codes(src_name)
                if not (ref_countries and src_countries and ref_countries.isdisjoint(src_countries)):
                    compatible_name = src_name
                    break

            if compatible_name:
                ratio = score / len(ref_keywords)
                if ratio >= 0.5 or score >= 2:
                    valid_candidates.append((score, ratio, info["programmes"], ch_id, compatible_name))

        if valid_candidates:
            valid_candidates.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
            top = valid_candidates[:3]
            suggestions.append((title, top))

    return suggestions

# ============================================================
# DOWNLOAD EPG
# ============================================================

def download_file(url, destination):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; EPG-LITE-mix/1.0)"
        },
    )

    try:
        print(f"Скачивание: {url}")

        if os.path.exists(destination):
            os.remove(destination)

        with urllib.request.urlopen(
            request,
            timeout=DOWNLOAD_TIMEOUT,
        ) as response:

            with open(destination, "wb") as output:
                shutil.copyfileobj(
                    response,
                    output,
                    BUFFER_SIZE,
                )

        if not os.path.exists(destination):
            raise RuntimeError("Файл не был создан.")

        file_size = os.path.getsize(destination)

        if file_size < 100:
            raise RuntimeError(f"Слишком маленький файл: {file_size} байт.")

        with open(destination, "rb") as source:
            signature = source.read(2)

        if signature != b"\x1f\x8b":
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


# ============================================================
# XMLTV DATETIME
# ============================================================

XMLTV_DATETIME_PATTERN = re.compile(
    r"^\s*(\d{14})(?:\s*([+-])(\d{2}):?(\d{2}))?\s*$"
)


def parse_xmltv_datetime(value):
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

            source_tz = timezone(timedelta(minutes=offset_minutes))

            return parsed.replace(tzinfo=source_tz).astimezone(MOSCOW)

        return parsed.replace(tzinfo=MOSCOW)

    except (ValueError, OverflowError):
        return None


def get_programme_times(element):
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

    if stop is None:
        return None, None

    if stop <= start:
        return None, None

    return start, stop


def programme_is_in_window(start, stop, window_start, window_end):
    if start is None:
        return False

    if stop is None:
        return window_start <= start < window_end

    return start < window_end and stop > window_start


# ============================================================
# ОЧИСТКА ЭЛЕМЕНТА ПЕРЕДАЧИ
# ============================================================

def remove_unneeded_metadata(element):
    removed = 0

    for child in list(element):
        if local_name(child.tag) in REMOVED_PROGRAMME_TAGS:
            element.remove(child)
            removed += 1

    return removed


def remove_unneeded_channel_metadata(element):
    removed = 0

    for child in list(element):
        if local_name(child.tag) in REMOVED_CHANNEL_TAGS:
            element.remove(child)
            removed += 1

    return removed


def truncate_description(element, limit):
    if limit is None:
        return 0

    for child in element:
        if local_name(child.tag) == "desc":
            text = child.text or ""

            if len(text) > limit:
                child.text = text[:limit]
                return 1

            return 0

    return 0


def get_display_names(element):
    return [
        "".join(child.itertext()).strip()
        for child in element
        if local_name(child.tag) == "display-name"
    ]


# ============================================================
# ОБРАБОТКА ОДНОГО ИСТОЧНИКА (общая для epg.one и iptvx.one)
# ============================================================

def process_epg_source(
    source_path,
    output,
    match_titles_fn,
    title_filter,
    write_root_tag,
    shared_tally,
    window_start,
    window_end,
    title_to_output_id=None,
    collect_catalog=False,
):
    """
    Стримит один источник EPG (gzip XMLTV), отбирает <channel>/<programme>
    по match_titles_fn(channel_id, display_names) -> set(названий) и
    пишет отобранные элементы в уже открытый gzip-writer output.

    title_filter: если не None, совпавшее название засчитывается только
    если оно входит в этот набор — используется для второго источника
    (iptvx.one), чтобы не задваивать каналы, уже покрытые первым
    источником (epg.one).

    write_root_tag: True для первого (основного) источника — тогда
    функция сама пишет декларацию XML и открывающий корневой тег <tv ...>
    (атрибуты берутся из корня ЭТОГО источника) и возвращает закрывающий
    тег, который вызывающий код допишет в самом конце, после обработки
    ВСЕХ источников. Для второго источника передаётся False — повторно
    корневой тег не пишется, все его элементы попадают внутрь уже
    открытого корня первого источника.

    title_to_output_id: словарь "название из channels.txt -> tvg-id
    этого же названия из вашего плейлиста". Если передан, итоговый
    <channel id="..."> и <programme channel="..."> для совпавших
    названий переписываются на эти tvg-id — ВМЕСТО собственного id
    источника. Это нужно для второго (дополнительного) источника:
    если оставить его собственный id как есть, он не совпадёт с
    tvg-id, который реально прописан в вашем M3U-плейлисте, и
    некоторые строгие ТВ-плееры (сопоставляющие программу с каналом
    только по tvg-id == id) просто не покажут программу для такого
    канала — именно это и происходило. Для основного источника
    (epg.one) параметр не передаётся (остаётся None) — его id и так
    совпадает с tvg-id из плейлиста по построению (см.
    match_reference_titles, шаг 1), переписывать нечего. Если у
    совпавших названий вообще нет tvg-id в плейлисте, используется
    исходный id источника как раньше (резерв на случай сопоставления
    по имени на стороне плеера).

    shared_tally: общий (для всех источников) словарь аккумуляторов для
    диагностики СОСТАВА итогового файла (байты по тегам и т.п.) — это
    свойство итогового файла целиком, а не конкретного источника,
    поэтому он общий.

    Возвращает (stats, closing_tag) — stats это статистика именно этого
    источника (сколько каналов/передач найдено, отброшено и т.д.);
    closing_tag не None только если write_root_tag=True.
    """
    stats = {
        "xml_channels_seen": 0,
        "catalog": defaultdict(lambda: {"names": [], "programmes": 0}),
        "channels_kept": 0,
        "channels_dropped": 0,
        "total_programmes": 0,
        "kept_programmes": 0,
        "removed_by_window": 0,
        "removed_unmatched_channel": 0,
        "invalid_dates": 0,
        "removed_metadata": 0,
        "truncated_desc_count": 0,
        "removed_channel_logos": 0,
        "kept_channel_ids": set(),
        "matched_reference_titles": set(),
        "channel_id_to_titles": {},
        "channel_id_to_output_ids": {},
        "channels_with_kept_programme": set(),
    }

    root_element = None
    closing_tag = None
    depth = 0

    with gzip.open(source_path, "rb") as source:
        for event, element in ET.iterparse(source, events=("start", "end")):

            if event == "start":
                depth += 1

                if depth == 1:
                    root_element = element

                    if write_root_tag:
                        root_shell = ET.Element(root_element.tag, root_element.attrib)
                        serialized_root = ET.tostring(
                            root_shell,
                            encoding="utf-8",
                            short_empty_elements=False,
                        )
                        opening_tag, closing_part = serialized_root.rsplit(b"</", 1)
                        output.write(opening_tag)
                        closing_tag = b"</" + closing_part

                continue

            if depth == 2:

                tag = local_name(element.tag)
                keep_element = True

                if tag == "channel":

                    stats["xml_channels_seen"] += 1
                    channel_id = element.get("id", "").strip()
                    display_names = get_display_names(element)
                  
                    if collect_catalog and channel_id and display_names:
                        for dn in display_names:
                            if dn not in stats["catalog"][channel_id]["names"]:
                                stats["catalog"][channel_id]["names"].append(dn)

                    matched_titles = match_titles_fn(channel_id, display_names)

                    if title_filter is not None:
                        matched_titles = matched_titles & title_filter

                    if matched_titles and channel_id:
                        keep_element = True
                        stats["kept_channel_ids"].add(channel_id)
                        # Накапливаем, а не перезаписываем: источник
                        # иногда объявляет один и тот же channel_id
                        # несколько раз подряд.
                        stats["channel_id_to_titles"].setdefault(channel_id, set()).update(matched_titles)
                        stats["matched_reference_titles"].update(matched_titles)
                        stats["channels_kept"] += 1

                        # Какой id реально попадёт в итоговый файл для
                        # этого channel_id источника: если задан
                        # title_to_output_id, берём tvg-id из плейлиста
                        # для совпавших названий (может быть несколько
                        # РАЗНЫХ tvg-id у одного физического канала —
                        # тогда ниже будет записано несколько копий);
                        # если ни у одного совпавшего названия нет
                        # tvg-id (пусто) — используем id источника как
                        # раньше (резерв под сопоставление по имени).
                        if title_to_output_id is not None:
                            output_ids = {
                                title_to_output_id.get(matched_title)
                                for matched_title in matched_titles
                                if title_to_output_id.get(matched_title)
                            }
                        else:
                            output_ids = set()

                        if not output_ids:
                            output_ids = {channel_id}

                        stats["channel_id_to_output_ids"].setdefault(channel_id, set()).update(output_ids)

                        for child in element:
                            child_tag = local_name(child.tag)
                            child_bytes = len(ET.tostring(child, encoding="utf-8"))
                            shared_tally["raw_channel_tag_bytes"][child_tag]["count"] += 1
                            shared_tally["raw_channel_tag_bytes"][child_tag]["bytes"] += child_bytes

                        stats["removed_channel_logos"] += remove_unneeded_channel_metadata(element)

                        for child in element:
                            child_tag = local_name(child.tag)
                            child_bytes = len(ET.tostring(child, encoding="utf-8"))
                            shared_tally["final_channel_tag_bytes"][child_tag] += child_bytes
                            shared_tally["channel_children_bytes"] += child_bytes
                    else:
                        keep_element = False
                        stats["channels_dropped"] += 1

                elif tag == "programme":

                    stats["total_programmes"] += 1
                    channel_id = element.get("channel", "").strip()

                    start, stop = get_programme_times(element)
                    in_window = (
                        start is not None
                        and programme_is_in_window(start, stop, window_start, window_end)
                    )

                    if collect_catalog and in_window and channel_id in stats["catalog"]:
                        stats["catalog"][channel_id]["programmes"] += 1

                    if channel_id not in stats["kept_channel_ids"]:
                        keep_element = False
                        stats["removed_unmatched_channel"] += 1

                    else:
                        if start is None:
                            stats["invalid_dates"] += 1
                            keep_element = False
                        else:
                            keep_element = in_window
                            if not keep_element:
                                stats["removed_by_window"] += 1

                        if keep_element:
                            for child in element:
                                child_tag = local_name(child.tag)
                                child_bytes = len(ET.tostring(child, encoding="utf-8"))
                                shared_tally["raw_tag_bytes"][child_tag]["count"] += 1
                                shared_tally["raw_tag_bytes"][child_tag]["bytes"] += child_bytes

                            stats["removed_metadata"] += remove_unneeded_metadata(element)
                            stats["truncated_desc_count"] += truncate_description(
                                element, MAX_DESC_CHARS
                            )
                            stats["kept_programmes"] += 1
                            stats["channels_with_kept_programme"].add(channel_id)

                            for child in element:
                                child_tag = local_name(child.tag)
                                child_bytes = len(ET.tostring(child, encoding="utf-8"))
                                shared_tally["final_tag_bytes"][child_tag] += child_bytes
                                shared_tally["programme_children_bytes"] += child_bytes

                if keep_element:
                    # channel_id здесь — исходный id ИСТОЧНИКА (для
                    # <channel> это его собственный "id", для
                    # <programme> — его собственный "channel"); output_ids
                    # — на что он переписывается в итоговом файле (может
                    # быть несколько значений, если несколько разных
                    # tvg-id из плейлиста указывают на один и тот же
                    # физический канал источника — тогда пишем копию
                    # элемента под каждый).
                    output_ids = stats["channel_id_to_output_ids"].get(channel_id, {channel_id})

                    for output_id in sorted(output_ids):
                        if tag == "channel":
                            element.set("id", output_id)
                        elif tag == "programme":
                            element.set("channel", output_id)

                        serialized_element = ET.tostring(
                            element, encoding="utf-8", short_empty_elements=True,
                        )
                        if tag == "channel":
                            shared_tally["output_channel_bytes"] += len(serialized_element)
                        elif tag == "programme":
                            shared_tally["output_programme_bytes"] += len(serialized_element)
                        output.write(serialized_element)

                if root_element is not None:
                    root_element.remove(element)

                element.clear()

            depth -= 1

    return stats, closing_tag


# ============================================================
# ОСНОВНАЯ ОБРАБОТКА: СМЕШИВАНИЕ ДВУХ ИСТОЧНИКОВ
# ============================================================

def build_mix_epg(epgone_path, iptvx_path, output_path, reference_channels):

    reference_titles = [channel["title"] for channel in reference_channels]
    by_name, by_base_name, by_tvg_id = build_reference_index(reference_channels)
    by_base_name_iptvx = build_iptvx_base_name_index(reference_channels)

    # Нужен заранее (до обработки источника 2): переписывание id для
    # каналов от iptvx.one на tvg-id из плейлиста, см.
    # process_epg_source(title_to_output_id=...).
    title_to_tvg_id = {
        channel["title"]: (channel.get("tvg_id") or "").strip()
        for channel in reference_channels
    }

    today = datetime.now(MOSCOW).date()

    first_day = today - timedelta(days=DAYS_BEFORE)
    last_day = today + timedelta(days=DAYS_AFTER)

    window_start = datetime.combine(first_day, time.min, tzinfo=MOSCOW)
    window_end = datetime.combine(
        last_day + timedelta(days=1),
        time.min,
        tzinfo=MOSCOW,
    )

    total_window_days = DAYS_BEFORE + DAYS_AFTER + 1

    print()
    print("=" * 55)
    print("EPG-LITE mix: epg.one + iptvx.one (без пересечений)")
    print("=" * 55)
    print(f"Эталонных каналов ({REFERENCE_FILE}): {len(reference_titles)}")
    print(f"Из них с tvg-id: {len(by_tvg_id)}")
    print(f"Сегодня по Москве: {today}")
    print(f"Начало периода:    {first_day}")
    print(f"Конец периода:     {last_day}")
    print(f"Продолжительность: {total_window_days} календарных дня(дней)")
    print(f"Обрезка desc: {MAX_DESC_CHARS if MAX_DESC_CHARS else 'выключена'}")

    epgone_source_size = os.path.getsize(epgone_path)
    iptvx_source_size = os.path.getsize(iptvx_path)

    shared_tally = {
        "raw_tag_bytes": defaultdict(lambda: {"count": 0, "bytes": 0}),
        "final_tag_bytes": defaultdict(int),
        "raw_channel_tag_bytes": defaultdict(lambda: {"count": 0, "bytes": 0}),
        "final_channel_tag_bytes": defaultdict(int),
        "channel_children_bytes": 0,
        "programme_children_bytes": 0,
        "output_channel_bytes": 0,
        "output_programme_bytes": 0,
    }

    output_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(output_dir, exist_ok=True)

    fd, temporary_output = tempfile.mkstemp(
        prefix="epg_mix_",
        suffix=".xml.gz",
        dir=output_dir,
    )
    os.close(fd)

    try:
        with gzip.open(temporary_output, "wb", compresslevel=GZIP_LEVEL) as output:
            output.write(b'<?xml version="1.0" encoding="utf-8"?>\n')

            # --------------------------------------------------
            # ИСТОЧНИК 1 (основной): epg.one — логика сопоставления та
            # же, что в epg_lite.py, без изменений. title_to_output_id
            # не передаём — id и так совпадает с tvg-id из плейлиста
            # по построению (см. match_reference_titles, шаг 1).
            # --------------------------------------------------
            print()
            print(f"Источник 1 (основной): {EPG_URL}")

            stats_epgone, closing_tag = process_epg_source(
                epgone_path,
                output,
                match_titles_fn=lambda channel_id, display_names: match_reference_titles(
                    channel_id, display_names, by_name, by_base_name, by_tvg_id
                ),
                title_filter=None,
                write_root_tag=True,
                shared_tally=shared_tally,
                window_start=window_start,
                window_end=window_end,
            )

            # Названия, которые УЖЕ получили хотя бы одну передачу от
            # epg.one — только их не трогаем во втором источнике.
            titles_with_programme_epgone = {
                title
                for channel_id in stats_epgone["channels_with_kept_programme"]
                for title in stats_epgone["channel_id_to_titles"].get(channel_id, ())
            }
            remaining_titles = set(reference_titles) - titles_with_programme_epgone

            # --------------------------------------------------
            # ИСТОЧНИК 2 (дополнительный): iptvx.one — только для
            # каналов, не покрытых источником 1. title_to_output_id
            # передаём — итоговый id переписывается на tvg-id из
            # плейлиста (см. process_epg_source), иначе ТВ-плееры,
            # сопоставляющие строго по tvg-id == id, не покажут
            # программу для таких каналов.
            # --------------------------------------------------
            print(f"Источник 2 (дополнительный): {IPTVX_EPG_URL}")
            print(f"Каналов, не покрытых источником 1 (цель для источника 2): {len(remaining_titles)}")

            stats_iptvx, _ = process_epg_source(
                iptvx_path,
                output,
                match_titles_fn=lambda channel_id, display_names: match_reference_titles_iptvx(
                    channel_id, display_names, by_name, by_base_name_iptvx, by_tvg_id
                ),
                title_filter=remaining_titles,
                write_root_tag=False,
                shared_tally=shared_tally,
                window_start=window_start,
                window_end=window_end,
                title_to_output_id=title_to_tvg_id,
                collect_catalog=ENABLE_ALIAS_SUGGESTIONS,
            )


            if closing_tag is None:
                raise ValueError("Не найден корневой элемент XMLTV в источнике epg.one.")

            output.write(closing_tag)

        # ====================================================
        # ВАЛИДАЦИЯ
        # ====================================================

        print()
        print("Проверка итогового GZIP и XML...")

        checked_elements = 0

        with gzip.open(temporary_output, "rb") as check_file:
            for _, _ in ET.iterparse(check_file, events=("end",)):
                checked_elements += 1

        if checked_elements == 0:
            raise ValueError("Итоговый XML пуст.")

        total_channels_kept = stats_epgone["channels_kept"] + stats_iptvx["channels_kept"]
        total_programmes_kept = stats_epgone["kept_programmes"] + stats_iptvx["kept_programmes"]

        if total_channels_kept == 0:
            raise ValueError(
                f"Ни один канал источников не сопоставлен с {REFERENCE_FILE}. "
                "Возможно, изменился формат файла или источники недоступны."
            )

        if total_programmes_kept == 0:
            raise ValueError(
                "После фильтрации по каналам и датам не осталось ни одной "
                "передачи — проверьте окно дат и содержимое исходных EPG."
            )

        os.replace(temporary_output, output_path)

    except Exception:
        if os.path.exists(temporary_output):
            os.remove(temporary_output)
        raise

    # ========================================================
    # ПОКРЫТИЕ (СУММАРНО ПО ОБОИМ ИСТОЧНИКАМ) — две раздельные единицы
    # счёта: "названия" (строки из channels.txt) и "потоки" (теги
    # <channel> в сыром фиде источника). См. пояснение в начале файла.
    # ========================================================

    title_to_group = {
        channel["title"]: (channel.get("group") or "").strip() or "Без категории"
        for channel in reference_channels
    }
    title_to_number = {
        channel["title"]: number
        for number, channel in enumerate(reference_channels, start=1)
    }

    titles_with_programme_iptvx = {
        title
        for channel_id in stats_iptvx["channels_with_kept_programme"]
        for title in stats_iptvx["channel_id_to_titles"].get(channel_id, ())
    }
    titles_with_programme_total = titles_with_programme_epgone | titles_with_programme_iptvx

    # Названия, сопоставленные каждому источнику (независимо от того,
    # нашлась ли реально передача в окне дат) — это "Найдено в
    # источнике N" в стиле epg_lite_coverage.txt.
    matched_titles_epgone = stats_epgone["matched_reference_titles"]
    titles_without_programme_epgone = matched_titles_epgone - titles_with_programme_epgone
    unmatched_titles_epgone = set(reference_titles) - matched_titles_epgone

    matched_titles_iptvx = stats_iptvx["matched_reference_titles"]
    titles_without_programme_iptvx = matched_titles_iptvx - titles_with_programme_iptvx
    unmatched_titles_iptvx = remaining_titles - matched_titles_iptvx

    matched_any_source = matched_titles_epgone | matched_titles_iptvx
    unmatched_anywhere = sorted(
        set(reference_titles) - matched_any_source,
        key=lambda title: title_to_number.get(title, 0),
    )
    still_without_programme = sorted(
        set(reference_titles) - titles_with_programme_total,
        key=lambda title: title_to_number.get(title, 0),
    )
    covered_by_iptvx = sorted(
        titles_with_programme_iptvx,
        key=lambda title: title_to_number.get(title, 0),
    )
    alias_suggestions = (
        find_iptvx_candidates(
            still_without_programme,
            stats_iptvx["catalog"],
            stats_iptvx["kept_channel_ids"],
            titles_with_programme_total,
        )
        if ENABLE_ALIAS_SUGGESTIONS
        else []
    )
    coverage_ratio_total = (
        len(titles_with_programme_total) / len(reference_titles)
        if reference_titles
        else 0
    )
    coverage_ratio_epgone = (
        len(matched_titles_epgone) / len(reference_titles)
        if reference_titles
        else 0
    )
    coverage_ratio_iptvx = (
        len(matched_titles_iptvx) / len(remaining_titles)
        if remaining_titles
        else 0
    )

    # ========================================================
    # РАЗМЕРЫ ИТОГОВОГО ФАЙЛА
    # ========================================================

    output_compressed_size = os.path.getsize(output_path)

    with gzip.open(output_path, "rb") as output:
        output_uncompressed_size = sum(
            len(chunk)
            for chunk in iter(lambda: output.read(BUFFER_SIZE), b"")
        )

    # ========================================================
    # ЕДИНЫЙ ТЕКСТ СТАТИСТИКИ
    # ========================================================

    report_lines = [
        "=" * 55,
        "РЕЗУЛЬТАТ",
        "=" * 55,
        "",
        f"Сегодня по Москве: {today}",
        f"Окно дат: {first_day} — {last_day} "
        f"({total_window_days} календарных дня(дней), "
        f"DAYS_BEFORE={DAYS_BEFORE}, DAYS_AFTER={DAYS_AFTER})",
        f"Обрезка desc: {MAX_DESC_CHARS if MAX_DESC_CHARS else 'выключена'} символов",
        "",
        "ИСТОЧНИК 1 (основной): epg.one",
        f"  Названий из {REFERENCE_FILE} найдено: {len(matched_titles_epgone)} ({coverage_ratio_epgone:.1%})",
        f"    - с передачами в окне дат:          {len(titles_with_programme_epgone)}",
        f"    - без передач в окне дат:           {len(titles_without_programme_epgone)}",
        f"  Названий не найдено:                  {len(unmatched_titles_epgone)}",
        f"  Потоков (тегов <channel>) в источнике: {stats_epgone['xml_channels_seen']}",
        f"  Потоков перенесено:                   {stats_epgone['channels_kept']}",
        f"    из них с передачами:                {len(stats_epgone['channels_with_kept_programme'])}",
        f"  Потоков отброшено (не наши):          {stats_epgone['channels_dropped']}",
        f"  Передач в источнике:                  {stats_epgone['total_programmes']}",
        f"  Передач сохранено:                    {stats_epgone['kept_programmes']}",
        "",
        "ИСТОЧНИК 2 (дополнительный, только непокрытое источником 1): iptvx.one",
        f"  Нужно было покрыть названий:          {len(remaining_titles)}",
        f"  Названий найдено:                     {len(matched_titles_iptvx)} ({coverage_ratio_iptvx:.1%})",
        f"    - с передачами в окне дат:          {len(titles_with_programme_iptvx)}",
        f"    - без передач в окне дат:           {len(titles_without_programme_iptvx)}",
        f"  Названий не найдено:                  {len(unmatched_titles_iptvx)}",
        f"  Потоков (тегов <channel>) в источнике: {stats_iptvx['xml_channels_seen']}",
        f"  Потоков перенесено:                   {stats_iptvx['channels_kept']}",
        f"    из них с передачами:                {len(stats_iptvx['channels_with_kept_programme'])}",
        f"  Потоков отброшено (не наши/не нужны): {stats_iptvx['channels_dropped']}",
        f"  Передач в источнике:                  {stats_iptvx['total_programmes']}",
        f"  Передач сохранено:                    {stats_iptvx['kept_programmes']}",
        "",
        "ИТОГО ПО ОБОИМ ИСТОЧНИКАМ (названия из channels.txt)",
        f"  Эталонных названий:                   {len(reference_titles)}",
        f"  Покрыто передачами (всего):           {len(titles_with_programme_total)} ({coverage_ratio_total:.1%})",
        f"    из них источником 1:                {len(titles_with_programme_epgone)}",
        f"    добавил источник 2:                 {len(titles_with_programme_iptvx)}",
        f"  Не сопоставлено ни с одним источником: {len(unmatched_anywhere)}",
        f"  Сопоставлены, но без передач:          {len(still_without_programme)}",
        f"  Потоков в итоговом файле (суммарно):   {total_channels_kept}",
        f"  Передач в итоговом файле:              {total_programmes_kept}",
        "",
        "РАЗМЕРЫ",
        f"Источник epg.one (GZIP):   {epgone_source_size / 1024 / 1024:.2f} МБ",
        f"Источник iptvx.one (GZIP): {iptvx_source_size / 1024 / 1024:.2f} МБ",
        f"Итоговый GZIP:             {output_compressed_size / 1024 / 1024:.2f} МБ",
        f"Итоговый XML:              {output_uncompressed_size / 1024 / 1024:.2f} МБ",
        "",
        f"Готово: {output_path}",
        "=" * 55,
    ]

    print()
    for line in report_lines:
        print(line)

    # ========================================================
    # COVERAGE-ФАЙЛ
    # ========================================================

    coverage_path = os.path.join(output_dir or ".", COVERAGE_FILE)
    with open(coverage_path, "w", encoding="utf-8") as coverage_file:
        coverage_file.write(
            f"Источник 1 (основной): {EPG_URL}\n\n"
            f"Эталонных названий ({REFERENCE_FILE}): {len(reference_titles)}\n"
            f"Найдено в источнике 1:    {len(matched_titles_epgone)} ({coverage_ratio_epgone:.1%})\n"
            f"  - с передачами:         {len(titles_with_programme_epgone)}\n"
            f"  - без передач:         {len(titles_without_programme_epgone)}\n"
            f"Не найдено в источнике 1: {len(unmatched_titles_epgone)}\n\n"
            f"Источник 2 (дополнительный, только непокрытое источником 1): {IPTVX_EPG_URL}\n\n"
            f"Нужно было покрыть:       {len(remaining_titles)}\n"
            f"Найдено в источнике 2:    {len(matched_titles_iptvx)} ({coverage_ratio_iptvx:.1%})\n"
            f"  - с передачами:         {len(titles_with_programme_iptvx)}\n"
            f"  - без передач:         {len(titles_without_programme_iptvx)}\n"
            f"Не найдено в источнике 2: {len(unmatched_titles_iptvx)}\n\n"
            f"ИТОГО ПО ОБОИМ ИСТОЧНИКАМ\n"
            f"Эталонных названий:                {len(reference_titles)}\n"
            f"Покрыто передачами (всего):        {len(titles_with_programme_total)} ({coverage_ratio_total:.1%})\n"
            f"  из них источником 1 (epg.one):   {len(titles_with_programme_epgone)}\n"
            f"  добавил источник 2 (iptvx.one):  {len(titles_with_programme_iptvx)}\n"
            f"Не сопоставлено ни с одним:        {len(unmatched_anywhere)}\n"
            f"Всё ещё без передач (оба источника): {len(still_without_programme)}\n\n"
            f"КАНАЛЫ ИЗ {REFERENCE_FILE}, НЕ НАЙДЕННЫЕ НИ В ОДНОМ ИСТОЧНИКЕ ({len(unmatched_anywhere)}):\n"
        )
        for title in unmatched_anywhere:
            number = title_to_number.get(title, 0)
            tvg_id = title_to_tvg_id.get(title, '')
            group = title_to_group.get(title, '')
            coverage_file.write(f"  {number}. {title} ({tvg_id}, {group})\n")

        coverage_file.write(
            f"\nКАНАЛЫ БЕЗ ЕДИНОЙ ПЕРЕДАЧИ В ЭТОМ ОКНЕ ДАТ, ПОСЛЕ ОБОИХ ИСТОЧНИКОВ ({len(still_without_programme)}):\n"
        )
        for title in still_without_programme:
            number = title_to_number.get(title, 0)
            tvg_id = title_to_tvg_id.get(title, '')
            group = title_to_group.get(title, '')
            coverage_file.write(f"  {number}. {title} ({tvg_id}, {group})\n")

        coverage_file.write(
            f"\nКАНАЛЫ, ДОБАВЛЕННЫЕ ИСТОЧНИКОМ 2 (iptvx.one) — {len(covered_by_iptvx)}:\n"
        )
        for title in covered_by_iptvx:
            number = title_to_number.get(title, 0)
            tvg_id = title_to_tvg_id.get(title, '')
            group = title_to_group.get(title, '')
            coverage_file.write(f"  {number}. {title} ({tvg_id}, {group})\n")

        if ENABLE_ALIAS_SUGGESTIONS:
            coverage_file.write(
                f"\nПОДСКАЗКИ ДЛЯ MANUAL_ALIASES (похожие каналы с передачами в iptvx.one — {len(alias_suggestions)}):\n"
            )
            for title, candidates in alias_suggestions:
                number = title_to_number.get(title, 0)
                cand_str = "; ".join(
                    f'"{name}" (id: {ch_id}, передач: {prog_cnt})'
                    for _, _, prog_cnt, ch_id, name in candidates
                )
                coverage_file.write(f"  {number}. {title} -> {cand_str}\n")

        # Размер считаем по НЕтронутому содержимому тега (до удаления
        # icon и до обрезки desc) — чтобы было видно, сколько МБ
        # добавил бы каждый тег целиком, если бы его вообще не резали.
        # Цифры объединяют ОБА источника.
        raw_tag_bytes = shared_tally["raw_tag_bytes"]
        final_tag_bytes = shared_tally["final_tag_bytes"]
        raw_channel_tag_bytes = shared_tally["raw_channel_tag_bytes"]
        final_channel_tag_bytes = shared_tally["final_channel_tag_bytes"]

        total_tag_bytes = sum(
            stats["bytes"] for stats in raw_tag_bytes.values()
        ) or 1

        all_tag_names = sorted(
            set(KNOWN_PROGRAMME_TAGS) | set(raw_tag_bytes.keys())
        )

        coverage_file.write(
            "\n\nТЕГИ ПЕРЕДАЧ (оба источника вместе; в файле: да — остаётся как есть; "
            "truncated — остаётся, но обрезается до MAX_DESC_CHARS;\n"
            "нет — удаляется целиком (REMOVED_PROGRAMME_TAGS); 0 раз — тега нет ни "
            "в одном из источников в пределах окна дат и ваших каналов):\n"
        )
        coverage_file.write(
            f"{'тег':<16}{'статус':>10}{'раз':>8}{'было МБ':>13}{'в файле МБ':>13}{'% объёма':>10}"
            f"  описание\n"
        )
        for tag_name in sorted(
            all_tag_names,
            key=lambda name: raw_tag_bytes.get(name, {}).get("bytes", 0),
            reverse=True,
        ):
            stats = raw_tag_bytes.get(tag_name, {"count": 0, "bytes": 0})
            raw_mb = stats["bytes"] / 1024 / 1024
            final_mb = final_tag_bytes.get(tag_name, 0) / 1024 / 1024
            share = stats["bytes"] / total_tag_bytes if stats["bytes"] else 0.0
            description = TAG_DESCRIPTIONS.get(tag_name, "нестандартный тег")

            if tag_name == "desc" and MAX_DESC_CHARS is not None:
                in_output = "обрезан"
            elif tag_name in REMOVED_PROGRAMME_TAGS:
                in_output = "нет"
            else:
                in_output = "да"

            coverage_file.write(
                f"{tag_name:<16}{in_output:>10}{stats['count']:>8}"
                f"{raw_mb:>10.2f} МБ{final_mb:>10.2f} МБ{share:>10.1%}  ({description})\n"
            )

        # --------------------------------------------------
        # То же самое для тегов <channel> (оба источника вместе)
        # --------------------------------------------------

        total_channel_tag_bytes = sum(
            stats["bytes"] for stats in raw_channel_tag_bytes.values()
        ) or 1

        all_channel_tag_names = sorted(
            set(KNOWN_CHANNEL_TAGS) | set(raw_channel_tag_bytes.keys())
        )

        coverage_file.write(
            "\nТЕГИ КАНАЛОВ (оба источника вместе, для всех перенесённых "
            f"{total_channels_kept} каналов):\n"
        )
        coverage_file.write(
            f"{'тег':<16}{'статус':>10}{'раз':>8}{'было МБ':>13}{'в файле МБ':>13}{'% объёма':>10}"
            f"  описание\n"
        )
        for tag_name in sorted(
            all_channel_tag_names,
            key=lambda name: raw_channel_tag_bytes.get(name, {}).get("bytes", 0),
            reverse=True,
        ):
            stats = raw_channel_tag_bytes.get(tag_name, {"count": 0, "bytes": 0})
            raw_mb = stats["bytes"] / 1024 / 1024
            final_mb = final_channel_tag_bytes.get(tag_name, 0) / 1024 / 1024
            share = stats["bytes"] / total_channel_tag_bytes if stats["bytes"] else 0.0
            description = CHANNEL_TAG_DESCRIPTIONS.get(tag_name, "нестандартный тег")
            in_output = "нет" if tag_name in REMOVED_CHANNEL_TAGS else "да"

            coverage_file.write(
                f"{tag_name:<16}{in_output:>10}{stats['count']:>8}"
                f"{raw_mb:>10.2f} МБ{final_mb:>10.2f} МБ{share:>10.1%}  ({description})\n"
            )

        # --------------------------------------------------
        # ПОЛНЫЙ СОСТАВ ИТОГОВОГО ФАЙЛА (оба источника вместе)
        # --------------------------------------------------

        channel_children_bytes = shared_tally["channel_children_bytes"]
        programme_children_bytes = shared_tally["programme_children_bytes"]
        output_channel_bytes = shared_tally["output_channel_bytes"]
        output_programme_bytes = shared_tally["output_programme_bytes"]

        programme_structural_bytes = output_programme_bytes - programme_children_bytes
        channel_structural_bytes = output_channel_bytes - channel_children_bytes
        wrapper_bytes = (
            output_uncompressed_size - output_programme_bytes - output_channel_bytes
        )
        total_size = output_uncompressed_size or 1

        def pct(value):
            return value / total_size

        coverage_file.write(
            "\n\nСОСТАВ ИТОГОВОГО ФАЙЛА (из чего складываются "
            f"{output_uncompressed_size / 1024 / 1024:.2f} МБ несжатого XML):\n"
        )
        coverage_file.write(
            f"{'Итоговый XML, всего:':<45}"
            f"            {output_uncompressed_size / 1024 / 1024:>10.2f} МБ{pct(output_uncompressed_size):>9.1%}\n"
        )
        coverage_file.write(
            f"  Передачи (<programme>), всего:{'':<16}"
            f"         {output_programme_bytes / 1024 / 1024:>10.2f} МБ{pct(output_programme_bytes):>9.1%}\n"
        )
        coverage_file.write(
            f"    содержимое тегов (title/desc/category/rating):{'':<0}"
        )
        coverage_file.write(
            f"          {programme_children_bytes / 1024 / 1024:>7.2f} МБ{pct(programme_children_bytes):>9.1%}\n"
        )
        coverage_file.write(
            f"    структура (<programme>, атрибуты start/stop/channel):"
            f"   {programme_structural_bytes / 1024 / 1024:>7.2f} МБ{pct(programme_structural_bytes):>9.1%}\n"
        )
        coverage_file.write(
            f"  Каналы (<channel>), всего:{'':<20}"
            f"         {output_channel_bytes / 1024 / 1024:>10.2f} МБ{pct(output_channel_bytes):>9.1%}\n"
        )
        coverage_file.write(
            f"    содержимое тегов (display-name):{'':<17}"
            f"    {channel_children_bytes / 1024 / 1024:>10.2f} МБ{pct(channel_children_bytes):>9.1%}\n"
        )
        coverage_file.write(
            f"    структура (<channel>, атрибут id):{'':<15}"
            f"    {channel_structural_bytes / 1024 / 1024:>10.2f} МБ{pct(channel_structural_bytes):>9.1%}\n"
        )
        coverage_file.write(
            f"  Служебная обвязка (декларация XML, корневой <tv>...</tv>):"
            f"{wrapper_bytes / 1024 / 1024:>7.2f} МБ{pct(wrapper_bytes):>9.1%}\n"
        )

        coverage_file.write("\n\n")
        coverage_file.write("\n".join(report_lines))
        coverage_file.write("\n")


# ============================================================
# MAIN
# ============================================================

def main():
    sync_reference_channels()
    reference_channels = load_reference_channels(REFERENCE_FILE)

    print(f"Скачивание EPG (источник 1): {EPG_URL}")
    if not download_file(EPG_URL, RAW_FILE):
        raise RuntimeError(
            "Не удалось скачать или проверить основной источник EPG (epg.one). "
            "Итоговый файл не изменён."
        )

    print(f"Скачивание EPG (источник 2): {IPTVX_EPG_URL}")
    if not download_file(IPTVX_EPG_URL, RAW_FILE_IPTVX):
        raise RuntimeError(
            "Не удалось скачать или проверить дополнительный источник EPG (iptvx.one). "
            "Итоговый файл не изменён."
        )

    try:
        build_mix_epg(RAW_FILE, RAW_FILE_IPTVX, OUTPUT_FILE, reference_channels)
    finally:
        if os.path.exists(RAW_FILE):
            os.remove(RAW_FILE)
        if os.path.exists(RAW_FILE_IPTVX):
            os.remove(RAW_FILE_IPTVX)


if __name__ == "__main__":
    main()
