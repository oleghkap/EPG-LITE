#!/usr/bin/env python3

"""
EPG Compare: автономный анализатор покрытия каналов по 3 источникам EPG.
Сравнивает каждый источник отдельно (по всему списку channels.txt), а также
просчитывает все 6 комбинаций порядка (основной + 2 дополнительных).
Результат сохраняет в epg_compare_report.txt.
"""

import gzip
import itertools
import os
import re
import shutil
import urllib.request
import xml.etree.ElementTree as ET

from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


# ============================================================
# 1. НАСТРОЙКИ И ИСТОЧНИКИ EPG
# ============================================================

SOURCES = [
    ("epg.one", "http://epg.one/epg2.xml.gz", "strict"),
    ("iptvx.one", "https://iptvx.one/epg/epg.xml.gz", "flexible"),
    ("tvteam", "http://epg.team/tvteam.xml.gz", "flexible"),
]

REFERENCE_FILE = "channels.txt"
REPORT_FILE = "epg_compare_report.txt"

DAYS_BEFORE = 1
DAYS_AFTER = 1

MOSCOW = ZoneInfo("Europe/Moscow")
DOWNLOAD_TIMEOUT = 90
BUFFER_SIZE = 1024 * 1024


# ============================================================
# 2. ПРАВИЛА ОЧИСТКИ И СОПОСТАВЛЕНИЯ КАНАЛОВ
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
COUNTRY_PREFIX_RE = re.compile(rf"^(?:{COUNTRY_CODES})\s*[-–—:]\s*", re.IGNORECASE)
COUNTRY_SUFFIX_RE = re.compile(rf"\s*[\[\(]?\s*(?:{COUNTRY_CODES})\s*[\]\)]?\s*$", re.IGNORECASE)

PROVIDER_PREFIXES = ("StrahTV", "Tviksel", "Red TV", "FRESH", "PG")
PROVIDER_PREFIX_RE = re.compile(
    r"^(?:" + "|".join(re.escape(p) for p in PROVIDER_PREFIXES) + r")\s+",
    re.IGNORECASE,
)
QUALITY_EQUIVALENTS = {"uhd": "4k", "ultrahd": "4k"}

MANUAL_ALIASES = {
    "BCU Media HD OLD": {"BCU Media HD"},
    "ESPNU HD US": {"ESPN U HD"},
    "FilmUA Drama UA": {"Film.Ua Drama"},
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


def strip_provider_prefix(value):
    return PROVIDER_PREFIX_RE.sub("", value or "", count=1).strip()


def normalize_name(value):
    value = (value or "").casefold().replace("ё", "е")
    value = re.sub(r"\+\s*(\d+)\b", r" plus \1 ", value)
    value = value.replace("+", " plus ")
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


SERVICE_BRACKETS_RE = re.compile(
    r"\(\s*(?:50|60|50\s*fps|60\s*fps|ориг|orig|резерв|тест|test|без\s+гарантии|hevc|h\.?265|4k|uhd|fhd|hd|sd)\s*\)",
    re.IGNORECASE,
)


def strip_service_brackets(value):
    return SERVICE_BRACKETS_RE.sub(" ", value or "")


def normalize_base_name(value):
    value = strip_service_brackets(value)
    value = re.sub(r"\b(?:hd|fhd|uhd)\s+(?:50|60)\b", " ", value, flags=re.IGNORECASE)
    return normalize_name(QUALITY_RE.sub(" ", value))


def strip_country_prefix(value):
    value = re.sub(r"^(?:РФ|РУС|УКР|БЕЛ|КАЗ)\s*[-–—:]\s*", "", value or "", flags=re.IGNORECASE)
    return COUNTRY_PREFIX_RE.sub("", value).strip()


def strip_country_suffix(value):
    return COUNTRY_SUFFIX_RE.sub("", value or "").strip()


def edge_country_codes(value):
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
    markers = set()
    for match in QUALITY_RE.finditer(value or ""):
        marker = match.group(1).casefold().replace(" ", "")
        markers.add(QUALITY_EQUIVALENTS.get(marker, marker))
    return markers


def compatible_strict(source_name, reference_name):
    if quality_markers(source_name) != quality_markers(reference_name):
        return False
    sc, rc = edge_country_codes(source_name), edge_country_codes(reference_name)
    return not (sc and rc and sc.isdisjoint(rc))


def compatible_flexible(source_name, reference_name):
    sc, rc = edge_country_codes(source_name), edge_country_codes(reference_name)
    return not (sc and rc and sc.isdisjoint(rc))


def _build_aliases():
    norm = {}
    for k, vals in MANUAL_ALIASES.items():
        nk = normalize_base_name(strip_country_suffix(strip_country_prefix(k)))
        nvals = {normalize_base_name(strip_country_suffix(strip_country_prefix(v))) for v in vals}
        norm.setdefault(nk, set()).update(nvals)
    return norm


MANUAL_ALIASES_NORM = _build_aliases()


def local_name(tag):
    return tag.rsplit("}", 1)[-1]
# ============================================================
# 3. ЗАГРУЗКА channels.txt И ИНДЕКСЫ ПОИСКА
# ============================================================

def load_reference_channels(path):
    file_path = Path(path)
    if not file_path.is_file():
        raise RuntimeError(f"Не найден {path}.")

    channels = []
    idx0, idx1, idx2, idx3 = 0, 1, 2, 3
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
                "num": int(columns[idx0]),

                "title": columns[idx1],
                "tvg_id": columns[idx2] if len(columns) > 2 else "",
                "group": columns[idx3] if len(columns) > 3 else "",
            })
    return channels


