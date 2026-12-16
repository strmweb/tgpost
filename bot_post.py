import hashlib
import html
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup
import requests

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHANNEL_ID = os.getenv("CHANNEL_ID", "").strip()
LOCAL_FEED_PATH = os.path.join("docs", "all.xml")
FEED_URL = "https://strmweb.github.io/tgpost/all.xml"
STATE_FILE = "posted_links.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}


def load_posted() -> list[str]:
    if not os.path.exists(STATE_FILE):
        return []
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def save_posted(links: list[str]) -> None:
    trimmed = list(dict.fromkeys(links))[-2000:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(trimmed, f, ensure_ascii=False, indent=2)


def make_text_fingerprint(title: str, body_text: str) -> str:
    combined = f"{title} {body_text}".lower()
    normalized = re.sub(r"[^a-zа-яіїєґ0-9]+", "", combined)
    if len(normalized) < 25:
        return ""
    digest = hashlib.sha1(normalized[:300].encode("utf-8")).hexdigest()[:16]
    return f"fp:{digest}"


def load_feed_xml() -> bytes:
    if os.path.exists(LOCAL_FEED_PATH) and os.path.getsize(LOCAL_FEED_PATH) > 0:
        with open(LOCAL_FEED_PATH, "rb") as f:
            return f.read()
    resp = requests.get(FEED_URL, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    return resp.content


def parse_item(item_el: ET.Element) -> tuple[str, str, str | None, str | None, str]:
    title = (item_el.findtext("title") or "").strip()
    link = (item_el.findtext("link") or "").strip()
    raw_desc = item_el.findtext("description") or ""

    enclosure_el = item_el.find("enclosure")
    enc_url = (enclosure_el.get("url") or "").strip() if enclosure_el is not None else ""
    enc_type = (enclosure_el.get("type") or "").strip().lower() if enclosure_el is not None else ""

    soup = BeautifulSoup(raw_desc, "html.parser")

    video_url = None
    video_tag = soup.find("video")
    if video_tag:
        video_url = (video_tag.get("src") or "").strip() or None
        if not video_url:
            src_tag = video_tag.find("source", src=True)
            if src_tag:
                video_url = src_tag["src"].strip()
        video_tag.decompose()

    img_url = None
    img_tag = soup.find("img", src=True)
    if img_tag:
        img_url = img_tag["src"].strip()
        img_tag.decompose()

    if enc_url:
        if "video" in enc_type or enc_url.lower().endswith(".mp4"):
            video_url = video_url or enc_url
        else:
            img_url = img_url or enc_url

    paragraphs = []
    for p in soup.find_all(["p", "div"]):
        txt = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
        if txt and txt not in paragraphs:
            paragraphs.append(txt)

    if not paragraphs:
        fallback = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
        if fallback:
            paragraphs.append(fallback)

    return title, link, img_url, video_url, "\n\n".join(paragraphs)


def download_bytes(url: str, max_bytes: int) -> bytes | None:
    try:
        r = requests.get(url, headers=HEADERS, timeout=25)
        r.raise_for_status()
        if not r.content or len(r.content) > max_bytes:
            return None
        return r.content
    except Exception as e:
        print(f"[WARN] Media download failed ({url}): {e}")
        return None


def _extract_retry_after(resp_obj: requests.Response) -> int:
    try:
        data = resp_obj.json()
        ra = data.get("parameters", {}).get("retry_after")
        if isinstance(ra, (int, float)) and ra > 0:
            return int(ra) + 1
    except Exception:
        pass
    m = re.search(r'"retry_after"\s*:\s*(\d+)', resp_obj.text or "")
    if m:
        return int(m.group(1)) + 1
    return 25


def _post_with_flood_wait(
    url: str,
    data: dict,
    files: dict | None = None,
    timeout: int = 45,
    max_retries: int = 3,
) -> requests.Response | None:
    last_resp = None
    for attempt in range(max_retries):
        r = requests.post(url, data=data, files=files, timeout=timeout)
        last_resp = r
        if r.ok:
            return r
        if r.status_code == 429:
            wait_sec = _extract_retry_after(r)
            print(f"[WAIT] Flood control 429, sleeping {wait_sec}s (attempt {attempt + 1}/{max_retries})")
            time.sleep(wait_sec)
            continue
        return r
    return last_resp


def send_text_message(api_base: str, title: str, link: str, body_text: str) -> bool:
    safe_title = html.escape(title)
    safe_link = html.escape(link)
    safe_body = html.escape(body_text)

    link_tail = f'\n\n<a href="{safe_link}">Читать полностью</a>' if link else ""
    header_part = f"<b>{safe_title}</b>" if safe_title else ""
    parts = [p for p in (header_part, safe_body) if p]
    full_msg = "\n\n".join(parts) + link_tail

    if len(full_msg) > 4096:
        reserve = len(link_tail) + 10
        full_msg = full_msg[: max(200, 4096 - reserve)] + "…" + link_tail

    r = _post_with_flood_wait(
        f"{api_base}/sendMessage",
        data={
            "chat_id": CHANNEL_ID,
            "text": full_msg,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        timeout=30,
    )
    if r is None or not r.ok:
        code = r.status_code if r is not None else "no_resp"
        txt = r.text if r is not None else ""
        print(f"[ERR] sendMessage: {code} {txt}")
        return False
    return True


def send_to_channel(title: str, link: str, img_url: str | None, video_url: str | None, body_text: str) -> bool:
    api_base = f"https://api.telegram.org/bot{BOT_TOKEN}"
    safe_title = html.escape(title)
    safe_link = html.escape(link)
    safe_body = html.escape(body_text)

    link_tail = f'\n\n<a href="{safe_link}">Источник</a>' if link else ""
    header_part = f"<b>{safe_title}</b>" if safe_title else ""
    caption = "\n\n".join([p for p in (header_part, safe_body) if p]) + link_tail

    if video_url:
        vid_bytes = download_bytes(video_url, max_bytes=45 * 1024 * 1024)
        if vid_bytes:
            if len(caption) <= 1024:
                r = _post_with_flood_wait(
                    f"{api_base}/sendVideo",
                    data={
                        "chat_id": CHANNEL_ID,
                        "caption": caption,
                        "parse_mode": "HTML",
                        "supports_streaming": "true",
                    },
                    files={"video": ("video.mp4", vid_bytes, "video/mp4")},
                    timeout=60,
                )
                if r is not None and r.ok:
                    return True
                if r is not None:
                    print(f"[WARN] sendVideo with caption failed: {r.status_code} {r.text}")

            r_vid = _post_with_flood_wait(
                f"{api_base}/sendVideo",
                data={"chat_id": CHANNEL_ID, "supports_streaming": "true"},
                files={"video": ("video.mp4", vid_bytes, "video/mp4")},
                timeout=60,
            )
            if r_vid is not None and r_vid.ok:
                return send_text_message(api_base, title, link, body_text)
            if r_vid is not None:
                print(f"[WARN] sendVideo failed: {r_vid.status_code} {r_vid.text}")

    if img_url:
        img_bytes = download_bytes(img_url, max_bytes=9 * 1024 * 1024)
        if img_bytes:
            if len(caption) <= 1024:
                r = _post_with_flood_wait(
                    f"{api_base}/sendPhoto",
                    data={
                        "chat_id": CHANNEL_ID,
                        "caption": caption,
                        "parse_mode": "HTML",
                    },
                    files={"photo": ("image.jpg", img_bytes, "image/jpeg")},
                    timeout=45,
                )
                if r is not None and r.ok:
                    return True
                if r is not None:
                    print(f"[WARN] sendPhoto with caption failed: {r.status_code} {r.text}")

            r_img = _post_with_flood_wait(
                f"{api_base}/sendPhoto",
                data={"chat_id": CHANNEL_ID},
                files={"photo": ("image.jpg", img_bytes, "image/jpeg")},
                timeout=45,
            )
            if r_img is not None and r_img.ok:
                return send_text_message(api_base, title, link, body_text)
            if r_img is not None:
                print(f"[WARN] sendPhoto failed: {r_img.status_code} {r_img.text}")

    return send_text_message(api_base, title, link, body_text)


def main() -> None:
    if not BOT_TOKEN or not CHANNEL_ID:
        raise RuntimeError("Не заданы BOT_TOKEN или CHANNEL_ID")

    xml_bytes = load_feed_xml()
    root = ET.fromstring(xml_bytes)

    posted_list = load_posted()
    posted_set = set(posted_list)

    entries = []
    for item_el in root.findall("./channel/item"):
        parsed = parse_item(item_el)
        if parsed[1]:
            entries.append(parsed)

    if not posted_list:
        for title, link, _, _, body_text in entries:
            fp = make_text_fingerprint(title, body_text)
            if link not in posted_set:
                posted_list.append(link)
                posted_set.add(link)
            if fp and fp not in posted_set:
                posted_list.append(fp)
                posted_set.add(fp)
        save_posted(posted_list)
        print(f"[SEED] Saved {len(posted_list)} initial keys without posting archive.")
        return

    new_entries = []
    for entry in entries:
        title, link, _, _, body_text = entry
        fp = make_text_fingerprint(title, body_text)
        if link in posted_set or (fp and fp in posted_set):
            continue
        new_entries.append(entry)

    print(f"[INFO] Found {len(new_entries)} new items.")

    for idx, (title, link, img_url, video_url, body_text) in enumerate(reversed(new_entries)):
        fp = make_text_fingerprint(title, body_text)
        if link in posted_set or (fp and fp in posted_set):
            continue

        if send_to_channel(title, link, img_url, video_url, body_text):
            posted_list.append(link)
            posted_set.add(link)
            if fp:
                posted_list.append(fp)
                posted_set.add(fp)
            save_posted(posted_list)
            print(f"[POSTED] {title}")
            if idx < len(new_entries) - 1:
                time.sleep(1.6)
        else:
            print(f"[FAIL] Could not post: {title}")


if __name__ == "__main__":
    main()
