from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import email.utils
import hashlib
import html
import json
import os
import re
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}
DATE_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\s+(\d{2}:\d{2})\b")
TIME_ONLY_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
ARTICLE_PATH_RE = re.compile(r"/(?:news|publications|articles|columns)/\d{4}/\d{2}/\d{2}/[^/?#]+/?$", re.I)
KYIV_TZ = datetime.timezone(datetime.timedelta(hours=2))

CARD_PATTERN = re.compile(r"(?:\b\d[\s-]?){15,18}\d\b")
LINK_PATTERN = re.compile(r"(?:https?://|t\.me/|telegram\.me/|www\.)\S+", re.IGNORECASE)
BG_URL_RE = re.compile(r"background-image\s*:\s*url\(\s*['\"]?(https?://[^'\")\s]+)['\"]?\s*\)", re.IGNORECASE)

DONATE_KEYWORDS = (
    "донат",
    "донаты",
    "donate",
    "donation",
    "карта",
    "карту",
    "карты",
    "реквизит",
    "монобанк",
    "приват",
    "сбер",
    "юмани",
    "сбор",
    "на нужды",
    "помощь",
    "кидайте на",
    "перевод по номеру",
)

TG_SKIP_TEXTS = {
    "preview channel",
    "view in telegram",
    "open in telegram",
    "переглянути в telegram",
    "открыть в telegram",
}

RETENTION_HOURS = 24
MAX_ITEMS_PER_SOURCE = 15
MAX_TOTAL_ITEMS = 300
MAX_WORKERS = 8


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


def parse_iso_dt(iso_str: str) -> datetime.datetime | None:
    if not iso_str:
        return None
    try:
        normalized = iso_str.strip().replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def make_content_fingerprint(title: str, desc_html: str) -> str:
    soup = BeautifulSoup(desc_html or "", "html.parser")
    text = soup.get_text(" ", strip=True)
    cleaned_title = re.sub(r"^\[[^\]]+\]\s*", "", title or "")
    normalized = re.sub(r"[^a-zа-яіїєґ0-9]+", "", f"{cleaned_title} {text}".lower())
    if len(normalized) < 25:
        return ""
    return hashlib.sha1(normalized[:300].encode("utf-8")).hexdigest()[:16]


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


def normalize_tg_channel_url(url: str) -> str | None:
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower().lstrip("www.")
    if host not in {"t.me", "telegram.me"}:
        return None

    parts = [p for p in parsed.path.split("/") if p and p != "s"]
    if not parts or parts[0].lower() in {"joinchat", "s"}:
        return None

    return f"https://t.me/s/{parts[0]}"


def extract_tg_media(msg_widget) -> tuple[list[str], list[str], str | None, str]:
    images: list[str] = []
    videos: list[str] = []

    def add_image(url: str | None):
        if not url:
            return
        u = url.strip()
        if not u.startswith(("http://", "https://")):
            return
        if u not in images:
            images.append(u)

    def add_video(url: str | None):
        if not url:
            return
        u = url.strip()
        if not u.startswith(("http://", "https://")):
            return
        if u not in videos:
            videos.append(u)

    for video_tag in msg_widget.find_all("video"):
        if video_tag.find_parent(class_="tgme_widget_message_user"):
            continue
        add_video(video_tag.get("src"))
        add_image(video_tag.get("poster"))
        for source_tag in video_tag.find_all("source", src=True):
            add_video(source_tag.get("src"))

    media_selectors = (
        ".tgme_widget_message_photo_wrap",
        ".tgme_widget_message_grouped_wrap",
        ".tgme_widget_message_grouped_layer",
        ".tgme_widget_message_video_player",
        ".tgme_widget_message_video_wrap",
        ".tgme_widget_message_video_thumb",
        ".tgme_widget_message_roundvideo_player",
        ".tgme_widget_message_sticker_wrap",
    )
    for selector in media_selectors:
        for container in msg_widget.select(selector):
            if container.find_parent(class_="tgme_widget_message_user"):
                continue
            if container.has_attr("style"):
                for m in BG_URL_RE.finditer(container["style"]):
                    add_image(m.group(1))
            for el in container.find_all(style=True):
                for m in BG_URL_RE.finditer(el["style"]):
                    add_image(m.group(1))
            for img in container.find_all("img", src=True):
                add_image(img.get("src"))

    if not images and not videos:
        for el in msg_widget.find_all(style=True):
            if el.find_parent(class_="tgme_widget_message_user"):
                continue
            classes = " ".join(el.get("class") or []).lower()
            if "user_photo" in classes or "author" in classes:
                continue
            for m in BG_URL_RE.finditer(el["style"]):
                add_image(m.group(1))

    if videos:
        return images, videos, videos[0], "video/mp4"
    if images:
        return images, videos, images[0], "image/jpeg"
    return images, videos, None, "image/jpeg"


