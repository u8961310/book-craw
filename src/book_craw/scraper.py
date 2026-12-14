"""博客來新書/預購書爬蟲。"""

from __future__ import annotations

import logging
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import date, timedelta

from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests

from book_craw.config import (
    CATEGORIES,
    EXTRA_SOURCES,
    FIRECRAWL_API_URL,
    NEW_BOOKS_URL_TEMPLATE,
    PREORDER_MAX_PAGES,
    PREORDER_URL,
    REQUEST_DELAY_MAX,
    REQUEST_DELAY_MIN,
    REQUEST_MAX_RETRIES,
    REQUEST_TIMEOUT,
)

log = logging.getLogger(__name__)

# 全域共用 HTTP client，呼叫 Firecrawl scrape API（維持連線池）
_client: curl_requests.Session | None = None


def _get_client() -> curl_requests.Session:
    """取得或建立共用的 HTTP client。"""
    global _client
    if _client is None:
        _client = curl_requests.Session(timeout=REQUEST_TIMEOUT)
    return _client


def _random_delay() -> None:
    """隨機等待，模擬人類瀏覽間隔。"""
    delay = random.uniform(REQUEST_DELAY_MIN, REQUEST_DELAY_MAX)
    time.sleep(delay)


@dataclass
class Book:
    title: str
    url: str
    author: str = ""
    publisher: str = ""
    price: str = ""
    image_url: str = ""
    category: str = ""
    pub_date: str = ""  # e.g. "2026-02-13"


def fetch_page(url: str) -> str:
    """經 Firecrawl API 取得頁面 HTML，失敗時自動重試（指數退避）。

    博客來的 Cloudflare 對 GitHub Actions runner IP 判定為機器人（IP 信譽層），
    即使用 curl_cffi 模擬瀏覽器 TLS 指紋也一樣 403，只能靠 Firecrawl 代理繞過。
    """
    client = _get_client()
    api_key = os.environ["FIRECRAWL_API_KEY"]
    for attempt in range(1, REQUEST_MAX_RETRIES + 1):
        try:
            resp = client.post(
                FIRECRAWL_API_URL,
                json={"url": url, "formats": ["rawHtml"]},
                headers={"Authorization": f"Bearer {api_key}"},
            )
            resp.raise_for_status()
            body = resp.json()
            if not body.get("success"):
                raise RuntimeError(f"Firecrawl scrape 失敗: {body}")
            return body["data"]["rawHtml"]
        except (curl_requests.exceptions.RequestException, RuntimeError, KeyError) as e:
            if attempt == REQUEST_MAX_RETRIES:
                raise
            # 指數退避：10s, 20s, 40s...
            wait = 10 * (2 ** (attempt - 1))
            # 錯誤碼來自 Firecrawl API（代理層），不是博客來本身；網址是要抓的目標頁
            log.warning("Firecrawl 請求失敗 (%s)，%d 秒後重試 (%d/%d)，目標頁: %s",
                        e, wait, attempt, REQUEST_MAX_RETRIES, url)
            time.sleep(wait)
    return ""  # unreachable


def _extract_cover_url(img) -> str:
    """讀封面網址：博客來改成 lazy-load 後 src 是 base64 placeholder，真網址在 data-original。"""
    for attr in ("data-original", "data-src", "src"):
        url = (img.get(attr) or "").strip()
        if not url or url.startswith("data:"):
            continue
        if url.startswith("//"):
            url = "https:" + url
        return url
    return ""


_PUB_DATE_RE = re.compile(r"出版日期：(\d{4})[-/](\d{1,2})[-/](\d{1,2})")


def _parse_pub_date(text: str) -> str:
    """出版日期轉 ISO 格式；新書頁是 2026-09-28，預購頁是 2026/11/26。"""
    m = _PUB_DATE_RE.search(text)
    if not m:
        return ""
    y, mo, d = m.groups()
    return f"{y}-{int(mo):02d}-{int(d):02d}"


class SectionNotFoundError(RuntimeError):
    """找不到書單區塊，代表網頁結構可能改了（要讓健康檢查知道，不能默默回傳 0 本）。"""


