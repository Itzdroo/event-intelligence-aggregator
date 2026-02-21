"""Central environment-driven configuration for the Event Intelligence Aggregator."""

from __future__ import annotations

import os
import re
from urllib.parse import quote_plus

try:
    from dotenv import load_dotenv
except ImportError as exc:  # pragma: no cover
    raise RuntimeError(
        "Missing dependency 'python-dotenv'. Install project dependencies with "
        "`pip install -r requirements.txt`."
    ) from exc

load_dotenv()

DEFAULT_KEYWORDS = ["Artificial Intelligence", "Machine Learning"]
DEFAULT_TARGET_SITES = ["meetup", "eventbrite", "linkedin", "company"]
DEFAULT_COMPANY_HREF_KEYWORDS = ["event", "events", "webinar", "conference", "summit"]
SUPPORTED_TARGET_SITES = ("meetup", "eventbrite", "linkedin", "company")
TARGET_SITE_ALIASES = {
    "meetup": "meetup",
    "eventbrite": "eventbrite",
    "linkedin": "linkedin",
    "linkedin events": "linkedin",
    "company": "company",
    "companies": "company",
    "company pages": "company",
    "company sites": "company",
    "websites": "company",
}
LOCATION_ALIASES = {
    "bengaluru": ["bangalore"],
    "bangalore": ["bengaluru"],
}


def _get_env(name: str, default: str = "") -> str:
    return str(os.getenv(name, default) or "").strip()


