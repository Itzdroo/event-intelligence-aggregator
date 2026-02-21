"""Shared utilities for scraping, filtering, and dataset preparation."""

from __future__ import annotations

import logging
import re
import textwrap
from collections import Counter
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

import pandas as pd
from bs4 import BeautifulSoup, Tag
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from config import (
    AI_TOPIC_KEYWORDS,
    CONSOLE_TOP_N_EVENTS,
    CUSTOM_USER_AGENT,
    PREFERRED_LOCATION,
    SELENIUM_IMPLICIT_WAIT_SECONDS,
    SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS,
    SELENIUM_WAIT_SECONDS,
    TARGET_CITY_KEYWORDS,
)
from security import redact_sensitive_text

LOGGER = logging.getLogger(__name__)

DATE_PATTERNS = [
    re.compile(
        r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)"
        r"[a-z]*\s+\d{1,2}(?:,\s*\d{4})?\b",
        flags=re.IGNORECASE,
    ),
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(r"\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b"),
]

NAVIGATION_KEYWORDS = {
    "sign in",
    "sign up",
    "login",
    "register",
    "home",
    "about",
    "overview",
    "pricing",
    "privacy",
    "terms",
    "skip to",
    "skip to content",
    "skip navigation",
    "learn more",
    "read more",
    "menu",
    "help",
    "contact",
    "cookie",
    "next",
    "previous",
    "jobs",
    "careers",
}

JUNK_URL_HINTS = (
    "/privacy",
    "/terms",
    "/about",
    "/login",
    "/signup",
    "/sign-up",
    "/register",
    "/contact",
    "/help",
    "/support",
    "/careers",
    "/jobs",
    "/cookie",
    "/cookies",
)

EVENT_SIGNAL_PATTERNS = [
    re.compile(r"\bevents?\b", flags=re.IGNORECASE),
    re.compile(r"\bwebinars?\b", flags=re.IGNORECASE),
    re.compile(r"\bsessions?\b", flags=re.IGNORECASE),
    re.compile(r"\bworkshops?\b", flags=re.IGNORECASE),
    re.compile(r"\bconference\b", flags=re.IGNORECASE),
    re.compile(r"\bsummit\b", flags=re.IGNORECASE),
    re.compile(r"\bmeetup\b", flags=re.IGNORECASE),
]

EVENT_SECTION_HINTS = {
    "event",
    "events",
    "upcoming events",
    "webinar",
    "webinars",
    "session",
    "sessions",
    "workshop",
    "conference",
    "summit",
    "calendar",
}

GENERIC_NON_EVENT_KEYWORDS = {
    "blog",
    "article",
    "press release",
    "announcement",
    "newsroom",
    "case study",
    "product update",
    "documentation",
}

TRACKING_QUERY_HINTS = ("utm_", "fbclid", "gclid", "mc_", "trk", "ref")
ONLINE_TOKENS = ("online", "virtual", "webinar", "zoom", "livestream")

# Event Intelligence Engine scoring weights.
SOURCE_WEIGHTS = {
    "LinkedIn Events": 5,
    "Meetup": 5,
    "Eventbrite": 5,
    "Company Website": 4,
    "Unknown": 3,
}
# Lightweight keyword fallbacks when source labels vary in casing/format.
SOURCE_KEYWORD_FALLBACKS = {
    "linkedin": "LinkedIn Events",
    "meetup": "Meetup",
    "eventbrite": "Eventbrite",
}
DEFAULT_SOURCE_KEY = "Unknown"

KEYWORD_STRENGTH_WEIGHTS = {
    "artificial intelligence": 10,
    "machine learning": 10,
    "deep learning": 6,
    "nlp": 6,
    "computer vision": 6,
    "data science": 3,
    "analytics": 3,
}
WEAK_KEYWORD_PENALTIES = {
    "ai": -2,
    "ml": -2,
}
METADATA_MISSING_PENALTIES = {
    "title": 4,
    "date": 3,
    "link": 4,
}
LOCATION_WEIGHT_TARGET_CITY = 8
LOCATION_WEIGHT_ONLINE = 3
EVENT_TYPE_WEIGHTS = {
    "workshop": 6,
    "bootcamp": 6,
    "webinar": 4,
    "talk": 2,
    "session": 2,
}
DATE_WEIGHT_WITHIN_7_DAYS = 8
DATE_WEIGHT_WITHIN_30_DAYS = 5
DATE_WEIGHT_DEFAULT = 0
DISPLAY_URL_MAX_LENGTH = 60
DISPLAY_URL_PREFIX_LENGTH = 50