def _parse_recent_books(html: str, category: str = "", heading: str = "近期新書") -> list[Book]:
    """解析標題含 `heading` 的書單區塊（新書頁為「近期新書」，預購頁為「共有 N 本」）。"""
    soup = BeautifulSoup(html, "lxml")
    books: list[Book] = []

    h3 = None
    for tag in soup.find_all("h3"):
        if heading in tag.get_text():
            h3 = tag
            break
    section = h3.find_parent("div", class_=re.compile(r"mod_a")) if h3 else None
    if section is None:
        raise SectionNotFoundError(f"找不到「{heading}」區塊（category={category}）")

    for item_div in section.find_all("div", class_="item"):
        # Title & URL
        h4 = item_div.find("h4")
        if not h4:
            continue
        link = h4.find("a", href=re.compile(r"/products/"))
        if not link:
            continue
        title = link.get_text(strip=True)
        href = link["href"]
        if not href.startswith("http"):
            href = "https://www.books.com.tw" + href

        # Author
        author = ""
        author_link = item_div.find("a", href=re.compile(r"adv_author"))
        if author_link:
            author = author_link.get_text(strip=True)

        # Publisher & pub date from <li class="info">
        publisher = ""
        pub_date = ""
        info_li = item_div.find("li", class_="info")
        if info_li:
            pub_link = info_li.find("a", href=re.compile(r"pubid"))
            if pub_link:
                publisher = pub_link.get_text(strip=True)
            pub_date = _parse_pub_date(info_li.get_text())

        # Price
        price = ""
        price_box = item_div.find("div", class_="price_box") or item_div
        price_text = price_box.get_text()
        m = re.search(r"(\d+)\s*折\s*(\d+)\s*元", price_text)
        if m:
            price = f"{m.group(1)}折 {m.group(2)}元"

        # Cover image
        image_url = ""
        img = item_div.find("img", class_="cover") or item_div.find("img")
        if img:
            image_url = _extract_cover_url(img)

        books.append(
            Book(
                title=title,
                url=href,
                author=author,
                publisher=publisher,
                price=price,
                image_url=image_url,
                category=category,
                pub_date=pub_date,
            )
        )

    log.info("Parsed %d books from %s (category=%s)", len(books), heading, category)
    return books


def _filter_recent(books: list[Book], days: int = 7) -> list[Book]:
    """Keep only books published within the last N days."""
    cutoff = date.today() - timedelta(days=days)
    result = []
    for b in books:
        if not b.pub_date:
            continue
        try:
            pub = date.fromisoformat(b.pub_date)
        except ValueError:
            continue
        if pub >= cutoff:
            result.append(b)
    log.info("Filtered to %d books published after %s", len(result), cutoff)
    return result


_EXTRA_SOURCE_CONFIG: dict[str, dict] = {
    "簡體電子書新書": {"keywords": ["最新上架"], "date_filter": False},
}


def _parse_extra_source(
    html: str,
    category: str,
    keywords: list[str],
    apply_date_filter: bool,
    recent_days: int = 7,
) -> list[Book]:
    """Parse books from an extra source page by section keywords."""
    soup = BeautifulSoup(html, "lxml")

    # Find sections matching keywords
    sections = []
    for h3 in soup.find_all("h3"):
        text = h3.get_text(strip=True)
        if any(kw in text for kw in keywords):
            parent = h3.find_parent("div", class_=re.compile(r"^mod"))
            if parent:
                sections.append(parent)

    if not sections:
        log.warning("No section found for keywords %s (category=%s)", keywords, category)
        return []

    # Pick the section with the most items
    best = max(sections, key=lambda s: len(s.find_all(["li", "div"], class_="item")))

    items = best.find_all(["li", "div"], class_="item")
    books: list[Book] = []
    seen_urls: set[str] = set()

    for item in items:
        # Title & URL
        h4 = item.find("h4")
        if not h4:
            continue
        link = h4.find("a", href=re.compile(r"/products/"))
        if not link:
            continue
        title = link.get_text(strip=True)
        href = link["href"]
        if not href.startswith("http"):
            href = "https://www.books.com.tw" + href

        # Deduplicate (carousel pages may repeat items)
        clean_url = href.split("?")[0]
        if clean_url in seen_urls:
            continue
        seen_urls.add(clean_url)

        # Author — support both adv_author and /f/author
        author = ""
        author_link = item.find("a", href=re.compile(r"(adv_author|/f/author)"))
        if author_link:
            author = author_link.get_text(strip=True)

        # Publisher & pub date from li.info (cebook_new has these)
        publisher = ""
        pub_date = ""
        info_li = item.find("li", class_="info")
        if info_li:
            pub_link = info_li.find("a", href=re.compile(r"pubid"))
            if pub_link:
                publisher = pub_link.get_text(strip=True)
            pub_date = _parse_pub_date(info_li.get_text())

        # Price — try price_box first, then price_a, then whole item
        price = ""
        price_el = (
            item.find("div", class_="price_box")
            or item.find("li", class_="price_a")
            or item
        )
        price_text = price_el.get_text()
        m = re.search(r"(\d+)\s*折\s*(\d+)\s*元", price_text)
        if m:
            price = f"{m.group(1)}折 {m.group(2)}元"
        else:
            m = re.search(r"(\d+)\s*元", price_text)
            if m:
                price = f"{m.group(1)}元"

        # Cover image
        image_url = ""
        img = item.find("img", class_="cover") or item.find("img")
        if img:
            image_url = _extract_cover_url(img)

        books.append(
            Book(
                title=title,
                url=href,
                author=author,
                publisher=publisher,
                price=price,
                image_url=image_url,
                category=category,
                pub_date=pub_date,
            )
        )

    log.info("Parsed %d books from %s (category=%s)", len(books), keywords, category)

    if apply_date_filter:
        books = _filter_recent(books, days=recent_days)

    return books


