import feedparser
from abc import ABC, abstractmethod
from playwright.sync_api import sync_playwright
import argparse
import textwrap
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor, as_completed
import time
from datetime import datetime
import logging
import re
import os
from urllib.parse import quote, urlparse, urlunparse
logger = logging.getLogger(__name__)


def normalize_url(url: str) -> str:
    """Canonicalize a news URL for dedup: lowercase scheme/host, drop query & fragment, strip trailing slash."""
    if not url:
        return url
    p = urlparse(url)
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path.rstrip('/'), '', '', ''))

# ===== Base class and Yahoo implementation =====
class BaseRSSScraper(ABC):
    def __init__(self, filter: str = ""):
        self.feed_url = self.get_feed_url()
        self.entries = []
        self.default_filter = filter if filter else ""

    @abstractmethod
    def get_feed_url(self):
        pass

    @abstractmethod
    def extract_article(self, url):
        pass
    
    def _apply_filter(self, articles: list[dict]):
        if not self.default_filter:
            return articles
        filtered_articles = [
            article for article in articles
            if self.default_filter in article.get('link', '')
        ]
        return filtered_articles

    def fetch_feed(self):
        feed = feedparser.parse(self.feed_url)
        raw = feed.entries
        self.entries = self._apply_filter(raw)
        logger.info(f"RSS feed raw={len(raw)} filtered={len(self.entries)} url={self.feed_url}")
        return self.entries

    def list_feed_items(self):
        if not self.entries:
            self.fetch_feed()
        return [{
            "title": e.get("title"),
            "link": e.get("link"),
            "published": e.get("published"),
        } for e in self.entries]

    def get_entry(self, index):
        if not self.entries:
            self.fetch_feed()
        if index < 0 or index >= len(self.entries):
            raise IndexError(f"Invalid index: {index}")
        return self.entries[index]

    def fetch_articles(self, max_workers: int = 5):
        if not self.entries:
            self.fetch_feed()
        results = []
        tasks = []

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for entry in self.entries:
                link = entry.get("link", "")
                tasks.append(executor.submit(self.extract_article, link))
            for future in as_completed(tasks):
                try:
                    article = future.result()
                    if article:
                        results.append(article)
                except Exception as e:
                    logger.info(f"[!] Failed to extract article: {e}")
        return results


