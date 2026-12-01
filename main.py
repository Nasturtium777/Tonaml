import os
import re
import json
import time
from urllib.parse import urlsplit, urlunsplit
import requests
from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup

HISTORY_FILE = "history.json"
# ※日付を限定しない場合は URL から `&date=...` を外すか調整してください
TARGET_URL = "https://tonamel.com/competitions?game=XrossStars&region=JP&nt=0&sr=%E5%9F%BC%E7%8E%89%20%E5%8D%83%E8%91%89%20%E6%9D%B1%E4%BA%AC%20%E7%A5%9E%E5%A5%88%E5%B7%9D"

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
DISCORD_WEBHOOK_URL2 = os.environ.get("DISCORD_WEBHOOK_URL2", "")
DISCORD_WEBHOOK_URL3 = os.environ.get("DISCORD_WEBHOOK_URL3", "")

DATE_PATTERN = re.compile(
    r"(\d{4}[/\-年]\d{1,2}[/\-月]\d{1,2}|\d{1,2}[/\-月]\d{1,2}\s*日?|\d{1,2}:\d{2})"
)
IGNORE_DATE_WORDS = ("定員", "残席", "参加費", "エントリー", "募集", "受付")
MAX_HISTORY_SIZE = 500


def normalize_url(href: str) -> str:
    full_url = href if href.startswith("http") else f"https://tonamel.com{href}"
    parts = urlsplit(full_url)
    clean_path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme, parts.netloc, clean_path, "", ""))


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def load_history() -> list[str]:
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                return [normalize_url(u) for u in data if isinstance(u, str)]
    return []


def save_history(history: list[str]) -> None:
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history[-MAX_HISTORY_SIZE:], f, ensure_ascii=False, indent=2)


def auto_scroll(page, max_stall_count: int = 2, wait_ms: int = 1500) -> None:
    """ページの一番下までスクロールして追加コンテンツ（無限スクロール）を読み込ませる"""
    previous_height = None
    stall_count = 0

    while True:
        current_height = page.evaluate("document.body.scrollHeight")
        if previous_height == current_height:
            stall_count += 1
            if stall_count >= max_stall_count:
                break
        else:
            stall_count = 0
            previous_height = current_height

        page.evaluate("window.scrollTo(0, document.body.scrollHeight);")
        page.wait_for_timeout(wait_ms)


def extract_competition_info(a_tag) -> tuple[str, str]:
    lines = [clean_text(line) for line in a_tag.get_text(separator="\n").split("\n")]
    lines = [line for line in lines if line]

    # 1. 日時の抽出（<time> や date/time クラス優先 → 正規表現マッチ）
    date_str = "日時未記載"
    time_elem = a_tag.select_one('time, [class*="date"], [class*="time"]')
    if time_elem:
        candidate_date = clean_text(time_elem.get_text(" "))
        if DATE_PATTERN.search(candidate_date):
            date_str = candidate_date

    if date_str == "日時未記載":
        for line in lines:
            if any(word in line for word in IGNORE_DATE_WORDS):
                continue
            if len(line) <= 40 and DATE_PATTERN.search(line):
                date_str = line
                break

    # 2. 大会名の抽出（見出し・title/name系クラス優先 → 日時やノイズを除いた最長行）
    title = "名称不明の大会"
    title_elem = a_tag.select_one('h1, h2, h3, h4, [class*="title"], [class*="name"]')
    if title_elem:
        candidate_title = clean_text(title_elem.get_text(" "))
        if candidate_title and candidate_title != date_str:
            title = candidate_title

    if title == "名称不明の大会":
        title_candidates = [
            line
            for line in lines
            if line != date_str
            and not any(word in line for word in IGNORE_DATE_WORDS)
            and not DATE_PATTERN.fullmatch(line)
        ]
        if title_candidates:
            title = max(title_candidates, key=len)

    return title, date_str


def get_latest() -> list[dict[str, str]]:
    tournaments = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()

        try:
            page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_selector('a[href*="/competition/"]', timeout=20000)
            auto_scroll(page)
        except Exception as e:
            print(f"[DEBUG] 要素の読み込み待機タイムアウト（または該当大会が0件）: {e}")

        content = page.content()
        browser.close()

    soup = BeautifulSoup(content, "html.parser")
    seen_urls = set()

    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"]
        if "/competition/" in href:
            url = normalize_url(href)
            if url in seen_urls:
                continue
            seen_urls.add(url)

            title, date_str = extract_competition_info(a_tag)
            tournaments.append({
                "url": url,
                "title": title,
                "date": date_str,
            })

    print(f"[DEBUG] 取得できた大会件数: {len(tournaments)}件")
    return tournaments


def post_discord_webhook(webhook_url: str, label: str, content: str) -> bool:
    if not webhook_url:
        return False

    for attempt in range(2):
        try:
            res = requests.post(webhook_url, json={"content": content}, timeout=10)
            print(f"[DEBUG] Discord送信レスポンス({label}): {res.status_code}")

            if res.status_code in (200, 204):
                return True

            if res.status_code == 429:
                retry_after = 2.0
                try:
                    retry_after = float(res.json().get("retry_after", 2.0))
                except Exception:
                    pass
                print(f"[WARN] Rate limit({label}). {retry_after}秒待機して再試行します。")
                time.sleep(min(retry_after, 10.0))
                continue

            return False
        except requests.RequestException as e:
            print(f"[ERROR] Discord送信失敗({label}): {e}")
            if attempt == 0:
                time.sleep(1.5)

    return False


def main() -> None:
    if not DISCORD_WEBHOOK_URL:
        print("[ERROR] DISCORD_WEBHOOK_URL が設定されていません。")
        return

    history = load_history()
    history_set = set(history)
    new_items = get_latest()

    send_count = 0
    for item in new_items:
        url = item["url"]
        if url not in history_set:
            content = (
                f"🏆 **新着大会情報**\n"
                f"**大会名:** {item['title']}\n"
                f"📅 **日時:** {item['date']}\n"
                f"🔗 **URL:** {url}"
            )

            sent_primary = post_discord_webhook(DISCORD_WEBHOOK_URL, "1", content)
            if DISCORD_WEBHOOK_URL2:
                post_discord_webhook(DISCORD_WEBHOOK_URL2, "2", content)
            if DISCORD_WEBHOOK_URL3:
                post_discord_webhook(DISCORD_WEBHOOK_URL3, "3", content)

            time.sleep(1)

            # 1つ目のWebhook送信に成功したものを履歴へ追加
            if sent_primary:
                history.append(url)
                history_set.add(url)
                send_count += 1

    print(f"[DEBUG] 送信完了数: {send_count}件")
    save_history(history)


if __name__ == "__main__":
    main()
