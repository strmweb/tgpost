import datetime
import email.utils
import html
import json
import os
import re
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}
DATE_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\s+(\d{2}:\d{2})\b")
KYIV_TZ = datetime.timezone(datetime.timedelta(hours=2))


def parse_dt(date_str: str, time_str: str) -> datetime.datetime | None:
    try:
        dt = datetime.datetime.strptime(f"{date_str} {time_str}", "%d.%m.%Y %H:%M")
        return dt.replace(tzinfo=KYIV_TZ)
    except Exception:
        return None


def extract_items(source_cfg: dict, limit: int = 15):
    page_url = source_cfg["url"]
    source_name = source_cfg.get("title") or urlparse(page_url).netloc

    resp = requests.get(page_url, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    items = []
    seen_links = set()
    base_path = urlparse(page_url).path.rstrip("/")

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith("#") or href.startswith("javascript:") or href.startswith("mailto:"):
            continue

        full_url = urljoin(page_url, href)
        parsed_full = urlparse(full_url)
        # Пропускаем саму страницу-раздел и внешние домены, если они не целевые
        if parsed_full.path.rstrip("/") == base_path:
            continue
        if full_url in seen_links:
            continue

        link_text = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        box = a.find_parent(["article", "li", "div"]) or a.parent
        raw_lines = [
            line.strip()
            for line in box.get_text("\n", strip=True).splitlines()
            if line.strip()
        ]
        filtered = [
            x for x in raw_lines
            if x.lower() != "clock"
            and not re.fullmatch(r"[\w\-]+\.(jpe?g|png|webp)", x, re.I)
        ]

        dt_obj = None
        for line in filtered:
            m = DATE_RE.search(line)
            if m:
                dt_obj = parse_dt(m.group(1), m.group(2))
                break

        candidates = [x for x in filtered if not DATE_RE.fullmatch(x) and len(x) > 15]
        title = re.sub(r"\s+", " ", candidates[0] if candidates else link_text).strip()
        if len(title) < 8:
            continue

        desc = re.sub(r"\s+", " ", candidates[1] if len(candidates) > 1 else "").strip()
        if desc == title:
            desc = ""

        seen_links.add(full_url)
        items.append({
            "source": source_name,
            "title": title,
            "link": full_url,
            "description": desc,
            "dt": dt_obj,
        })

        if len(items) >= limit:
            break

    return items


def build_combined_rss(items: list, existing_xml_path: str | None = None) -> str:
    if not items and existing_xml_path and os.path.exists(existing_xml_path):
        with open(existing_xml_path, "r", encoding="utf-8") as f:
            return f.read()

    # Сортируем от самых свежих к более старым (если дата распарсилась)
    def sort_key(it):
        dt = it["dt"]
        if dt is None:
            return (0, datetime.datetime.min.replace(tzinfo=datetime.timezone.utc))
        return (1, dt.astimezone(datetime.timezone.utc))

    sorted_items = sorted(items, key=sort_key, reverse=True)[:40]

    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")

    ET.SubElement(channel, "title").text = "Сводная RSS-лента"
    ET.SubElement(channel, "link").text = "https://strmweb.github.io/tgpost/all.xml"
    ET.SubElement(channel, "description").text = "Объединённая лента новостей из всех добавленных сайтов"
    ET.SubElement(channel, "lastBuildDate").text = email.utils.format_datetime(
        datetime.datetime.now(datetime.timezone.utc)
    )

    for it in sorted_items:
        el = ET.SubElement(channel, "item")
        formatted_title = f"[{it['source']}] {it['title']}" if it["source"] else it["title"]
        ET.SubElement(el, "title").text = formatted_title
        ET.SubElement(el, "link").text = it["link"]
        guid = ET.SubElement(el, "guid", isPermaLink="true")
        guid.text = it["link"]
        if it["description"]:
            ET.SubElement(el, "description").text = html.unescape(it["description"])
        if it["dt"]:
            ET.SubElement(el, "pubDate").text = email.utils.format_datetime(
                it["dt"].astimezone(datetime.timezone.utc)
            )

    ET.indent(rss, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="unicode")


def main():
    os.makedirs("docs", exist_ok=True)
    with open("feeds.json", "r", encoding="utf-8") as f:
        sources = json.load(f)

    all_items = []
    seen_global = set()

    for src in sources:
        try:
            items = extract_items(src)
            for it in items:
                if it["link"] not in seen_global:
                    seen_global.add(it["link"])
                    all_items.append(it)
            print(f"[OK] {src.get('url')}: {len(items)} items")
        except Exception as e:
            print(f"[WARN] {src.get('url')}: {e}")

    out_path = os.path.join("docs", "all.xml")
    xml_content = build_combined_rss(all_items, existing_xml_path=out_path)
    with open(out_path, "w", encoding="utf-8") as out:
        out.write(xml_content)
    print(f"[DONE] Wrote {out_path} ({len(all_items)} total items)")


if __name__ == "__main__":
    main()
