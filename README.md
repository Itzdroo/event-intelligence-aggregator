# Event Intelligence Aggregator

Event Intelligence Aggregator is a Python automation project that discovers AI and Machine Learning webinars/events from multiple platforms, normalizes the data, ranks event relevance, and exports a curated dataset.

## Project Purpose

This project is designed as a portfolio-grade automation workflow for market intelligence and event discovery. It demonstrates:

- Multi-source web scraping for dynamic and static pages
- AI/ML relevance filtering
- Link/title deduplication
- Lightweight event ranking logic
- Dataset generation for downstream analytics

## Tech Stack

- Python 3.10+
- Selenium WebDriver (dynamic pages)
- BeautifulSoup (HTML parsing)
- Requests (static fetches)
- Pandas (data cleaning and CSV export)
- Tabulate (pretty terminal tables)
- python-dotenv (environment variable management)

## Sources Scraped

- Meetup AI/ML search pages
- Eventbrite AI/ML searches
- LinkedIn Events search pages (manual login flow supported via Selenium)
- Selenium-rendered company event pages from `.env` configuration

## Output Schema

The generated `events_dataset.csv` includes:

- `Event Title`
- `Event Date` (if detected)
- `Platform / Source`
- `Event Link`
- `Location` (`Online`, `In-Person`, or `Unknown`)
- `Rank Score`

## Ranking Logic

Events are scored using weighted quality signals:

- Source credibility (`LinkedIn Events`, `Meetup`, `Eventbrite`, `Company Website`)
- Strong keyword matches in title/context (for example `artificial intelligence`, `machine learning`)
- Weak keyword penalties for low-signal shorthand-only matches (`ai`, `ml`)
- Event type signal from title (`workshop`, `webinar`, `bootcamp`, etc.)
- Date proximity bonus for near-term events
- Location relevance signal (`Online` or preferred city)
- Metadata completeness penalties when title/date/link are missing

Higher `Rank Score` indicates stronger confidence that the item is a relevant AI/ML event.

## Filtering Logic

Before ranking, the pipeline performs strict cleanup:

- Removes navigation/junk links (`Skip to`, `Home`, `Overview`, `Contact`, `Privacy`, `Terms`, etc.)
- Keeps only AI/ML related links
- Keeps only links that look like real events (event/webinar/session/date patterns)
- For company pages, requires identifiable event sections before extraction
- Deduplicates by normalized title, canonical link, and date

After filtering, entries are scored and sorted by `Rank Score` descending.

## Example Output

Terminal preview and CSV use this schema:

```text
| Event Title                          | Event Date    | Platform / Source | Event Link                         | Location  |   Rank Score |
|--------------------------------------|---------------|-------------------|------------------------------------|-----------|--------------|
| AI Summit 2026                       | Mar 14, 2026  | Meetup            | https://www.meetup.com/.../events/ | In-Person |           16 |
| Machine Learning Webinar for Teams   | Apr 03, 2026  | Eventbrite        | https://www.eventbrite.com/e/...   | Online    |           15 |
```

## Project Structure

```text
event-intelligence-aggregator/
|-- .env.example
|-- .gitignore
|-- main.py
|-- config.py
|-- utils.py
|-- event_scraper.py
|-- requirements.txt
|-- README.md
`-- scrapers/
    |-- __init__.py
    |-- meetup_scraper.py
    |-- eventbrite_scraper.py
    |-- linkedin_scraper.py
    `-- company_scraper.py
```

## How to Run

1. Install dependencies:

```bash
pip install -r requirements.txt
```

2. Create a local `.env` file:

```bash
cp .env.example .env
```

3. Edit `.env` and set your values:

```dotenv
LINKEDIN_EMAIL=your_email_here
LINKEDIN_PASSWORD=your_password_here
PREFERRED_LOCATION=Bengaluru
KEYWORDS=Artificial Intelligence,Machine Learning
TARGET_SITES=meetup,eventbrite,linkedin,company
COMPANY_LIST=company_a,company_b

COMPANY_COMPANY_A_NAME=Company A
COMPANY_COMPANY_A_URL=https://company-a.example/events
COMPANY_COMPANY_A_HREF_KEYWORDS=event,events,webinar,conference,ai,ml

COMPANY_COMPANY_B_NAME=Company B
COMPANY_COMPANY_B_URL=https://company-b.example/events
COMPANY_COMPANY_B_HREF_KEYWORDS=event,events,webinar,conference,ai,ml
```

4. Run the scraper:

```bash
python main.py
```

5. Check output:

- `events_dataset.csv` in the project root

## LinkedIn Manual Login Flow

LinkedIn often blocks anonymous browsing. The scraper now tries env credentials first, then falls back to manual login:

1. Keep browser UI mode enabled in `config.py` by leaving `USE_HEADLESS_BROWSER = False`.
2. Set `LINKEDIN_EMAIL` and `LINKEDIN_PASSWORD` in `.env` for automatic login attempts.
3. Run `python main.py`.
4. If automatic login is blocked or credentials are missing, the script waits for manual authentication in the opened browser.
5. For each keyword, it opens the Events results flow, scrolls lazy-loaded cards, and extracts titles/dates/links/locations.

The LinkedIn module uses explicit Selenium waits for load/search/filter/result transitions and avoids brittle class selectors by preferring semantic attributes/roles.

## Configuration (.env)

`config.py` is the central interface that loads environment variables via `python-dotenv`.

Supported `.env` variables:

- `LINKEDIN_EMAIL`
- `LINKEDIN_PASSWORD`
- `PREFERRED_LOCATION`
- `KEYWORDS` (comma-separated)
- `TARGET_SITES` (comma-separated)
- `COMPANY_LIST` (comma-separated company IDs, for example `company_a,company_b`)
- `COMPANY_<ID>_URL` (required for each company ID in `COMPANY_LIST`)
- `COMPANY_<ID>_NAME` (optional display name)
- `COMPANY_<ID>_HREF_KEYWORDS` (optional comma-separated extraction hints)

Behavior:

- `KEYWORDS` controls search keyword generation across platforms.
- `PREFERRED_LOCATION` controls physical-event location filtering.
- `TARGET_SITES` controls which scrapers run. Supported values: `meetup`, `eventbrite`, `linkedin`, `company`.
- `COMPANY_LIST` controls which company scrapers run when `company` is enabled in `TARGET_SITES`.
- Company pages are loaded with Selenium and parsed only after rendered content is available.
- A single Selenium WebDriver instance is reused across LinkedIn and company scraping.
- Missing/invalid env values fail gracefully with clear startup errors.
- Defaults are applied where appropriate when vars are omitted.

## Security Notes

- Never commit real credentials to source control.
- Keep secrets only in local `.env` files (already excluded via `.gitignore`).
- Share `.env.example` as the safe template for teammates.

## Error Handling Included

- Selenium page load and wait timeouts
- Missing/empty elements during extraction
- Company page rendering fallbacks and no-events-found handling
- LinkedIn auth/login detection and manual login timeout handling
- Source-level exception handling so one scraper failure does not stop the run

## Notes

- LinkedIn extraction depends on successful auth (automatic credential login or manual fallback).
- Site markup changes over time; selectors and URL patterns in each scraper module are easy to update.
- Run logs include raw event count, filtered event count, and top ranked table preview.