def has_unwanted_tg_link(msg_widget, text: str, post_link: str) -> bool:
    if LINK_PATTERN.search(text):
        return True

    text_el = msg_widget.select_one(".tgme_widget_message_text")
    if text_el:
        for a in text_el.find_all("a", href=True):
            href = a["href"].strip()
            if href and href != post_link:
                return True

    if msg_widget.select_one(".tgme_widget_message_link_preview"):
        return True

    return False


def is_donation_or_card_post(text: str) -> bool:
    lower = text.lower()
    if CARD_PATTERN.search(text):
        return True
    return any(word in lower for word in DONATE_KEYWORDS)


def pick_tg_title(clean_lines: list[str]) -> str:
    first = clean_lines[0]
    meaningful_first = re.sub(r"[^\wА-Яа-яІіЇїЄєҐґ]", "", first)
    if len(meaningful_first) < 4 and len(clean_lines) > 1:
        combined = f"{first} {clean_lines[1]}".strip()
    else:
        combined = first
    return (combined[:120] + "…") if len(combined) > 120 else combined


def extract_tg_items(source_cfg: dict, known_links: set[str], limit: int = MAX_ITEMS_PER_SOURCE) -> list[dict]:
    tg_url = normalize_tg_channel_url(source_cfg["url"])
    if not tg_url:
        return []

    source_name = source_cfg.get("title") or urlparse(tg_url).path.strip("/").split("/")[-1]
    resp = requests.get(tg_url, headers=HEADERS, timeout=15)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    items = []
    seen_links = set()
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    for msg in soup.select(".tgme_widget_message"):
        if "service_message" in (msg.get("class") or []):
            continue

        link_el = msg.select_one("a.tgme_widget_message_date[href]")
        post_link = link_el["href"].strip() if link_el else ""
        if not post_link:
            continue

        if post_link in seen_links or post_link in known_links:
            seen_links.add(post_link)
            continue

        text_el = msg.select_one(".tgme_widget_message_text")
        clean_lines: list[str] = []
        if text_el:
            for junk_a in text_el.select("a.tgme_widget_message_owner_name, a.tgme_widget_message_from_name"):
                junk_a.decompose()
            for br in text_el.find_all("br"):
                br.replace_with("\n")
            raw_text = text_el.get_text("\n")
            lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw_text.splitlines()]
            clean_lines = [line for line in lines if line and line.lower() not in TG_SKIP_TEXTS]

        clean_text = "\n".join(clean_lines).strip()
        if clean_text.lower() in TG_SKIP_TEXTS:
            continue

        if clean_text:
            if has_unwanted_tg_link(msg, clean_text, post_link):
                continue
            if is_donation_or_card_post(clean_text):
                continue
        elif msg.select_one(".tgme_widget_message_link_preview"):
            continue

        images, videos, enclosure_url, enclosure_type = extract_tg_media(msg)

        if not clean_lines and not images and not videos:
            continue

        time_el = msg.select_one("time[datetime]")
        dt_utc = parse_iso_dt(time_el["datetime"]) if time_el and time_el.has_attr("datetime") else None
        if dt_utc is None:
            dt_utc = now_utc

        if clean_lines:
            short_title = pick_tg_title(clean_lines)
        elif videos:
            short_title = "Видео / GIF"
        else:
            short_title = "Фото"

        formatted_title = f"[{source_name}] {short_title}" if source_name else short_title

        parts = []
        for vid_url in videos:
            poster_attr = f' poster="{html.escape(images[0])}"' if images else ""
            parts.append(
                f'<p><video src="{html.escape(vid_url)}"{poster_attr} controls playsinline style="max-width:100%;"></video></p>'
            )
        for img_url in images:
            if videos and len(images) == 1:
                break
            parts.append(f'<p><img src="{html.escape(img_url)}" alt="" /></p>')
        for line in clean_lines:
            parts.append(f"<p>{html.escape(line)}</p>")

        seen_links.add(post_link)
        items.append({
            "full_title": formatted_title,
            "link": post_link,
            "description_html": "\n".join(parts),
            "image_url": enclosure_url,
            "enclosure_type": enclosure_type,
            "dt": dt_utc,
        })

        if len(items) >= limit:
            break

    return items