def create_webdriver(headless: bool = True) -> webdriver.Chrome:
    """Create a Chrome WebDriver with scraping-friendly defaults."""
    options = Options()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1920,1080")
    options.add_argument(f"--user-agent={CUSTOM_USER_AGENT}")

    driver = webdriver.Chrome(options=options)
    driver.set_page_load_timeout(SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS)
    driver.implicitly_wait(SELENIUM_IMPLICIT_WAIT_SECONDS)
    return driver


def fetch_dynamic_html(
    driver: webdriver.Chrome,
    url: str,
    wait_selector: str = "body",
) -> str | None:
    """Load a URL with Selenium and return rendered HTML safely."""
    try:
        driver.get(url)
        WebDriverWait(driver, SELENIUM_WAIT_SECONDS).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, wait_selector))
        )
        return driver.page_source
    except TimeoutException:
        LOGGER.warning("Timed out waiting for content: %s", url)
    except WebDriverException as exc:
        LOGGER.warning(
            "WebDriver error on %s: %s",
            redact_sensitive_text(url),
            redact_sensitive_text(exc),
        )
    return None


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def canonicalize_url(url: str) -> str:
    """Normalize links for deduplication by dropping tracking query params."""
    if not url:
        return ""
    parsed = urlparse(url.strip())
    if parsed.scheme and parsed.scheme not in ("http", "https"):
        return ""
    path = parsed.path.rstrip("/") or "/"
    query_parts = []
    if parsed.query:
        for item in parsed.query.split("&"):
            if not item:
                continue
            key = item.split("=")[0].lower()
            if any(key.startswith(hint) for hint in TRACKING_QUERY_HINTS):
                continue
            query_parts.append(item)
    return urlunparse(
        (parsed.scheme, parsed.netloc.lower(), path, parsed.params, "&".join(query_parts), "")
    )


def extract_date_from_text(value: str) -> str | None:
    text = clean_text(value)
    if not text:
        return None

    for pattern in DATE_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        parsed = pd.to_datetime(match.group(0), errors="coerce", utc=False)
        if pd.notna(parsed):
            return parsed.strftime("%Y-%m-%d")
    return None


def extract_time_datetime(container: Tag | None) -> str | None:
    if not container:
        return None
    time_tag = container.find("time")
    if not time_tag:
        return None

    datetime_value = time_tag.get("datetime") or time_tag.get_text(" ", strip=True)
    parsed = pd.to_datetime(datetime_value, errors="coerce", utc=False)
    if pd.notna(parsed):
        return parsed.strftime("%Y-%m-%d")
    return extract_date_from_text(time_tag.get_text(" ", strip=True))


def infer_location(value: str) -> str:
    text = clean_text(value).lower()
    if any(token in text for token in ONLINE_TOKENS):
        return "Online"
    if any(
        token in text
        for token in ("in person", "in-person", "onsite", "on-site", "venue", "address")
    ):
        return "In-Person"
    return "Unknown"


def is_online_event(location: str, context: str = "") -> bool:
    combined = clean_text(f"{location} {context}").lower()
    return any(token in combined for token in ONLINE_TOKENS)


def matches_target_city(*values: str) -> bool:
    merged = " ".join(clean_text(value).lower() for value in values if value)
    return any(city.lower() in merged for city in TARGET_CITY_KEYWORDS)


def is_navigation_or_ui_link(title: str, link: str) -> bool:
    clean_title = clean_text(title).lower()
    if not clean_title:
        return True
    if clean_title in NAVIGATION_KEYWORDS:
        return True
    if len(clean_title) < 4:
        return True
    if clean_title.startswith(("skip to", "back to", "go to")):
        return True
    if any(re.search(rf"\b{re.escape(keyword)}\b", clean_title) for keyword in NAVIGATION_KEYWORDS):
        return True
    if link and any(token in link.lower() for token in JUNK_URL_HINTS):
        return True
    if re.fullmatch(
        r"(overview|home|contact|privacy|terms|help|menu|learn more|read more)",
        clean_title,
    ):
        return True
    return False


