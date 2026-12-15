# run.py
import re
import threading
import hashlib
from difflib import SequenceMatcher
from datetime import timedelta
from webui.agent.rss_scraper import get_rss_scraper, normalize_url
from webui.agent.translator import get_translator
from webui.agent.analyzer import get_analyzer
from concurrent.futures import ThreadPoolExecutor
from webui.models import NewsArticles
import logging
from django.conf import settings
from django.utils.timezone import now

logger = logging.getLogger(__name__)


def normalize_title(title):
    """Lowercase and strip punctuation/whitespace for dedup comparison."""
    if not title:
        return ""
    t = title.lower()
    t = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def content_hash(content):
    c = re.sub(r"\s+", " ", (content or "").strip().lower())
    return hashlib.sha256(c.encode("utf-8")).hexdigest()


class Pipeline:
    def __init__(self, workers: int = 5, test: bool = False):
        self.rss_scrapers = [get_rss_scraper(name) for name in settings.RSS_SCRAPERS]
        self.translator = get_translator(settings.TRANSLATOR)
        self.ai_analyzer = get_analyzer(settings.ANALYZER)
        self.articles = []
        self.workers = workers
        self.tasks = []
        self.test = test
        self._seen_urls = set()
        self._seen_titles = set()
        self._seen_hashes = set()
        self._lock = threading.Lock()
        self.title_window_days = 90
        self.title_sim_threshold = 0.9

    def is_dup_url(self, url):
        if not url:
            return False
        return NewsArticles.objects.filter(source_url=url).exists()

    def is_dup_title(self, norm_title):
        if not norm_title:
            return False
        since = now() - timedelta(days=self.title_window_days)
        qs = NewsArticles.objects.filter(created_at__gte=since).values_list('title', flat=True)
        for raw in qs.iterator():
            nt = normalize_title(raw)
            if not nt:
                continue
            if nt == norm_title:
                return True
            if SequenceMatcher(None, nt, norm_title).ratio() >= self.title_sim_threshold:
                return True
        return False

    def run(self):
        for scraper in self.rss_scrapers:
            items = scraper.list_feed_items()
            logger.info(f"Source '{scraper.name}': {len(items)} items")
            for item in items:
                self.articles.append((scraper, item))
        if not self.articles:
            logger.info("No articles to process after fetching and filtering. Exiting run.")
            return
        if self.workers > 1:
            with ThreadPoolExecutor(max_workers=self.workers) as executor:
                for scraper, article in self.articles:
                    self.tasks.append(executor.submit(self.process_article, scraper, article))
        else:
            for scraper, article in self.articles:
                self.process_article(scraper, article)

    def process_article(self, scraper, article):
        logger.info(f"[{scraper.name}] Processing {article['link']}")
        logger.info("Extract content...")
        a2 = scraper.extract_article(article['link'])
        keys_to_check = ['content', 'author', 'title', 'url', 'published']
        if not a2:
            logger.warning(f"WARNING: Failed to extract content for '{article['title']}'. Skipping analysis.")
            return
        if not all(key in a2 for key in keys_to_check):
            logger.warning(f"WARNING: Failed to extract content for '{article['title']}'. Not all keys available. Skipping analysis.")
            logger.debug(a2)
            return
        logger.debug(a2)
        content = a2['content']
        author = a2['author']
        title = a2['title']
        url = normalize_url(a2['url'])
        published = a2['published'] or now()
        norm_title = normalize_title(title)
        c_hash = content_hash(content)
        # Dedup: skip if already seen this run or already stored in DB
        with self._lock:
            seen = (url in self._seen_urls) or (norm_title in self._seen_titles) or (c_hash in self._seen_hashes)
            self._seen_urls.add(url)
            if norm_title:
                self._seen_titles.add(norm_title)
            self._seen_hashes.add(c_hash)
        if seen:
            logger.info(f"Duplicate (already seen this run): {url}")
            return
        if not self.test and (self.is_dup_url(url) or self.is_dup_title(norm_title)):
            logger.info(f"Data exist for URL/title: {url}")
            return
        # Translate content
        logger.info("Translating article content to Chinese...")
        translated_content = self.translator.translate_text(content)
        translated_title = self.translator.translate_text(title)
        logger.debug(translated_content)
        logger.debug(translated_title)
        if not translated_content:
            logger.warning(f"Warning: Failed to translate content for '{title}'. Skipping analysis.")
            return
        # Analyze news impact
        logger.info("Analyzing news impact with AI...")
        analysis_result = self.ai_analyzer.analyze_news_impact(translated_title, translated_content)
        if analysis_result:
            if self.test:
                logger.info(f"url: {url}")
                logger.info(f"title: {title}")
                logger.info(f"published: {published}")
                logger.info(f"content: {content}")
                logger.info(f"cn_title: {translated_title}")
                logger.info(f"cn_content: {translated_content}")
                logger.info(f"Analysis:\n{analysis_result}")
            else:
                logger.info("Save to database...")
                a = NewsArticles(
                    title=title,
                    cn_title=translated_title,
                    original_content=content,
                    source_url=url,
                    source_name=scraper.name,
                    publish_date=published,
                    crawl_date=now(),
                    result=analysis_result,
                    translated_content=translated_content,
                    created_at=now(),
                    author=author,
                    translator=settings.TRANSLATOR,
                    analyzer=settings.ANALYZER,
                )
                try:
                    a.save()
                except Exception as e:
                    logger.error(e)
                logger.info("Save to database done.")
        else:
            logger.error(f"Failed to get analysis for '{article['title']}'.")


if __name__ == "__main__":
    p = Pipeline(test=True, workers=1)
    p.run()