def _dedupe_preserve_order(values: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = value.strip()
        if not normalized:
            continue
        key = normalized.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(normalized)
    return deduped


def _parse_csv_env(
    name: str,
    default: list[str],
    *,
    allow_empty_when_set: bool = False,
) -> list[str]:
    raw_value = os.getenv(name)
    if raw_value is None:
        return list(default)

    parsed = [item.strip() for item in str(raw_value).split(",") if item.strip()]
    if parsed:
        return _dedupe_preserve_order(parsed)
    if allow_empty_when_set:
        return []
    return list(default)


def _normalize_target_site(value: str) -> str:
    cleaned = value.strip().lower().replace("_", " ").replace("-", " ")
    if cleaned in TARGET_SITE_ALIASES:
        return TARGET_SITE_ALIASES[cleaned]

    if "linkedin.com" in cleaned or "linkedin" in cleaned:
        return "linkedin"
    if "eventbrite.com" in cleaned or "eventbrite" in cleaned:
        return "eventbrite"
    if "meetup.com" in cleaned or "meetup" in cleaned:
        return "meetup"
    if "company" in cleaned or "website" in cleaned:
        return "company"
    return ""


def _build_eventbrite_keyword_slug(keyword: str) -> str:
    return quote_plus(keyword).replace("+", "-").lower()


def _build_location_keywords(preferred_location: str) -> list[str]:
    if not preferred_location:
        return []

    location = preferred_location.strip().lower()
    candidates = [location]

    if "," in location:
        candidates.extend(part.strip() for part in location.split(",") if part.strip())

    compacted = location.replace(" ", "")
    if compacted and compacted != location:
        candidates.append(compacted)

    for alias in LOCATION_ALIASES.get(location, []):
        candidates.append(alias)

    return _dedupe_preserve_order(candidates)


def _expand_ai_topic_keywords(values: list[str]) -> list[str]:
    expanded = [value.lower() for value in values]
    lowered = {value.lower() for value in values}
    if "artificial intelligence" in lowered:
        expanded.append("ai")
    if "machine learning" in lowered:
        expanded.append("ml")
    return _dedupe_preserve_order(expanded)


def _to_env_key_token(value: str) -> str:
    token = re.sub(r"[^a-zA-Z0-9]+", "_", value).strip("_")
    return token.upper()


def _resolve_company_event_pages(company_entries: list[str]) -> tuple[list[dict], list[str]]:
    pages: list[dict] = []
    errors: list[str] = []
    seen_urls: set[str] = set()

    for company in company_entries:
        slug = _to_env_key_token(company)
        if not slug:
            continue

        url_key = f"COMPANY_{slug}_URL"
        name_key = f"COMPANY_{slug}_NAME"
        hints_key = f"COMPANY_{slug}_HREF_KEYWORDS"

        url = _get_env(url_key)
        if not url:
            errors.append(
                f"{url_key} is required for COMPANY_LIST entry '{company}'."
            )
            continue
        if not url.lower().startswith(("http://", "https://")):
            errors.append(
                f"{url_key} must be a valid http/https URL (got '{url}')."
            )
            continue

        name = _get_env(name_key, company.replace("_", " ").replace("-", " ").title())
        href_keywords = _parse_csv_env(hints_key, DEFAULT_COMPANY_HREF_KEYWORDS)

        normalized_url = url.strip().rstrip("/")
        if normalized_url in seen_urls:
            continue
        seen_urls.add(normalized_url)

        pages.append(
            {
                "name": name,
                "url": normalized_url,
                "href_keywords": href_keywords,
            }
        )

    return pages, errors


# Required environment variables requested for production-style configuration.
LINKEDIN_EMAIL = _get_env("LINKEDIN_EMAIL")
LINKEDIN_PASSWORD = _get_env("LINKEDIN_PASSWORD")
PREFERRED_LOCATION = _get_env("PREFERRED_LOCATION", "Bengaluru")
KEYWORDS = _parse_csv_env("KEYWORDS", DEFAULT_KEYWORDS, allow_empty_when_set=True)
COMPANY_LIST = _parse_csv_env("COMPANY_LIST", [], allow_empty_when_set=True)

_raw_target_sites = _parse_csv_env(
    "TARGET_SITES",
    DEFAULT_TARGET_SITES,
    allow_empty_when_set=True,
)
TARGET_SITES: list[str] = []
INVALID_TARGET_SITES: list[str] = []
for site in _raw_target_sites:
    normalized = _normalize_target_site(site)
    if not normalized:
        INVALID_TARGET_SITES.append(site)
        continue
    if normalized not in TARGET_SITES:
        TARGET_SITES.append(normalized)

_TARGET_SITES_SET = set(TARGET_SITES)

COMPANY_EVENT_PAGES, COMPANY_CONFIG_ERRORS = _resolve_company_event_pages(COMPANY_LIST)

# Public helper for orchestration layers.
def is_target_site_enabled(site_name: str) -> bool:
    normalized = _normalize_target_site(site_name)
    return bool(normalized and normalized in _TARGET_SITES_SET)


OUTPUT_CSV_PATH = "events_dataset.csv"
CONSOLE_TOP_N_EVENTS = 20
ENABLE_LINKEDIN_SCRAPING = is_target_site_enabled("linkedin")

# Core topic matching for filtering event relevance.
AI_TOPIC_KEYWORDS = _expand_ai_topic_keywords(KEYWORDS or DEFAULT_KEYWORDS)

# Required ranking priority from the project brief.
RANKING_KEYWORDS = [keyword for keyword in KEYWORDS[:5]] or DEFAULT_KEYWORDS

# Source-specific URLs.
MEETUP_SEARCH_URLS = [
    f"https://www.meetup.com/find/?keywords={quote_plus(keyword)}"
    for keyword in (KEYWORDS or DEFAULT_KEYWORDS)
]

EVENTBRITE_SEARCH_URLS = [
    f"https://www.eventbrite.com/d/online/{_build_eventbrite_keyword_slug(keyword)}--events/"
    for keyword in (KEYWORDS or DEFAULT_KEYWORDS)
]

LINKEDIN_SEARCH_URLS = [
    f"https://www.linkedin.com/events/search/?keywords={quote_plus(keyword)}"
    for keyword in (KEYWORDS or DEFAULT_KEYWORDS)
]
LINKEDIN_HOME_URL = "https://www.linkedin.com/"
LINKEDIN_FEED_URL = "https://www.linkedin.com/feed/"
LINKEDIN_SEARCH_KEYWORDS = list(KEYWORDS or DEFAULT_KEYWORDS)

# LinkedIn frequently blocks anonymous event browsing. When enabled, the scraper
# waits for login (credential-based first, then manual fallback).
LINKEDIN_LOGIN_REQUIRED = True
LINKEDIN_MANUAL_LOGIN_TIMEOUT_SECONDS = 240
LINKEDIN_HUMAN_DELAY_RANGE_SECONDS = (2, 5)
LINKEDIN_SCROLL_MAX_ROUNDS = 10

# City targeting for physical event filtering.
TARGET_CITY_KEYWORDS = _build_location_keywords(PREFERRED_LOCATION)

# Company pages are resolved dynamically from COMPANY_LIST + COMPANY_<ID>_* env vars.

# Scraping limits and timeouts.
DEFAULT_MAX_EVENTS_PER_SOURCE = 150
REQUEST_TIMEOUT_SECONDS = 20
SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS = 30
SELENIUM_WAIT_SECONDS = 15
SELENIUM_IMPLICIT_WAIT_SECONDS = 3

# Browser behavior.
# Keep this disabled when using manual LinkedIn login.
USE_HEADLESS_BROWSER = False
CUSTOM_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

CONFIG_WARNINGS: list[str] = []
CONFIG_ERRORS: list[str] = []

if not KEYWORDS:
    CONFIG_ERRORS.append(
        "KEYWORDS is empty. Provide a comma-separated list in .env (example: KEYWORDS=Artificial Intelligence,Machine Learning)."
    )

if not TARGET_SITES:
    CONFIG_ERRORS.append(
        "TARGET_SITES is empty. Provide at least one site in .env (supported: meetup,eventbrite,linkedin,company)."
    )

if INVALID_TARGET_SITES:
    CONFIG_ERRORS.append(
        "TARGET_SITES contains unsupported values: "
        + ", ".join(INVALID_TARGET_SITES)
        + ". Supported values: "
        + ", ".join(SUPPORTED_TARGET_SITES)
        + "."
    )

if is_target_site_enabled("company") and not COMPANY_LIST:
    CONFIG_ERRORS.append(
        "COMPANY_LIST is required when TARGET_SITES includes 'company'. "
        "Use a comma-separated list (example: COMPANY_LIST=company_a,company_b)."
    )

if is_target_site_enabled("company") and COMPANY_CONFIG_ERRORS:
    CONFIG_ERRORS.extend(COMPANY_CONFIG_ERRORS)

if not TARGET_CITY_KEYWORDS:
    CONFIG_ERRORS.append(
        "PREFERRED_LOCATION is empty. Set PREFERRED_LOCATION in .env (example: Bengaluru)."
    )

if LINKEDIN_EMAIL and not LINKEDIN_PASSWORD:
    CONFIG_ERRORS.append("LINKEDIN_PASSWORD is required when LINKEDIN_EMAIL is set.")
if LINKEDIN_PASSWORD and not LINKEDIN_EMAIL:
    CONFIG_ERRORS.append("LINKEDIN_EMAIL is required when LINKEDIN_PASSWORD is set.")

if is_target_site_enabled("linkedin") and not (LINKEDIN_EMAIL and LINKEDIN_PASSWORD):
    CONFIG_WARNINGS.append(
        "LinkedIn credentials are missing in .env. LinkedIn scraper will use manual login in the browser."
    )


def validate_configuration() -> None:
    """Raise a clear, aggregated error for invalid environment configuration."""
    if not CONFIG_ERRORS:
        return
    formatted = "\n".join(f"- {message}" for message in CONFIG_ERRORS)
    raise ValueError(f"Invalid configuration:\n{formatted}")