class YahooFinanceScraper(BaseRSSScraper):
    name = "yahoo"
    MIN_FOLLOW_LEN = 300

    def __init__(self):
        super(YahooFinanceScraper, self).__init__()
        self.default_filter = "https://finance.yahoo.com/"

    def get_feed_url(self):
        # Yahoo deprecated the old general finance RSS (https://finance.yahoo.com/rss/topstories
        # now returns 404); only per-symbol feeds remain.
        return "https://feeds.finance.yahoo.com/rss/2.0/headline?s=%5EGSPC&region=US&lang=en-US"

    def _apply_filter(self, articles: list[dict]):
        # Keep Yahoo-hosted article pages: /markets/.../article(s)/... and the
        # /m/<uuid>/ syndicated pages. Third-party links (fool.com,
        # marketwatch, ...) and non-article Yahoo pages are dropped.
        result = []
        for article in articles:
            link = article.get("link", "")
            if not link.startswith("https://finance.yahoo.com/"):
                continue
            path = urlparse(link).path
            if "/article" in path or path.startswith("/m/"):
                result.append(article)
        return result

    def extract_article_content(self, html, url):
        soup = BeautifulSoup(html, "html.parser")
        # 1. Title
        title_tag = soup.select_one(".cover-title")
        title = title_tag.get_text(strip=True) if title_tag else ""
        # 2. Author
        author_tag = soup.select_one(".byline-attr-author")
        author = author_tag.get_text(strip=True) if author_tag else ""
        # 3. Time
        time_tag = soup.select_one("time.byline-attr-meta-time")
        time_str = time_tag["datetime"].strip() if time_tag and time_tag.has_attr("datetime") else ""
        # 4. Content (multiple <p> inside .body.yf-1ir6o1g)
        content_blocks = []
        for p in soup.select(".body p"):
            text = p.get_text(strip=True)
            if text:
                new_text = re.sub("Sign in to access your portfolio", "", text, flags=re.IGNORECASE)
                if new_text and new_text.strip():
                    content_blocks.append(new_text)
        content = "\n".join(content_blocks)
        return {
            "url": url,
            "title": title,
            "author": author,
            "published": time_str,
            "content": content
        }


    @staticmethod
    def _find_continue_reading(html):
        soup = BeautifulSoup(html, "html.parser")
        el = soup.select_one("a[data-testid='continue-reading'], a.continue-reading")
        if el and el.get("href"):
            return el["href"]
        for a in soup.find_all("a", href=True):
            if "continue reading" in a.get_text(" ", strip=True).lower():
                return a["href"]
        return None

    @classmethod
    def _fetch_full_content(cls, browser, target_url):
        try:
            import trafilatura
        except Exception as e:
            logger.warning(f"trafilatura not installed, cannot follow continue-reading: {e}")
            return None
        try:
            page = browser.new_page()
            page.goto(target_url, timeout=30000, wait_until="domcontentloaded")
            page.wait_for_load_state("domcontentloaded", timeout=60000)
            page.wait_for_timeout(1500)
            html = page.content()
            page.close()
        except Exception as e:
            logger.warning(f"Failed to load continue-reading target {target_url}: {e}")
            return None
        text = trafilatura.extract(html, include_comments=False) or ""
        if len(text) < cls.MIN_FOLLOW_LEN:
            logger.warning(f"Short content ({len(text)} chars) from {target_url}; not using")
            return None
        return text

    def extract_article(self, url):
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(url, timeout=30000, wait_until="domcontentloaded")
                page.wait_for_load_state('domcontentloaded', timeout=60000)
                html = page.content()
                page.close()
                result = self.extract_article_content(html, url)
                continue_url = self._find_continue_reading(html)
                if continue_url:
                    full = self._fetch_full_content(browser, continue_url)
                    if full:
                        result["content"] = full
                        result["url"] = normalize_url(continue_url)
                    else:
                        # paywalled/blocked original; don't store a stub summary
                        return {"url": url, "error": f"continue-reading target not fetchable: {continue_url}"}
                return result
            except Exception as e:
                return {"url": url, "error": str(e)}
            finally:
                browser.close()


class GoogleNewsScraper(BaseRSSScraper):
    """Google News RSS source.

    Google News RSS returns many items, but their <link> values are
    news.google.com redirect URLs that do NOT contain the real publisher URL,
    so they must be decoded (via googlenewsdecoder) before scraping. Content is
    extracted generically with trafilatura, since publishers vary.
    """

    name = "google"

    def __init__(self):
        self.query, self.max_items = self._load_config()
        super().__init__()
        self.default_filter = ""  # no URL filter for Google

    @staticmethod
    def _load_config():
        try:
            from django.conf import settings
            query = getattr(settings, 'GOOGLE_NEWS_QUERY', 'stock market OR finance')
            max_items = int(getattr(settings, 'GOOGLE_NEWS_MAX_ITEMS', 20))
        except Exception:
            query = os.environ.get('GOOGLE_NEWS_QUERY', 'stock market OR finance')
            max_items = int(os.environ.get('GOOGLE_NEWS_MAX_ITEMS', '20'))
        return query, max_items

    def get_feed_url(self):
        q = quote(self.query)
        return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"

    def list_feed_items(self):
        if not self.entries:
            self.fetch_feed()
        items = [{
            "title": e.get("title"),
            "link": e.get("link"),
            "published": e.get("published"),
            "source": (e.get("source") or {}).get("title", ""),
        } for e in self.entries]
        return items[: self.max_items]

    @staticmethod
    def _decode(url):
        try:
            from googlenewsdecoder import gnewsdecoder
            result = gnewsdecoder(url, interval=1, timeout=15.0)
        except Exception as e:
            logger.warning(f"Google News decode failed for {url}: {e}")
            return None
        if result.get("success"):
            return result.get("decoded_url")
        logger.warning(f"Google News decode failed for {url}: {result.get('message')}")
        return None

    def extract_article(self, url):
        try:
            import trafilatura
        except Exception as e:
            logger.warning(f"trafilatura not installed: {e}")
            return {"url": url, "error": "trafilatura missing"}
        real_url = self._decode(url)
        if not real_url:
            return {"url": url, "error": "could not decode google news link"}
        downloaded = trafilatura.fetch_url(real_url)
        if not downloaded:
            return {"url": real_url, "error": "fetch failed"}
        content = trafilatura.extract(downloaded, include_comments=False)
        meta = trafilatura.extract_metadata(downloaded)
        return {
            "url": real_url,
            "title": (meta.title if meta and meta.title else ""),
            "author": (meta.author if meta and meta.author else ""),
            "published": (meta.date if meta and meta.date else ""),
            "content": content or "",
        }