def is_ai_related(title: str, context: str = "") -> bool:
    merged = f"{title} {context}".lower()
    return any(keyword.lower() in merged for keyword in AI_TOPIC_KEYWORDS)


def has_event_signal(value: str) -> bool:
    text = clean_text(value)
    if not text:
        return False
    if any(pattern.search(text) for pattern in EVENT_SIGNAL_PATTERNS):
        return True
    return extract_date_from_text(text) is not None


def looks_like_event(
    title: str,
    context: str = "",
    link: str = "",
    event_date: str | None = None,
) -> bool:
    merged = clean_text(f"{title} {context}").lower()
    link_lower = clean_text(link).lower()
    has_event_url = any(token in link_lower for token in ("event", "events", "webinar", "/e/"))
    return bool(event_date) or has_event_signal(merged) or has_event_url


def is_generic_non_event_page(title: str, context: str = "", link: str = "") -> bool:
    merged = clean_text(f"{title} {context}").lower()
    if not merged:
        return True

    has_generic_label = any(keyword in merged for keyword in GENERIC_NON_EVENT_KEYWORDS)
    if not has_generic_label:
        return False

    return not looks_like_event(title=title, context=context, link=link)


def page_has_event_sections(soup: BeautifulSoup) -> bool:
    """Best-effort check for identifiable event/webinar sections on company pages."""
    for node in soup.find_all(["h1", "h2", "h3", "h4", "section", "div"]):
        text = clean_text(node.get_text(" ", strip=True)).lower()
        attrs = f"{node.get('id', '')} {' '.join(node.get('class', []))}".lower()
        if any(hint in text for hint in EVENT_SECTION_HINTS):
            return True
        if any(hint in attrs for hint in EVENT_SECTION_HINTS):
            return True

    event_like_links = 0
    for anchor in soup.find_all("a", href=True):
        href = anchor.get("href", "").lower()
        text = clean_text(anchor.get_text(" ", strip=True))
        if any(token in href for token in ("event", "events", "webinar", "/e/")):
            event_like_links += 1
        elif has_event_signal(text):
            event_like_links += 1
        if event_like_links >= 3:
            return True
    return False


def rank_event(
    title: str,
    context: str = "",
    location: str = "",
    source: str = "",
    link: str = "",
    event_date: str | None = None,
) -> int:
    """Compute deterministic Event Intelligence score from weighted signals."""
    signals = (
        score_source_credibility(source=source),
        score_keyword_strength(title=title, context=context),
        score_location_relevance(location=location, context=context),
        score_event_type_signal(title=title),
        score_date_proximity(event_date=event_date),
        score_metadata_completeness(title=title, event_date=event_date, link=link),
    )
    return sum(signals)


def score_keyword_strength(title: str, context: str = "") -> int:
    """Score keyword relevance, rewarding strong terms and penalizing weak-only matches."""
    merged = clean_text(f"{title} {context}").lower()
    score = 0
    for keyword, weight in KEYWORD_STRENGTH_WEIGHTS.items():
        if keyword in merged:
            score += weight

    for keyword, penalty in WEAK_KEYWORD_PENALTIES.items():
        if re.search(rf"\b{re.escape(keyword)}\b", merged):
            score += penalty
    return score


def score_location_relevance(location: str, context: str = "") -> int:
    """
    Score location relevance.

    Priority is explicit city match first, then online signal.
    """
    merged = clean_text(f"{location} {context}")
    if matches_target_city(merged):
        return LOCATION_WEIGHT_TARGET_CITY
    if is_online_event(location=location, context=context):
        return LOCATION_WEIGHT_ONLINE
    return 0


def score_event_type_signal(title: str) -> int:
    """Score event type signal based on title text."""
    title_lower = clean_text(title).lower()
    matched_weights = [
        weight for token, weight in EVENT_TYPE_WEIGHTS.items() if token in title_lower
    ]
    if not matched_weights:
        return 0
    return max(matched_weights)


