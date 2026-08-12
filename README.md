# Resumable Product Catalog Crawler

A production-oriented, synchronous Python crawler for structured automotive product catalogs. It demonstrates durable crawl state, safe recovery, conservative request scheduling, browser-assisted collection, protection-page detection, and deterministic JSON/XLSX exports.

This repository contains source code and synthetic test fixtures only. It does **not** include collected data, browser sessions, credentials, proxies, logs, databases, or captured pages.

## Purpose

Long-running collection is less about parsing one page and more about operating safely for days: discovering related records, surviving restarts, preventing duplicate workers, distinguishing missing products from transient failures, and resuming without repeating successful work. This crawler treats those concerns as first-class engineering problems.

## Architecture

- **Domain models** — typed product, application, and channel-state records.
- **Parsing layer** — transforms catalog HTML into product metadata, dimensions, image links, vehicle applications, and related articles.
- **Durable queue** — SQLite lifecycle states: `pending`, `in_progress`, `done`, `missing`, and `failed`.
- **Collection clients** — synchronous `requests` and persistent Selenium/Firefox modes.
- **Safety controls** — single-instance locking, global and per-channel pacing, canary requests, persistent cooldowns, subnet-aware proxy quarantine, and protection-page handling.
- **Recovery** — interrupted `in_progress` records return to the queue; completed and missing records are not fetched again.
- **Exports** — atomic canonical JSON plus a flattened XLSX reporting view generated with `openpyxl`.

## Engineering highlights

- One worker provides predictable ordering and conservative load.
- SQLite transactions make progress restart-safe and observable.
- Infrastructure cooldowns do not consume product attempts.
- HTTP 404 becomes terminal `missing` state and still counts toward pacing.
- HTTP 403/429 and visible challenge markers trigger quarantine rather than aggressive retries.
- Protection evidence may be stored locally for operator review but is excluded from Git.
- Proxy credentials are not emitted in channel labels or health records.
- Tests use synthetic HTML and local mock servers; they never contact the catalog website.

## Requirements

- Windows 10/11 (the single-instance lock currently uses `msvcrt`)
- Python 3.11+
- Mozilla Firefox for browser-assisted mode

## Installation

```powershell
git clone <repository-url>
cd <repository-directory>
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Optional credentials belong in a local `.env` file:

```powershell
Copy-Item .env.example .env
```

Optional proxies belong in a local `proxies.txt`. See `proxies.example.txt` for accepted formats. Both real files remain untracked.

## Safe example run

Start with a small sample that you are authorized to access:

```powershell
python .\frenkit_parser.py `
  --firefox `
  --firefox-profile .\firefox_profile `
  --env-file .\.env `
  --state .\output\crawl_state.sqlite3 `
  --json .\output\products.json `
  --articles-json .\output\discovered_articles.json `
  --log .\output\crawler.log `
  --protection-dir .\output\protection `
  --limit 10 `
  --concurrency 1 `
  --skip-xlsx
```

Generate XLSX later without network access:

```powershell
python .\frenkit_parser.py --export-only `
  --state .\output\crawl_state.sqlite3 `
  --json .\output\products.json `
  --xlsx .\output\products.xlsx
```

Use `python .\frenkit_parser.py --help` for all options. Production deployments should pass explicit values and keep machine-specific launchers outside Git.

## Testing without target-site requests

```powershell
python -m compileall -q frenkit_parser.py xlsx_export.py tests
python -m unittest discover -s tests -v
```

The tests cover parsing, SQLite resume behavior, retry accounting, cooldown handling, proxy parsing, challenge-cookie extraction, and local HTTP response handling.

## Output format

Canonical JSON uses nested product objects. This synthetic example contains no collected data:

```json
{
  "article": "EXAMPLE-001",
  "name": "Example component kit",
  "characteristics": {"diameter_mm": "00.0"},
  "image_urls": ["https://example.invalid/image.jpg"],
  "applications": [{
    "diameter": "00",
    "version": "Example version",
    "brand": "Example brand",
    "model": "Example model",
    "type": "Example type",
    "date": "2000-2001",
    "notes": "Synthetic example"
  }],
  "related_articles": ["EXAMPLE-002"],
  "price": "",
  "currency": "",
  "product_url": "https://example.invalid/products/EXAMPLE-001",
  "source_url": "https://example.invalid"
}
```

XLSX flattens product fields and aggregates application values for reporting; JSON remains canonical.

## Repository hygiene

The strict `.gitignore` excludes collected data, SQLite state, logs, browser profiles, cookies, sessions, proxies, credentials, protection evidence, downloaded documents, caches, local launchers, and editor settings. Keep those artifacts outside source control even in private forks.

## Limitations

- Reliability is prioritized over throughput; collection is intentionally synchronous.
- Firefox/Selenium upgrades can require operator attention.
- Upstream markup changes require parser maintenance.
- XLSX is a flattened view of the nested JSON model.
- The process lock is currently Windows-specific.

## Responsible use

Use this software only for websites and data you are authorized to access. Review applicable terms, robots guidance, law, and data-protection requirements. Configure conservative limits, stop on access-control or protection signals, and never use this project to bypass authentication, CAPTCHA, rate limits, or other technical controls.

Frenkit is a trademark of its respective owner. This independent portfolio project is not affiliated with or endorsed by Frenkit. No third-party content or collected dataset is distributed here.