def get_rss_scraper(rss_name: str):
    if rss_name == "yahoo":
        return YahooFinanceScraper()
    if rss_name == "google":
        return GoogleNewsScraper()
    raise Exception(f"Unsupported RSS scraper: {rss_name}")
    

# ===== CLI Entrypoint =====
def list_news(rss_name):
    scraper = get_rss_scraper(rss_name)
    items = scraper.list_feed_items()
    for i, item in enumerate(items):
        logger.info(f"[{i}] {item['link']}")
        if 'error' in item:
            logger.error(f"    Error: {item['error']}")
        else:
            logger.info(f"    {item['title']}")
            logger.info(f"    {item['published']}\n")


def get_news(rss_name, index):
    scraper = get_rss_scraper(rss_name)
    try:
        entry = scraper.get_entry(index)
        logger.info(f"🔗 Fetching: {entry.link}\n")
        article = scraper.extract_article(entry.link)
        if article:
            logger.info(f"URL      : {article['url']}")
            if 'error' in article:
                logger.error(f"Error    : {article['error']}")
            else:
                logger.info(f"Title    : {article['title']}")
                logger.info(f"Published: {article['published']}")
                logger.info("Content  :\n")
                logger.info(textwrap.shorten(article['content'], width=1000, placeholder="..."))
        else:
            logger.info("[!] No content found.")
    except IndexError:
        logger.error(f"[!] Invalid index {index}")

def get_all_news(rss_name):
    start_time = time.time()
    scraper = get_rss_scraper(rss_name)
    logger.info(f"[{datetime.now()}] Start fetching all news from: {rss_name}")
    articles = scraper.fetch_articles()
    for i, article in enumerate(articles, 1):
        logger.info(f"\n{i}. {article.get('url')}")
        if 'error' in article:
            logger.error(f"Error: {article['error']}")
        else:
            logger.info(f"Title     : {article.get('title')}")
            logger.info(f"Published : {article.get('published')}")
            logger.info(f"Author    : {article.get('author')}")
            logger.info(f"Content   :\n{article.get('content')[:500]}...\n")

    end_time = time.time()
    logger.info(f"[{datetime.now()}] Finished. Total time: {end_time - start_time:.2f} seconds")


def main():
    parser = argparse.ArgumentParser(description="RSS News Scraper")
    subparsers = parser.add_subparsers(dest="command")
    parser_list = subparsers.add_parser("list-news", help="List news items from a RSS source")
    parser_list.add_argument("--rss", required=True, help="RSS source name (e.g. yahoo)")
    parser_get = subparsers.add_parser("get-news", help="Get full content of a news article")
    parser_get.add_argument("--rss", required=True, help="RSS source name")
    parser_get.add_argument("--n", required=True, type=int, help="Index of the news item")
    parser_get_all = subparsers.add_parser("get-all-news", help="Get full content of all news article")
    parser_get_all.add_argument("--rss", required=True, help="RSS source name")

    args = parser.parse_args()

    if args.command == "list-news":
        list_news(args.rss)
    elif args.command == "get-news":
        get_news(args.rss, args.n)
    elif args.command == "get-all-news":
        get_all_news(args.rss)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
