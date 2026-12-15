# AGENTS.md

Django 5.2 app ("fna" = financial news analyzer): scrapes financial news RSS, translates articles to Chinese, and generates AI stock-impact analysis, surfaced through a `django-unfold` admin.

## Local run

Requirements: PostgreSQL (NOT SQLite), Docker, and Playwright's Chromium.

1. Isolated env (uv, does not touch system Python):
   `uv venv .venv --python 3.12 && source .venv/bin/activate`
2. `uv pip install -r requirements.txt` (includes `googlenewsdecoder` + `trafilatura` for the Google source and Yahoo `/m/` follow)
3. `python -m playwright install chromium` (macOS needs no `install-deps`)
4. `docker compose up -d` — starts `postgres:16` and auto-creates the `news_articles` table via `scripts/local/init.sql`
5. `.env` at repo root (gitignored) — `fna/settings.py` reads these via `python-decouple` and crashes on import if missing:
   `SECRET_KEY`, `DB_USER`, `DB_NAME`, `DB_PASSWORD`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `DEEPSEEK_API_KEY` (only if using DeepSeek), and `RSS_SCRAPER` (see below)
6. `python manage.py migrate` — creates Django's core tables (NOT `news_articles`)
7. `python manage.py runserver`

`news_articles` is `managed = False`, so `migrate` does NOT create it — it must exist first (the Docker `init.sql` handles this). The crawler fails on `.save()` if the table is missing.

## Switching the RSS source

`RSS_SCRAPER` (in `.env`, default `yahoo`) is comma-separated and supports multiple sources at once, e.g. `RSS_SCRAPER=yahoo,google`. Each value selects a scraper:
- `yahoo` — per-symbol feed (`^GSPC`), filtered to Yahoo-hosted `/article(s)/` and `/m/<uuid>/` pages. `/m/` pages are syndicated previews, so the scraper follows the "Continue Reading" link to the original publisher (Playwright + trafilatura); if that target is paywalled/blocked (e.g. Barron's) the item is skipped.
- `google` — Google News RSS (query `GOOGLE_NEWS_QUERY`, default `stock market OR finance`; capped at `GOOGLE_NEWS_MAX_ITEMS`, default `20`), resolves each `news.google.com` redirect via `googlenewsdecoder`, extracts with `trafilatura` (generic, works across publishers).

Dedup is layered: URLs are normalized (query/fragment stripped, e.g. Yahoo's `?.tsrc=rss`), plus a normalized-title similarity check and a content hash — so the same article from Yahoo and Google (or with slightly different URLs) is stored once. The old Yahoo URL (`https://finance.yahoo.com/rss/topstories`) returns 404 — do not restore it.

## Commands

- Dev server: `python manage.py runserver` — admin is at `/fna/`, not `/admin/` (`fna/urls.py`). Access via `http://localhost:8000/fna/`; `127.0.0.1` returns 400 (not in `ALLOWED_HOSTS`).
- Scrape/translate/analyze pipeline: `python manage.py crawler [--workers N]` (`webui/management/commands/crawler.py`).
- With placeholder API keys the crawler works through fetch → extract → dedup, then fails at the Groq/Gemini translation call with 401 (expected). Full runs need real keys.
- `fna.sh` is a production gunicorn deploy script with hardcoded paths (`/home/compusky/fna`, port `8200`, conda env `fna`); irrelevant for local dev.

## Architecture

- `webui/agent/run.py` — `Pipeline` runs one scraper per entry in `settings.RSS_SCRAPERS`, orchestrating fetch → extract → dedup (normalized URL + normalized-title similarity + content hash, plus in-run seen set) → translate → analyze → save.
- `webui/agent/rss_scraper.py` — `BaseRSSScraper` + `YahooFinanceScraper` + `GoogleNewsScraper` (`name` attr used for `source_name`), plus `normalize_url()`; each scraper built via `get_rss_scraper(name)`.
- `webui/agent/{translator,analyzer}.py` — pluggable providers via `settings.TRANSLATOR`/`settings.ANALYZER` (env-configurable, default "groq"). Translators: `groq`/`gemini`/`ollama`/`deepseek`/`libre`/`google`; analyzers: `groq`/`gemini`/`ollama`/`deepseek`. DeepSeek uses its OpenAI-compatible API (`deepseek-chat` by default, or `deepseek-reasoner`).
- No tests; `webui/views.py` is empty and there is no `webui/urls.py` — only the admin is routed.

## Gotchas

- `.gitignore` ignores `*.yaml`, `*.yml`, and `*.json` globally, so `docker-compose.yml` is NOT tracked by git. It still works locally.
- README's `mkdir .env` means "create a `.env` file", and `vi fna/setting.py` should be `fna/settings.py`.
- `translator.py`/`analyzer.py` import the deprecated `google.generativeai` at module load (harmless FutureWarning unless Gemini is selected).