def build_indexes(channels):
    strict_name, strict_base, by_tvg_id = {}, {}, {}
    flex_name, flex_base = {}, {}

    for ch in channels:
        title = ch["title"]
        tvg_id = (ch.get("tvg_id") or "").strip()
        norm = normalize_name(title)
        countryless = strip_country_suffix(strip_country_prefix(title))
        base = normalize_base_name(countryless)

        if tvg_id:
            by_tvg_id.setdefault(tvg_id.casefold(), []).append(title)

        if norm:
            flex_name.setdefault(norm, []).append(title)
            if not tvg_id or tvg_id.isdigit():
                strict_name.setdefault(norm, []).append(title)

        if base:
            flex_base.setdefault(base, []).append(title)
            if not tvg_id or tvg_id.isdigit():
                strict_base.setdefault(base, []).append(title)

            wo_prov = strip_provider_prefix(countryless)
            if wo_prov != countryless:
                b_wo = normalize_base_name(wo_prov)
                if b_wo and b_wo != base:
                    flex_base.setdefault(b_wo, []).append(title)

            for alias_b in MANUAL_ALIASES_NORM.get(base, ()):
                flex_base.setdefault(alias_b, []).append(title)

    return {
        "by_tvg_id": by_tvg_id,
        "strict": (strict_name, strict_base),
        "flexible": (flex_name, flex_base),
    }


def match_channel(ch_id, names, indexes, mode):
    by_tvg_id = indexes["by_tvg_id"]
    if ch_id:
        m = by_tvg_id.get(ch_id.strip().casefold())
        if m:
            return set(m)

    by_name, by_base = indexes[mode]
    matched = set()
    for name in names:
        if name:
            n = normalize_name(name)
            if n in by_name:
                matched.update(by_name[n])

    if mode == "strict" and matched:
        return matched

    compat_fn = compatible_strict if mode == "strict" else compatible_flexible
    for name in names:
        if not name:
            continue
        base = normalize_base_name(strip_country_suffix(strip_country_prefix(name)))
        for cand in by_base.get(base, []):
            if compat_fn(name, cand):
                matched.add(cand)
    return matched


# ============================================================
# 4. СКАЧИВАНИЕ И СКАНИРОВАНИЕ ОДНОГО ИСТОЧНИКА EPG
# ============================================================

XMLTV_DT_RE = re.compile(r"^\s*(\d{14})(?:\s*([+-])(\d{2}):?(\d{2}))?\s*$")


def parse_dt(value):
    if not value:
        return None
    m = XMLTV_DT_RE.fullmatch(value)
    if not m:
        return None
    try:
        dt = datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
        if m.group(2):
            h, mins = int(m.group(3)), int(m.group(4))
            if h > 23 or mins > 59:
                return None
            off = h * 60 + mins
            if m.group(2) == "-":
                off = -off
            return dt.replace(tzinfo=timezone(timedelta(minutes=off))).astimezone(MOSCOW)
        return dt.replace(tzinfo=MOSCOW)
    except (ValueError, OverflowError):
        return None