def score_date_proximity(event_date: str | None) -> int:
    """
    Score date proximity:
    - within 7 days: +8
    - within 30 days: +5
    - far future/unknown: +0
    """
    if not event_date:
        return DATE_WEIGHT_DEFAULT

    parsed = pd.to_datetime(event_date, errors="coerce")
    if pd.isna(parsed):
        return DATE_WEIGHT_DEFAULT

    today = pd.Timestamp.now().normalize()
    event_day = pd.Timestamp(parsed).normalize()
    day_delta = int((event_day - today).days)

    if 0 <= day_delta <= 7:
        return DATE_WEIGHT_WITHIN_7_DAYS
    if 0 <= day_delta <= 30:
        return DATE_WEIGHT_WITHIN_30_DAYS
    return DATE_WEIGHT_DEFAULT


def score_source_credibility(source: str) -> int:
    """Score source credibility with exact labels first, then robust fallbacks."""
    normalized_source = clean_text(source)
    if not normalized_source:
        return SOURCE_WEIGHTS[DEFAULT_SOURCE_KEY]

    if normalized_source in SOURCE_WEIGHTS:
        return SOURCE_WEIGHTS[normalized_source]

    source_lower = normalized_source.lower()
    for source_name, weight in SOURCE_WEIGHTS.items():
        if source_name.lower() in source_lower:
            return weight

    for source_keyword, source_name in SOURCE_KEYWORD_FALLBACKS.items():
        if source_keyword in source_lower:
            return SOURCE_WEIGHTS[source_name]

    if "website" in source_lower:
        return SOURCE_WEIGHTS["Company Website"]

    return SOURCE_WEIGHTS[DEFAULT_SOURCE_KEY]


def score_platform_credibility(source: str) -> int:
    """
    Backward-compatible alias.

    Prefer score_source_credibility for new usage.
    """
    return score_source_credibility(source=source)


def score_metadata_completeness(
    title: str,
    event_date: str | None,
    link: str,
) -> int:
    """Penalize events missing core metadata fields."""
    penalty = 0
    if not clean_text(title):
        penalty -= METADATA_MISSING_PENALTIES["title"]
    if not clean_text(event_date):
        penalty -= METADATA_MISSING_PENALTIES["date"]
    if not canonicalize_url(link):
        penalty -= METADATA_MISSING_PENALTIES["link"]
    return penalty


