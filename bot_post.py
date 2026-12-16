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
FEED_URL = "https://strmweb.github.io/tgpost/all.xml"
STATE_FILE = "posted_links.json"


def load_posted() -> list[str]:
    if not os.path.exists(STATE_FILE):
        return []
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def save_posted(links: list[str]) -> None:
    trimmed = list(dict.fromkeys(links))[-1500:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(trimmed, f, ensure_ascii=False, indent=2)


def parse_description_html(raw_desc: str) -> tuple[str | None, str]:
    soup = BeautifulSoup(raw_desc or "", "html.parser")

    img_url = None
    img = soup.find("img", src=True)
    if img:
        img_url = img["src"].strip()
        img.decompose()

    paragraphs = []
    for p in soup.find_all(["p", "div"]):
        txt = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
        if txt and txt not in paragraphs:
            paragraphs.append(txt)

    if not paragraphs:
        fallback = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
        if fallback:
            paragraphs.append(fallback)

    return img_url, "\n\n".join(paragraphs)


def send_to_channel(title: str, link: str, img_url: str | None, body_text: str) -> bool:
    api_base = f"https://api.telegram.org/bot{BOT_TOKEN}"
    safe_title = html.escape(title)
    safe_link = html.escape(link)
    safe_body = html.escape(body_text)

    if img_url:
        caption = f"<b>{safe_title}</b>\n\n{safe_body}\n\n<a href=\"{safe_link}\">Источник</a>"
        if len(caption) <= 1024:
            r = requests.post(
                f"{api_base}/sendPhoto",
                data={
                    "chat_id": CHANNEL_ID,
                    "photo": img_url,
                    "caption": caption,
                    "parse_mode": "HTML",
                },
                timeout=30,
            )
            if r.ok:
                return True

    if img_url:
        requests.post(
            f"{api_base}/sendPhoto",
            data={"chat_id": CHANNEL_ID, "photo": img_url},
            timeout=30,
        )

    full_msg = f"<b>{safe_title}</b>\n\n{safe_body}\n\n<a href=\"{safe_link}\">Читать полностью</a>"
    if len(full_msg) > 4000:
        full_msg = full_msg[:3990] + "…"

    r = requests.post(
        f"{api_base}/sendMessage",
        data={
            "chat_id": CHANNEL_ID,
            "text": full_msg,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        timeout=30,
    )
    return r.ok


def main() -> None:
    if not BOT_TOKEN or not CHANNEL_ID:
        raise RuntimeError("Не заданы BOT_TOKEN или CHANNEL_ID")

    resp = requests.get(FEED_URL, timeout=30)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)

    posted_list = load_posted()
    posted_set = set(posted_list)

    entries = []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = item.findtext("description") or ""
        if link:
            entries.append((title, link, desc))

    if not posted_list:
        for _, link, _ in entries:
            if link not in posted_set:
                posted_list.append(link)
                posted_set.add(link)
        save_posted(posted_list)
        print(f"[SEED] Saved {len(posted_list)} initial links without posting archive.")
        return

    new_entries = [e for e in entries if e[1] not in posted_set]
    print(f"[INFO] Found {len(new_entries)} new items.")

    for title, link, desc in reversed(new_entries):
        img_url, body_text = parse_description_html(desc)
        if send_to_channel(title, link, img_url, body_text):
            posted_list.append(link)
            posted_set.add(link)
            save_posted(posted_list)
            print(f"[POSTED] {title}")
            time.sleep(1.5)
        else:
            print(f"[FAIL] Could not post: {title}")


if __name__ == "__main__":
    main()
