#!/usr/bin/env python3

"""
Помощник подбора MANUAL_ALIASES для epg_mix.py.
Читает channels.txt и epg_mix_coverage.txt, скачивает iptvx.one
и сохраняет подсказки по свободным каналам в alias_suggestions.txt.
"""

import gzip
import os
import re
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path


IPTVX_EPG_URL = "https://iptvx.one/epg/epg.xml.gz"
CHANNELS_FILE = "channels.txt"
COVERAGE_FILE = "epg_mix_coverage.txt"
OUTPUT_FILE = "alias_suggestions.txt"
RAW_EPG_FILE = "raw_iptvx_for_aliases.xml.gz"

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

STOP_WORDS = {
    "tv", "тв", "channel", "канал", "hd", "fhd", "uhd", "4k", "orig",
    "sd", "plus", "live", "sport", "sports", "спорт", "кино", "cinema",
    "movie", "movies", "music", "музыка", "news", "новости", "kids",
    "детский", "the", "and", "of", "in", "on", "for", "new",
    "ru", "ua", "us", "uk", "gb", "de", "it", "fr", "es", "tr", "pl", "by", "kz",
}


def strip_edges(value):
    val = PROVIDER_PREFIX_RE.sub("", value or "", count=1).strip()
    val = COUNTRY_PREFIX_RE.sub("", val).strip()
    return COUNTRY_SUFFIX_RE.sub("", val).strip()


def normalize_base(value):
    val = (value or "").casefold().replace("ё", "е")
    val = re.sub(r"\b(?:hd|fhd|uhd)\s+(?:50|60)\b", " ", val, flags=re.IGNORECASE)
    val = QUALITY_RE.sub(" ", val)
    val = re.sub(r"\+\s*(\d+)\b", r" plus \1 ", val).replace("+", " plus ")
    val = re.sub(r"[^\w]+", " ", val, flags=re.UNICODE)
    return re.sub(r"\s+", " ", val).strip()


def edge_countries(value):
    val = (value or "").strip()
    found = set()
    p = re.match(rf"^({COUNTRY_CODES})\s*[-–—:]\s*", val, re.IGNORECASE)
    s = re.search(rf"\s*[\[\(]?\s*({COUNTRY_CODES})\s*[\]\)]?$", val, re.IGNORECASE)
    if p:
        found.add(p.group(1).upper())
    if s:
        found.add(s.group(1).upper())
    return found


def extract_keywords(value):
    base = normalize_base(strip_edges(value))
    return {w for w in base.split() if len(w) >= 2 and w not in STOP_WORDS and not w.isdigit()}


def parse_coverage_and_channels():
    all_titles = []
    idx_title = 1
    for line in Path(CHANNELS_FILE).read_text(encoding="utf-8-sig").splitlines():
        if re.match(r"^\s*\d+\s*\|", line):
            cols = [c.strip() for c in line.split("|")]
            if len(cols) > 1 and cols[idx_title]:
                all_titles.append(cols[idx_title])

    empty_titles = []
    in_empty_section = False
    line_re = re.compile(r"^\s*(\d+)\.\s+(.+?)\s+\([^()]*\)\s*$")
    for line in Path(COVERAGE_FILE).read_text(encoding="utf-8").splitlines():
        if line.startswith("КАНАЛЫ БЕЗ ЕДИНОЙ ПЕРЕДАЧИ"):
            in_empty_section = True
            continue
        if in_empty_section:
            m = line_re.match(line)
            if m:
                empty_titles.append((int(m.group(1)), m.group(2)))
            elif line.strip():
                break

    covered_titles = set(all_titles) - {t for _, t in empty_titles}
    covered_bases = {normalize_base(strip_edges(t)) for t in covered_titles if normalize_base(strip_edges(t))}
    return empty_titles, covered_bases


def scan_iptvx(path):
    catalog = defaultdict(lambda: {"names": [], "programmes": 0})
    with gzip.open(path, "rb") as src:
        for _, elem in ET.iterparse(src, events=("end",)):
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "channel":
                cid = elem.get("id", "").strip()
                if cid:
                    for ch in elem:
                        if ch.tag.rsplit("}", 1)[-1] == "display-name":
                            name = "".join(ch.itertext()).strip()
                            if name and name not in catalog[cid]["names"]:
                                catalog[cid]["names"].append(name)
                elem.clear()
            elif tag == "programme":
                cid = elem.get("channel", "").strip()
                if cid in catalog:
                    catalog[cid]["programmes"] += 1
                elem.clear()
    return catalog


def main():
    empty_titles, covered_bases = parse_coverage_and_channels()
    print(f"Непокрытых каналов в отчёте: {len(empty_titles)}")

    req = urllib.request.Request(IPTVX_EPG_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=90) as resp, open(RAW_EPG_FILE, "wb") as out:
        out.write(resp.read())

    try:
        catalog = scan_iptvx(RAW_EPG_FILE)
    finally:
        if os.path.exists(RAW_EPG_FILE):
            os.remove(RAW_EPG_FILE)

    word_to_ids = defaultdict(set)
    for cid, info in catalog.items():
        if info["programmes"] == 0:
            continue
        if any(normalize_base(strip_edges(n)) in covered_bases for n in info["names"]):
            continue
        for n in info["names"]:
            for kw in extract_keywords(n):
                word_to_ids[kw].add(cid)

    lines = [f"ПОДСКАЗКИ ДЛЯ MANUAL_ALIASES (проверено пустых каналов: {len(empty_titles)}):\n"]
    found_count = 0

    for num, title in empty_titles:
        kws = extract_keywords(title)
        if not kws:
            continue
        ref_countries = edge_countries(title)
        scores = defaultdict(int)
        for kw in kws:
            for cid in word_to_ids.get(kw, ()):
                scores[cid] += 1

        candidates = []
        for cid, sc in scores.items():
            info = catalog[cid]
            compat_name = next(
                (n for n in info["names"]
                 if not (ref_countries and edge_countries(n) and ref_countries.isdisjoint(edge_countries(n)))),
                None,
            )
            if compat_name and (sc / len(kws) >= 0.5 or sc >= 2):
                candidates.append((sc, info["programmes"], cid, compat_name))

        if candidates:
            candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
            top_str = "; ".join(f'"{n}" (id: {cid}, передач: {p})' for _, p, cid, n in candidates[:3])
            lines.append(f"  {num}. {title} -> {top_str}")
            found_count += 1

    lines.insert(1, f"Найдено кандидатов: {found_count}\n")
    result_text = "\n".join(lines) + "\n"
    Path(OUTPUT_FILE).write_text(result_text, encoding="utf-8")
    print(result_text)


if __name__ == "__main__":
    main()
