import datetime
import email.utils
import html
import json
import os
import re
from urllib.parse import urljoin
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}
DATE_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\s+(\d{2}:\d{2})\b")


def to_rfc2822(date_str: str, time_str: str) -> str:
    try:
        dt = datetime.datetime.strptime(f"{date_str} {time_str}", "%d.%m.%Y %H:%M")
        tz = datetime.timezone(datetime.timedelta(hours=2))
        return email.utils.format_datetime(dt.replace(tzinfo=tz))
    except Exception:
        return email.utils.format_datetime(datetime.datetime.now(datetime.timezone.utc))


def extract_items(page_url: str, limit: int = 20):
    resp = requests.get(page_url, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    items = []
    seen_links = set()

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if "/news/" not in href or href.rstrip("/").endswith("/nadzvicaini-podiyi"):
            continue

        full_url = urljoin(page_url, href)
        if full_url in seen_links:
            continue

        card = a.find_parent(["article", "li", "div"]) or a.parent
        raw_lines = [
            line.strip()
            for line in card.get_text("\n", strip=True).splitlines()
            if line.strip()
        ]
        filtered = [
            x for x in raw_lines
            if x.lower() != "clock"
            and not re.fullmatch(r"[\w\-]+\.(jpe?g|png|webp)", x, re.I)
        ]

        date_match = next((DATE_RE.search(x) for x in filtered if DATE_RE.search(x)), None)
        text_candidates = [x for x in filtered if not DATE_RE.fullmatch(x) and len(x) > 15]

        title = re.sub(r"\s+", " ", text_candidates[0] if text_candidates else a.get_text(" ", strip=True)).strip()
        if len(title) < 8:
            continue

        desc = re.sub(r"\s+", " ", text_candidates[1] if len(text_candidates) > 1 else "").strip()
        if desc == title:
            desc = ""

        seen_links.add(full_url)
        items.append({
            "title": title,
            "link": full_url,
            "description": desc,
            "pubDate": to_rfc2822(date_match.group(1), date_match.group(2)) if date_match else None,
        })

        if len(items) >= limit:
            break

    return items


def build_rss_xml(feed_cfg: dict, items: list, existing_xml_path: str | None = None) -> str:
    if not items and existing_xml_path and os.path.exists(existing_xml_path):
        with open(existing_xml_path, "r", encoding="utf-8") as f:
            return f.read()

    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")

    ET.SubElement(channel, "title").text = feed_cfg["title"]
    ET.SubElement(channel, "link").text = feed_cfg["url"]
    ET.SubElement(channel, "description").text = feed_cfg.get("description") or feed_cfg["title"]
    ET.SubElement(channel, "lastBuildDate").text = email.utils.format_datetime(
        datetime.datetime.now(datetime.timezone.utc)
    )

    for item in items:
        el = ET.SubElement(channel, "item")
        ET.SubElement(el, "title").text = item["title"]
        ET.SubElement(el, "link").text = item["link"]
        guid = ET.SubElement(el, "guid", isPermaLink="true")
        guid.text = item["link"]
        if item["description"]:
            ET.SubElement(el, "description").text = html.unescape(item["description"])
        if item["pubDate"]:
            ET.SubElement(el, "pubDate").text = item["pubDate"]

    ET.indent(rss, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="unicode")


def main():
    os.makedirs("docs", exist_ok=True)
    with open("feeds.json", "r", encoding="utf-8") as f:
        feeds = json.load(f)

    for cfg in feeds:
        out_path = os.path.join("docs", f"{cfg['slug']}.xml")
        try:
            items = extract_items(cfg["url"])
        except Exception as e:
            print(f"[WARN] {cfg['url']}: {e}")
            items = []

        xml_content = build_rss_xml(cfg, items, existing_xml_path=out_path)
        with open(out_path, "w", encoding="utf-8") as out:
            out.write(xml_content)


if __name__ == "__main__":
    main()