def load_existing_items(xml_path: str, cutoff_utc: datetime.datetime) -> dict[str, dict]:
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
            enclosure_type = enclosure_el.get("type") if enclosure_el is not None else "image/jpeg"

            if not link or not title:
                continue

            if "preview channel" in title.lower():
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

            if dt_utc is not None and dt_utc < cutoff_utc:
                continue

            if dt_utc is None:
                dt_utc = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=12)

            kept[link] = {
                "full_title": title,
                "link": link,
                "description_html": desc_html,
                "image_url": img_url,
                "enclosure_type": enclosure_type or "image/jpeg",
                "dt": dt_utc,
            }
    except Exception as e:
        print(f"[WARN] Failed to read existing XML: {e}")

    return kept


def fetch_article_content(article_url: str) -> tuple[str, str | None]:
    try:
        resp = requests.get(article_url, headers=HEADERS, timeout=12)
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
    if normalize_tg_channel_url(source_cfg.get("url", "")):
        return extract_tg_items(source_cfg, known_links=known_links, limit=limit)

    page_url = source_cfg["url"]
    source_name = source_cfg.get("title") or urlparse(page_url).netloc

    resp = requests.get(page_url, headers=HEADERS, timeout=15)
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
            "enclosure_type": "image/jpeg",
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
    ET.SubElement(channel, "description").text = "Объединённая лента новостей из всех добавленных сайтов и Telegram-каналов (за последние 24 часа)"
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
            ET.SubElement(el, "enclosure", url=it["image_url"], type=it.get("enclosure_type", "image/jpeg"))
        if it["dt"]:
            ET.SubElement(el, "pubDate").text = email.utils.format_datetime(it["dt"])

    ET.indent(rss, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="unicode")


def main():
    os.makedirs("docs", exist_ok=True)
    out_path = os.path.join("docs", "all.xml")

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cutoff_utc = now_utc - datetime.timedelta(hours=RETENTION_HOURS)

    merged_by_link = load_existing_items(out_path, cutoff_utc)
    print(f"[INFO] Kept {len(merged_by_link)} existing items (< {RETENTION_HOURS}h old)")

    known_fingerprints = {
        fp
        for it in merged_by_link.values()
        if (fp := make_content_fingerprint(it.get("full_title", ""), it.get("description_html", "")))
    }

    with open("feeds.json", "r", encoding="utf-8") as f:
        sources = json.load(f)

    new_count = 0
    known_links_snapshot = set(merged_by_link.keys())

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        future_to_src = {
            pool.submit(extract_items, src, known_links_snapshot): src
            for src in sources
        }
        for fut in as_completed(future_to_src):
            src = future_to_src[fut]
            try:
                items = fut.result()
                added_for_src = 0
                for it in items:
                    fp = make_content_fingerprint(it.get("full_title", ""), it.get("description_html", ""))
                    if it["link"] in merged_by_link or (fp and fp in known_fingerprints):
                        continue
                    if it["dt"] >= cutoff_utc:
                        merged_by_link[it["link"]] = it
                        if fp:
                            known_fingerprints.add(fp)
                        new_count += 1
                        added_for_src += 1
                print(f"[OK] {src.get('url')}: +{added_for_src} new items")
            except Exception as e:
                print(f"[WARN] {src.get('url')}: {e}")

    xml_content = build_combined_rss(list(merged_by_link.values()))
    with open(out_path, "w", encoding="utf-8") as out:
        out.write(xml_content)
    print(f"[DONE] Wrote {out_path} ({len(merged_by_link)} total items, +{new_count} new)")


if __name__ == "__main__":
    main()