def scrape_extra_source(name: str, url: str, recent_days: int = 7) -> list[Book]:
    """Scrape a single extra source."""
    cfg = _EXTRA_SOURCE_CONFIG.get(name)
    if not cfg:
        log.error("No config for extra source: %s", name)
        return []
    log.info("Fetching extra source %s: %s", name, url)
    html = fetch_page(url)
    return _parse_extra_source(
        html,
        category=name,
        keywords=cfg["keywords"],
        apply_date_filter=cfg["date_filter"],
        recent_days=recent_days,
    )


def scrape_extra_sources(recent_days: int = 7) -> dict[str, list[Book]]:
    """Scrape all extra sources."""
    result: dict[str, list[Book]] = {}
    for name, url in EXTRA_SOURCES.items():
        try:
            result[name] = scrape_extra_source(name, url, recent_days=recent_days)
        except Exception:
            log.exception("Failed to scrape extra source %s", name)
            result[name] = []
        _random_delay()
    return result



def scrape_category(code: str, recent_days: int = 7) -> list[Book]:
    """Scrape new books for a single category, filtered to last N days."""
    name = CATEGORIES.get(code, code)
    url = NEW_BOOKS_URL_TEMPLATE.format(code=code)
    log.info("Fetching category %s (%s): %s", code, name, url)
    html = fetch_page(url)
    books = _parse_recent_books(html, category=name)
    books = _filter_recent(books, days=recent_days)
    return books


def scrape_preorders(max_pages: int = PREORDER_MAX_PAGES) -> list[Book]:
    """Scrape pre-order books (no date filter; 跨期去重在 main 處理)。

    預購頁沒有「近期新書」，主清單標題是「共有 N 本」，每頁 100 本、依上市日期新→舊。
    """
    books: list[Book] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        url = PREORDER_URL if page == 1 else f"{PREORDER_URL}?o=1&v=2&page={page}"
        log.info("Fetching pre-orders page %d: %s", page, url)
        html = fetch_page(url)
        for b in _parse_recent_books(html, category="預購書", heading="共有"):
            key = b.url.split("?")[0]
            if key not in seen:
                seen.add(key)
                books.append(b)
        if f"page={page + 1}" not in html:
            break
        _random_delay()
    log.info("Parsed %d pre-order books", len(books))
    return books


def scrape_all(
    categories: list[str] | None = None,
    include_preorders: bool = True,
    include_extra: bool = True,
    recent_days: int = 7,
    failed: list[str] | None = None,
    errors: list[str] | None = None,
) -> dict[str, list[Book]]:
    """Scrape all (or selected) categories, extra sources, and pre-orders.

    抓取時發生例外的分類名稱會附加到 `failed`（供健康檢查用），
    例外訊息附加到 `errors`（告警信用，看得出是哪一層壞）。
    """
    codes = categories or list(CATEGORIES.keys())
    result: dict[str, list[Book]] = {}
    if failed is None:
        failed = []
    if errors is None:
        errors = []

    for code in codes:
        name = CATEGORIES.get(code, code)
        try:
            result[name] = scrape_category(code, recent_days=recent_days)
        except Exception as e:
            log.exception("Failed to scrape category %s (%s)", code, name)
            result[name] = []
            failed.append(name)
            errors.append(f"{name}：{type(e).__name__}: {e}")
        _random_delay()

    if include_extra:
        result.update(scrape_extra_sources(recent_days=recent_days))

    if include_preorders:
        try:
            result["預購書"] = scrape_preorders()
        except Exception as e:
            log.exception("Failed to scrape pre-orders")
            result["預購書"] = []
            failed.append("預購書")
            errors.append(f"預購書：{type(e).__name__}: {e}")

    total = sum(len(v) for v in result.values())
    log.info("Total: %d books across %d categories", total, len(result))
    return result


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    books = scrape_category("19")
    for b in books[:10]:
        print(f"  {b.pub_date} | {b.title} | {b.author} | {b.publisher} | {b.price}")
    print(f"... {len(books)} books within last 7 days in 電腦資訊")