def in_window(elem, w_start, w_end):
    start = parse_dt(elem.get("start"))
    if start is None:
        return False
    stop_val = elem.get("stop")
    if stop_val is None:
        return w_start <= start < w_end
    stop = parse_dt(stop_val)
    if stop is None or stop <= start:
        return False
    return start < w_end and stop > w_start


def download_source(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (EPG-Compare/1.0)"})
    if os.path.exists(dest):
        os.remove(dest)
    with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out, BUFFER_SIZE)
    return os.path.getsize(dest)


def analyze_source(name, url, mode, indexes, w_start, w_end):
    tmp_file = f"raw_cmp_{name.replace('.', '_')}.xml.gz"
    print(f"Скачивание и анализ: {name} ({url})...")
    try:
        gzip_size = download_source(url, tmp_file)
        xml_channels = 0
        xml_programmes = 0
        matched_xml_ids = set()
        xml_ids_with_prog = set()
        id_to_titles = {}
        title_to_src_ids = {}

        root = None
        depth = 0
        with gzip.open(tmp_file, "rb") as src:
            for event, elem in ET.iterparse(src, events=("start", "end")):
                if event == "start":
                    depth += 1
                    if depth == 1:
                        root = elem
                    continue
                if depth == 2:
                    tag = local_name(elem.tag)
                    if tag == "channel":
                        xml_channels += 1
                        cid = elem.get("id", "").strip()
                        dnames = [
                            "".join(c.itertext()).strip()
                            for c in elem
                            if local_name(c.tag) == "display-name"
                        ]
                        titles = match_channel(cid, dnames, indexes, mode)
                        if titles and cid:
                            matched_xml_ids.add(cid)
                            id_to_titles[cid] = titles
                            for t in titles:
                                title_to_src_ids.setdefault(t, set()).add(cid)
                    elif tag == "programme":
                        xml_programmes += 1
                        cid = elem.get("channel", "").strip()
                        if cid in matched_xml_ids and in_window(elem, w_start, w_end):
                            xml_ids_with_prog.add(cid)
                    if root is not None:
                        root.remove(elem)
                    elem.clear()
                depth -= 1

        matched_titles = set(title_to_src_ids.keys())
        covered_titles = {
            t for cid in xml_ids_with_prog for t in id_to_titles.get(cid, ())
        }
        return {
            "name": name,
            "url": url,
            "gzip_mb": gzip_size / 1024 / 1024,
            "xml_channels": xml_channels,
            "xml_programmes": xml_programmes,
            "matched_xml_ids": len(matched_xml_ids),
            "kept_xml_ids": len(xml_ids_with_prog),
            "matched_titles": matched_titles,
            "covered_titles": covered_titles,
            "title_to_src_ids": title_to_src_ids,
        }
    finally:
        if os.path.exists(tmp_file):
            os.remove(tmp_file)
# ============================================================
# 5. ФОРМИРОВАНИЕ ОТЧЁТА И ПРОСЧЁТ ВСЕХ 6 КОМБИНАЦИЙ
# ============================================================

