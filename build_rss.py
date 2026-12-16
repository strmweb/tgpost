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
TIME_ONLY_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
ARTICLE_PATH_RE = re.compile(r"/(?:news|publications|articles|columns)/\d{4}/\d{2}/\d{2}/[^/?#]+/?$", re.I)
KYIV_TZ = datetime.timezone(datetime.timedelta(hours=2))

RETENTION_HOURS = 24
MAX_ITEMS_PER_SOURCE = 15
MAX_TOTAL_ITEMS = 300


def parse_dt(date_str: str, time_str: str) -> datetime.datetime | None:
    try:
        dt = datetime.datetime.strptime(f"{date_str} {time_str}", "%d.%m.%Y %H:%M")
        return dt.replace(tzinfo=KYIV_TZ)
    except Exception:
        return None


def parse_today_time(time_str: str) -> datetime.datetime | None:
    try:
        now_kyiv = datetime.datetime.now(KYIV_TZ)
        hh, mm = map(int, time_str.split(":"))
        dt = now_kyiv.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt > now_kyiv + datetime.timedelta(minutes=5):
            dt -= datetime.timedelta(days=1)
        return dt
    except Exception:
        return None


def is_junk_text(text: str) -> bool:
    low = text.lower().strip()
    junk_starts = (
        "ваша підписка",
        "ваша подписка",
        "оформіть підписку",
        "оформите подписку",
        "використання матеріалів",
        "использование материалов",
        "будь-яке копіювання",
        "любое копирование",
        "читайте також",
        "читайте также",
        "підписуйтесь",
        "подписывайтесь",
        "джерело:",
        "источник:",
    )
    return any(low.startswith(prefix) for prefix in junk_starts)


def load_existing_items(xml_path: str, cutoff_utc: datetime.datetime) -> dict[str, dict]:
    """Загружает из текущего all.xml записи не старше 24 часов."""
    kept: dict[str, dict] = {}
    if not xml_path or not os.path.exists(xml_path):
        return kept

    try:
        tree = ET.parse(xml_path)
        root = tree.getroot()
        for item_el in root.findall("./channel/item"):
            link = (item_el.findtext("link") or "").strip()
            title = (item_el.findtext("title") or "").strip()
            desc_html = item_el.findtext("description") or ""
            pub_date_raw = (item_el.findtext("pubDate") or "").strip()

            enclosure_el = item_el.find("enclosure")
            img_url = enclosure_el.get("url") if enclosure_el is not None else None

            if not link or not title:
                continue

            dt_utc = None
            if pub_date_raw:
                try:
                    dt_parsed = email.utils.parsedate_to_datetime(pub_date_raw)
                    if dt_parsed.tzinfo is None:
                        dt_parsed = dt_parsed.replace(tzinfo=datetime.timezone.utc)
                    dt_utc = dt_parsed.astimezone(datetime.timezone.utc)
                except Exception:
                    dt_utc = None

            # Если дата есть и она старше суток — отбрасываем
            if dt_utc is not None and dt_utc < cutoff_utc:
                continue

            # Если даты не было, ставим время чуть старше текущего запуска, чтобы запись дожила сутки
            if dt_utc is None:
                dt_utc = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=12)

            kept[link] = {
                "full_title": title,
                "link": link,
                "description_html": desc_html,
                "image_url": img_url,
                "dt": dt_utc,
            }
    except Exception as e:
        print(f"[WARN] Failed to read existing XML: {e}")

    return kept