def normalize_title(title: str) -> str:
    normalized = clean_text(title).lower()
    normalized = re.sub(r"[^a-z0-9\s]", "", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def build_event_record(
    title: str,
    date: str | None,
    source: str,
    link: str,
    location: str,
    context: str = "",
) -> dict[str, Any]:
    return {
        "Event Title": clean_text(title),
        "Event Date": clean_text(date) if date else "",
        "Platform / Source": clean_text(source),
        "Event Link": canonicalize_url(link),
        "Location": clean_text(location) if location else "Unknown",
        "_context": clean_text(context),
    }


def extract_events_from_soup(
    soup: BeautifulSoup,
    base_url: str,
    source: str,
    href_keywords: list[str] | None = None,
    max_events: int = 150,
) -> list[dict[str, Any]]:
    """Generic anchor-based event extraction used by multiple scrapers."""
    events: list[dict[str, Any]] = []
    seen_links: set[str] = set()
    normalized_hints = [item.lower() for item in (href_keywords or [])]

    for anchor in soup.find_all("a", href=True):
        href = anchor.get("href", "").strip()
        if not href:
            continue

        full_link = canonicalize_url(urljoin(base_url, href))
        if not full_link or full_link in seen_links:
            continue

        if normalized_hints and not any(hint in full_link.lower() for hint in normalized_hints):
            continue

        title = clean_text(anchor.get_text(" ", strip=True) or anchor.get("aria-label", ""))
        if not title:
            continue

        if is_navigation_or_ui_link(title, full_link):
            continue

        container = anchor.find_parent(["article", "section", "li", "div"])
        context = ""
        if container:
            context = clean_text(" ".join(container.stripped_strings))
        if not context:
            context = title

        date = extract_time_datetime(container) or extract_date_from_text(context)
        location = infer_location(context)

        if not looks_like_event(title=title, context=context, link=full_link, event_date=date):
            continue

        if not is_ai_related(title, context):
            continue

        if is_generic_non_event_page(title=title, context=context, link=full_link):
            continue

        seen_links.add(full_link)
        events.append(build_event_record(title, date, source, full_link, location, context))
        if len(events) >= max_events:
            break

    return events


def events_to_dataframe(events: list[dict[str, Any]]) -> pd.DataFrame:
    """Apply filtering, ranking, and deduplication, then return final dataset."""
    columns = [
        "Event Title",
        "Event Date",
        "Platform / Source",
        "Event Link",
        "Location",
        "Rank Score",
    ]

    if not events:
        return pd.DataFrame(columns=columns)

    df = pd.DataFrame(events)
    # Backward compatibility with old key names.
    if "Event Date" not in df.columns and "Date" in df.columns:
        df["Event Date"] = df["Date"]

    for required in ("Event Title", "Event Date", "Platform / Source", "Event Link", "Location"):
        if required not in df.columns:
            df[required] = ""
        df[required] = df[required].fillna("").astype(str).map(clean_text)

    if "_context" not in df.columns:
        df["_context"] = ""
    df["_context"] = df["_context"].fillna("").astype(str)

    # 1) Base cleanup and junk removal.
    df["Event Link"] = df["Event Link"].map(canonicalize_url)
    df = df[(df["Event Title"] != "") & (df["Event Link"] != "")]
    df = df[
        ~df.apply(
            lambda row: is_navigation_or_ui_link(row["Event Title"], row["Event Link"]),
            axis=1,
        )
    ]

    # 2) Keep only AI/ML event-like entries.
    df = df[df.apply(lambda row: is_ai_related(row["Event Title"], row["_context"]), axis=1)]
    df = df[
        df.apply(
            lambda row: looks_like_event(
                title=row["Event Title"],
                context=row["_context"],
                link=row["Event Link"],
                event_date=row["Event Date"],
            ),
            axis=1,
        )
    ]

    # 3) Apply geography policy: keep online/virtual events globally, and
    # keep physical events only when tied to the configured preferred location.
    before_location_filter = len(df)
    df = df[
        df.apply(
            lambda row: (
                is_online_event(row["Location"], row["_context"])
                or matches_target_city(
                    row["Location"],
                    row["_context"],
                    row["Event Title"],
                    row["Event Link"],
                )
            ),
            axis=1,
        )
    ]
    removed_by_location = before_location_filter - len(df)
    LOGGER.info(
        "Removed %s events due to location mismatch (non-%s physical events).",
        removed_by_location,
        PREFERRED_LOCATION,
    )

    # 4) Score each event and drop low-quality residuals.
    df["Rank Score"] = df.apply(
        lambda row: rank_event(
            title=row["Event Title"],
            context=row["_context"],
            location=row["Location"],
            source=row["Platform / Source"],
            link=row["Event Link"],
            event_date=row["Event Date"],
        ),
        axis=1,
    )
    df["Rank Score"] = df["Rank Score"].astype(int)
    df = df[df["Rank Score"] > 0]

    if df.empty:
        return pd.DataFrame(columns=columns)

    # 5) Deduplicate by normalized title/link/date fingerprints.
    df["__dedupe_key"] = df.apply(
        lambda row: (
            normalize_title(row["Event Title"]),
            canonicalize_url(row["Event Link"]),
            row["Event Date"],
        ),
        axis=1,
    )

    df["__title_date"] = df.apply(
        lambda row: (normalize_title(row["Event Title"]), row["Event Date"]),
        axis=1,
    )

    # 6) Sort by score descending and date ascending for stability.
    df["__sort_date"] = pd.to_datetime(df["Event Date"], errors="coerce")
    df = df.sort_values(
        by=["Rank Score", "__sort_date"],
        ascending=[False, True],
        na_position="last",
    )
    df = df.drop_duplicates(subset="__dedupe_key", keep="first")
    df = df.drop_duplicates(subset="__title_date", keep="first")
    df = df.drop(columns=["__dedupe_key", "__title_date", "__sort_date"], errors="ignore")

    # 7) Format date for readable terminal/csv output.
    df["Event Date"] = df["Event Date"].map(format_event_date)
    df = df.drop(columns=["_context"], errors="ignore")

    return df[columns].reset_index(drop=True)


def format_event_date(value: str | None) -> str:
    text = clean_text(value)
    if not text:
        return ""
    parsed = pd.to_datetime(text, errors="coerce")
    if pd.isna(parsed):
        return text
    return parsed.strftime("%b %d, %Y")


def format_display_url(url: str) -> str:
    """
    Format URL for terminal display only.

    The stored dataset always keeps the full canonical URL unchanged.
    """
    value = clean_text(url)
    if len(value) <= DISPLAY_URL_MAX_LENGTH:
        return value

    parsed = urlparse(value)
    prefix = value[:DISPLAY_URL_PREFIX_LENGTH]

    # Preserve recognizable domain in the truncated output.
    if parsed.netloc and parsed.netloc not in prefix:
        base = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme else parsed.netloc
        if len(base) >= DISPLAY_URL_PREFIX_LENGTH:
            prefix = base[:DISPLAY_URL_PREFIX_LENGTH]
        else:
            remaining = DISPLAY_URL_PREFIX_LENGTH - len(base)
            prefix = f"{base}{(parsed.path or '')[:remaining]}"

    return f"{prefix}..."


def dataframe_to_pretty_table(df: pd.DataFrame, max_rows: int = 20) -> str:
    """Render a compact table preview for terminal output."""
    if df.empty:
        return "No events to display."

    preview = df.head(max_rows).copy()
    try:
        from tabulate import tabulate

        return tabulate(preview, headers="keys", tablefmt="github", showindex=False)
    except Exception:
        return preview.to_string(index=False)


def format_events_for_console(
    events: list[dict[str, Any]],
    top_n: int = CONSOLE_TOP_N_EVENTS,
    total_collected: int | None = None,
) -> str:
    """Render events as readable card blocks for terminal output."""
    if total_collected is None:
        total_collected = len(events)

    filtered_count = len(events)
    safe_top_n = max(0, int(top_n))
    visible_events = events[:safe_top_n] if safe_top_n else []

    source_counts = Counter()
    for event in events:
        source = clean_text(str(event.get("Platform / Source", "") or ""))
        source_counts[source or "Unknown"] += 1

    source_summary = ", ".join(f"{source}={count}" for source, count in source_counts.most_common())
    width = 96
    separator = "=" * width
    card_separator = "-" * width

    lines: list[str] = [
        separator,
        "EVENT INTELLIGENCE AGGREGATOR - CURATED EVENTS",
        separator,
        f"Total events collected : {total_collected}",
        f"Events after filtering : {filtered_count}",
        f"Data source summary    : {source_summary or 'N/A'}",
        f"Showing top events     : {len(visible_events)} / {filtered_count} (top_n={safe_top_n})",
        separator,
    ]

    if not visible_events:
        lines.append("No events available for display.")
        lines.append(separator)
        return "\n".join(lines)

    def wrap_text(value: str, content_width: int) -> list[str]:
        wrapped = textwrap.wrap(
            clean_text(value),
            width=max(20, content_width),
            break_long_words=False,
            break_on_hyphens=False,
        )
        return wrapped or [""]

    for index, event in enumerate(visible_events, start=1):
        title = clean_text(str(event.get("Event Title", "") or "Untitled Event"))
        date = clean_text(str(event.get("Event Date", "") or "Unknown"))
        source = clean_text(str(event.get("Platform / Source", "") or "Unknown"))
        location = clean_text(str(event.get("Location", "") or "Unknown"))
        link = clean_text(str(event.get("Event Link", "") or ""))
        display_link = format_display_url(link)
        score = clean_text(str(event.get("Rank Score", "") or ""))

        lines.append(card_separator)
        title_lines = wrap_text(title, content_width=width - 18)
        lines.append(f"[{index}] Event Title : {title_lines[0]}")
        for continuation in title_lines[1:]:
            lines.append(f"{' ' * 18}{continuation}")

        lines.append(f"{' ' * 4}Event Date  : {date}")
        lines.append(f"{' ' * 4}Source      : {source}")
        lines.append(f"{' ' * 4}Location    : {location}")
        if score:
            lines.append(f"{' ' * 4}Rank / Score: {score}")

        lines.append(f"{' ' * 4}Event Link  :")
        for link_line in wrap_text(display_link, content_width=width - 8):
            lines.append(f"{' ' * 8}{link_line}")

    lines.append(card_separator)
    return "\n".join(lines)