def main():
    channels = load_reference_channels(REFERENCE_FILE)
    indexes = build_indexes(channels)
    all_titles = [ch["title"] for ch in channels]
    all_set = set(all_titles)
    total_ref = len(all_titles) or 1

    ch_info = {
        ch["title"]: (ch["num"], (ch.get("tvg_id") or "").strip(), (ch.get("group") or "").strip())
        for ch in channels
    }

    today = datetime.now(MOSCOW).date()
    first_day = today - timedelta(days=DAYS_BEFORE)
    last_day = today + timedelta(days=DAYS_AFTER)
    w_start = datetime.combine(first_day, time.min, tzinfo=MOSCOW)
    w_end = datetime.combine(last_day + timedelta(days=1), time.min, tzinfo=MOSCOW)

    results = {}
    for name, url, mode in SOURCES:
        results[name] = analyze_source(name, url, mode, indexes, w_start, w_end)

    lines = [
        "=" * 68,
        "СРАВНИТЕЛЬНЫЙ ОТЧЁТ ПО ИСТОЧНИКАМ EPG",
        "=" * 68,
        f"Дата: {today} (МСК) | Окно: {first_day} — {last_day} | Каналов в {REFERENCE_FILE}: {len(all_titles)}",
        "",
        "=" * 68,
        "1. ИНДИВИДУАЛЬНЫЙ ОХВАТ КАЖДОГО ИСТОЧНИКА (по всем каналам плейлиста)",
        "=" * 68,
        "",
    ]

    for name, _, _ in SOURCES:
        r = results[name]
        matched = r["matched_titles"]
        covered = r["covered_titles"]
        no_prog = sorted(matched - covered, key=lambda t: ch_info[t][0])
        unmatched = sorted(all_set - matched, key=lambda t: ch_info[t][0])

        lines.extend([
            f"ИСТОЧНИК: {name} ({r['url']})",
            f"  Размер GZIP:                          {r['gzip_mb']:.2f} МБ",
            f"  Всего карточек <channel> в XML:       {r['xml_channels']}",
            f"  Всего передач <programme> в XML:      {r['xml_programmes']}",
            f"  Сопоставлено каналов плейлиста:       {len(matched)} из {len(all_titles)} ({len(matched) / total_ref:.1%})",
            f"    - с передачами в окне дат:          {len(covered)} ({len(covered) / total_ref:.1%})",
            f"    - без передач в окне дат:           {len(no_prog)}",
            f"  Не найдено в источнике:               {len(unmatched)}",
            f"  Уникальных <channel> XML с программой:{r['kept_xml_ids']} (из {r['matched_xml_ids']} совпавших)",
            "",
        ])

    # Все 6 комбинаций порядка (основной + доп. 1 + доп. 2)
    lines.extend([
        "=" * 68,
        "2. ВСЕ 6 ВАРИАНТОВ СВЯЗОК (основной -> доп. 1 -> доп. 2)",
        "=" * 68,
        "",
    ])

    source_names = [s[0] for s in SOURCES]
    for perm in itertools.permutations(source_names):
        s1, s2, s3 = perm
        c1 = results[s1]["covered_titles"]
        c2 = results[s2]["covered_titles"] - c1
        c3 = results[s3]["covered_titles"] - c1 - c2
        pair_total = len(c1) + len(c2)
        all_three = pair_total + len(c3)

        lines.extend([
            f"СВЯЗКА: {s1} (основной) + {s2} + {s3}",
            f"  1) {s1:<12} закрывает: {len(c1):>4} ({len(c1) / total_ref:.1%})",
            f"  2) {s2:<12} добавляет: +{len(c2):<4} -> итого пара: {pair_total:>4} ({pair_total / total_ref:.1%})",
            f"  3) {s3:<12} добавляет: +{len(c3):<4} -> итого трио: {all_three:>4} ({all_three / total_ref:.1%})",
            "",
        ])

    # Детальные списки по каждому источнику (с ID из первоисточника)
    lines.extend([
        "=" * 68,
        "3. ДЕТАЛИЗАЦИЯ ПО КАЖДОМУ ИСТОЧНИКУ (без передач / не найдены)",
        "=" * 68,
        "",
    ])

    for name, _, _ in SOURCES:
        r = results[name]
        matched = r["matched_titles"]
        covered = r["covered_titles"]
        src_ids_map = r["title_to_src_ids"]
        no_prog = sorted(matched - covered, key=lambda t: ch_info[t][0])
        unmatched = sorted(all_set - matched, key=lambda t: ch_info[t][0])

        lines.append(f"--- {name}: СОПОСТАВЛЕНЫ, НО БЕЗ ПЕРЕДАЧ ({len(no_prog)}) ---")
        for t in no_prog:
            num, m3u_id, grp = ch_info[t]
            src_ids = ", ".join(sorted(src_ids_map.get(t, ())))
            lines.append(f"  {num}. {t} [id в {name}: {src_ids} | плейлист: {m3u_id}, {grp}]")
        lines.append("")

        lines.append(f"--- {name}: НЕ НАЙДЕНЫ В ИСТОЧНИКЕ ({len(unmatched)}) ---")
        for t in unmatched:
            num, m3u_id, grp = ch_info[t]
            lines.append(f"  {num}. {t} (плейлист: {m3u_id}, {grp})")
        lines.append("")

    report_text = "\n".join(lines) + "\n"
    Path(REPORT_FILE).write_text(report_text, encoding="utf-8")

    # Выводим краткую сводку (разделы 1 и 2) в лог Actions
    for line in lines:
        if line.startswith("3. ДЕТАЛИЗАЦИЯ"):
            break
        print(line)
    print(f"Полный отчёт сохранён в: {REPORT_FILE}")


if __name__ == "__main__":
    main()
