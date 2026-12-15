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


def fetch_article_content(article_url: str) -> tuple[str, str | None]:
    """Возвращает (html_описание_с_текстом_и_фото, url_картинки)."""
    try:
        resp = requests.get(article_url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        # 1. Ищем картинку статьи
        img_url = None
        og_img = soup.find("meta", property="og:image")
        if og_img and og_img.get("content"):
            img_url = urljoin(article_url, og_img["content"].strip())

        container = soup.find("article") or soup.find("main") or soup

        if not img_url:
            for img in container.find_all("img", src=True):
                src = img["src"].strip()
                if src.startswith("data:") or any(bad in src.lower() for bad in ("logo", "icon", "svg", "avatar", "banner")):
                    continue
                img_url = urljoin(article_url, src)
                break

        # 2. Собираем абзацы текста статьи
        paragraphs = []
        for p in container.find_all("p"):
            txt = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
            if len(txt) < 35:
                continue
            if txt.lower().startswith(("читайте також", "читайте также", "підписуйтесь", "подписывайтесь", "джерело:", "источник:")):
                continue
            if txt not in paragraphs:
                paragraphs.append(txt)
            if len("\n".join(paragraphs)) > 1800:
                break

        parts = []
        if img_url:
            parts.append(f'<p><img src="{html.escape(img_url)}" alt="" /></p>')
        for p_txt in paragraphs[:8]:
            parts.append(f"<p>{html.escape(p_txt)}</p>")

        return "\n".join(parts), img_url
    except Exception:
        return "", None


def extract_items(source_cfg: dict, limit: int = 10):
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
        if parsed_full.path.rstrip("/") in ("", base_path):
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
        if len(title) < 12:
            continue

        desc_html, img_url = fetch_article_content(full_url)
        if not desc_html:
            fallback = re.sub(r"\s+", " ", candidates[1] if len(candidates) > 1 else "").strip()
            desc_html = f"<p>{html.escape(fallback)}</p>" if fallback and fallback != title else ""

        seen_links.add(full_url)
        items.append({
            "source": source_name,
            "title": title,
            "link": full_url,
            "description_html": desc_html,
            "image_url": img_url,
            "dt": dt_obj,
        })

        if len(items) >= limit:
            break

    return items


def build_combined_rss(items: list, existing_xml_path: str | None = None) -> str:
    if not items and existing_xml_path and os.path.exists(existing_xml_path):
        with open(existing_xml_path, "r", encoding="utf-8") as f:
            return f.read()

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
        if it["description_html"]:
            ET.SubElement(el, "description").text = it["description_html"]
        if it["image_url"]:
            ET.SubElement(el, "enclosure", url=it["image_url"], type="image/jpeg")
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