def fetch_article_content(article_url: str) -> tuple[str, str | None]:
    try:
        resp = requests.get(article_url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        img_url = None
        og_img = soup.find("meta", property="og:image")
        if og_img and og_img.get("content"):
            img_url = urljoin(article_url, og_img["content"].strip())

        container = soup.find("article") or soup.find("main") or soup

        if not img_url:
            for img in container.find_all("img", src=True):
                src = img["src"].strip()
                if src.startswith("data:") or any(
                    bad in src.lower() for bad in ("logo", "icon", "svg", "avatar", "banner", "ad", "promo")
                ):
                    continue
                img_url = urljoin(article_url, src)
                break

        paragraphs = []
        for p in container.find_all("p"):
            txt = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
            if len(txt) < 35 or is_junk_text(txt):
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


def looks_like_news_link(a_tag, full_url: str, base_netloc: str, base_path: str) -> bool:
    parsed = urlparse(full_url)
    if parsed.netloc and base_netloc and parsed.netloc.lstrip("www.") != base_netloc.lstrip("www."):
        return False

    path = parsed.path.rstrip("/")
    if not path or path == base_path:
        return False

    if a_tag.find_parent(["header", "nav", "footer"]):
        return False

    if ARTICLE_PATH_RE.search(parsed.path):
        return True

    segments = [s for s in path.split("/") if s]
    if len(segments) >= 2 and len(segments[-1]) >= 12:
        return True

    return False


def extract_items(source_cfg: dict, known_links: set[str], limit: int = MAX_ITEMS_PER_SOURCE):
    page_url = source_cfg["url"]
    source_name = source_cfg.get("title") or urlparse(page_url).netloc

    resp = requests.get(page_url, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    items = []
    seen_links = set()
    parsed_base = urlparse(page_url)
    base_netloc = parsed_base.netloc
    base_path = parsed_base.path.rstrip("/")
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith("#") or href.startswith("javascript:") or href.startswith("mailto:"):
            continue

        full_url = urljoin(page_url, href)
        if full_url in seen_links:
            continue
        if not looks_like_news_link(a, full_url, base_netloc, base_path):
            continue

        # Если новость уже сохранена в архиве за последние 24 часа — пропускаем повторный скачивающий запрос
        if full_url in known_links:
            seen_links.add(full_url)
            continue

        link_text = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        if len(link_text) < 15 or is_junk_text(link_text):
            continue

        box = a.find_parent(["article", "li", "div"]) or a.parent
        box_text = box.get_text(" ", strip=True) if box else ""

        dt_obj = None
        m_dt = DATE_RE.search(box_text)
        if m_dt:
            dt_obj = parse_dt(m_dt.group(1), m_dt.group(2))
        else:
            m_tm = TIME_ONLY_RE.search(box_text)
            if m_tm:
                dt_obj = parse_today_time(f"{int(m_tm.group(1)):02d}:{m_tm.group(2)}")

        if dt_obj is None:
            dt_obj = now_utc

        title = re.sub(r"^\s*([01]?\d|2[0-3]):[0-5]\d\s+", "", link_text).strip()
        if len(title) < 12 or is_junk_text(title):
            continue

        desc_html, img_url = fetch_article_content(full_url)
        if not desc_html:
            continue

        seen_links.add(full_url)
        formatted_title = f"[{source_name}] {title}" if source_name else title
        items.append({
            "full_title": formatted_title,
            "link": full_url,
            "description_html": desc_html,
            "image_url": img_url,
            "dt": dt_obj.astimezone(datetime.timezone.utc),
        })

        if len(items) >= limit:
            break

    return items


def build_combined_rss(items: list) -> str:
    sorted_items = sorted(items, key=lambda it: it["dt"], reverse=True)[:MAX_TOTAL_ITEMS]

    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")

    ET.SubElement(channel, "title").text = "Сводная RSS-лента"
    ET.SubElement(channel, "link").text = "https://strmweb.github.io/tgpost/all.xml"
    ET.SubElement(channel, "description").text = "Объединённая лента новостей из всех добавленных сайтов (за последние 24 часа)"
    ET.SubElement(channel, "lastBuildDate").text = email.utils.format_datetime(
        datetime.datetime.now(datetime.timezone.utc)
    )

    for it in sorted_items:
        el = ET.SubElement(channel, "item")
        ET.SubElement(el, "title").text = it["full_title"]
        ET.SubElement(el, "link").text = it["link"]
        guid = ET.SubElement(el, "guid", isPermaLink="true")
        guid.text = it["link"]
        if it["description_html"]:
            ET.SubElement(el, "description").text = it["description_html"]
        if it["image_url"]:
            ET.SubElement(el, "enclosure", url=it["image_url"], type="image/jpeg")
        if it["dt"]:
            ET.SubElement(el, "pubDate").text = email.utils.format_datetime(it["dt"])

    ET.indent(rss, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="unicode")


def main():
    os.makedirs("docs", exist_ok=True)
    out_path = os.path.join("docs", "all.xml")

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cutoff_utc = now_utc - datetime.timedelta(hours=RETENTION_HOURS)

    # 1. Загружаем все новости за последние 24 часа из текущего all.xml
    merged_by_link = load_existing_items(out_path, cutoff_utc)
    print(f"[INFO] Kept {len(merged_by_link)} existing items (< {RETENTION_HOURS}h old)")

    with open("feeds.json", "r", encoding="utf-8") as f:
        sources = json.load(f)

    # 2. Собираем новые статьи со всех источников
    new_count = 0
    for src in sources:
        try:
            items = extract_items(src, known_links=set(merged_by_link.keys()))
            for it in items:
                if it["link"] not in merged_by_link and it["dt"] >= cutoff_utc:
                    merged_by_link[it["link"]] = it
                    new_count += 1
            print(f"[OK] {src.get('url')}: {len(items)} new items")
        except Exception as e:
            print(f"[WARN] {src.get('url')}: {e}")

    xml_content = build_combined_rss(list(merged_by_link.values()))
    with open(out_path, "w", encoding="utf-8") as out:
        out.write(xml_content)
    print(f"[DONE] Wrote {out_path} ({len(merged_by_link)} total items, +{new_count} new)")


if __name__ == "__main__":
    main()
