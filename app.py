"""Streamlit UI for the Event Intelligence Aggregator."""

from __future__ import annotations

import html
import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable
from urllib.parse import quote_plus, urlparse

import pandas as pd
import streamlit as st

import utils
from config import (
    COMPANY_EVENT_PAGES,
    CONFIG_WARNINGS,
    DEFAULT_KEYWORDS,
    KEYWORDS,
    LINKEDIN_EMAIL,
    LINKEDIN_PASSWORD,
    LOCATION_ALIASES,
    OUTPUT_CSV_PATH,
    PREFERRED_LOCATION,
    TARGET_SITES,
    USE_HEADLESS_BROWSER,
)
from scrapers import (
    scrape_company_pages,
    scrape_eventbrite,
    scrape_linkedin_events,
    scrape_meetup,
)
from security import redact_sensitive_text
from utils import create_webdriver, events_to_dataframe

LOGGER = logging.getLogger(__name__)

PLATFORM_LABEL_TO_KEY = {
    "LinkedIn": "linkedin",
    "Meetup": "meetup",
    "Eventbrite": "eventbrite",
    "Company Websites": "company",
}
PLATFORM_KEY_TO_LABEL = {value: key for key, value in PLATFORM_LABEL_TO_KEY.items()}
PLATFORM_KEY_TO_BADGE = {
    "linkedin": "LI",
    "meetup": "MU",
    "eventbrite": "EB",
    "company": "CW",
    "unknown": "SRC",
}

COMMON_LOCATIONS = [
    "Remote",
    "San Francisco, CA",
    "New York, NY",
    "Seattle, WA",
    "Austin, TX",
    "Boston, MA",
    "London",
    "Bengaluru",
]

EVENT_TYPE_LOOKUP = [
    ("webinar", "webinar", "Webinar"),
    ("workshop", "workshop", "Workshop"),
    ("conference", "conference", "Conference"),
    ("summit", "conference", "Summit"),
    ("bootcamp", "workshop", "Bootcamp"),
    ("meetup", "meetup", "Meetup"),
]

StatusCallback = Callable[[str, float], None]
RESULTS_COLUMNS = [
    "Event Title",
    "Event Date",
    "Platform / Source",
    "Event Link",
    "Location",
    "Rank Score",
]


@dataclass(frozen=True)
class AggregationInput:
    """Runtime filters selected from the UI."""

    keywords: list[str]
    location: str
    platforms: list[str]
    company_domains: list[str]


@dataclass
class AggregationResult:
    """Container for scraper output, ranked DataFrame, and non-fatal warnings."""

    df: pd.DataFrame
    raw_events: list[dict]
    warnings: list[str]


def _dedupe_preserve_order(values: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = str(value or "").strip()
        if not normalized:
            continue
        key = normalized.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(normalized)
    return deduped


def parse_keywords(raw_keywords: str) -> list[str]:
    """Parse comma-separated keywords from text input."""
    parsed = [item.strip() for item in raw_keywords.split(",") if item.strip()]
    keywords = _dedupe_preserve_order(parsed)
    return keywords or list(KEYWORDS or DEFAULT_KEYWORDS)


def expand_ai_topic_keywords(values: list[str]) -> list[str]:
    """Mirror config keyword expansion so UI filters remain consistent with pipeline logic."""
    expanded = [value.lower() for value in values]
    lowered = {value.lower() for value in values}
    if "artificial intelligence" in lowered:
        expanded.append("ai")
    if "machine learning" in lowered:
        expanded.append("ml")
    return _dedupe_preserve_order(expanded)


def build_location_keywords(preferred_location: str) -> list[str]:
    """Build location aliases for city matching."""
    location = str(preferred_location or "").strip().lower()
    if not location:
        return []

    values = [location]
    if "," in location:
        values.extend(part.strip() for part in location.split(",") if part.strip())

    compacted = location.replace(" ", "")
    if compacted and compacted != location:
        values.append(compacted)

    for alias in LOCATION_ALIASES.get(location, []):
        values.append(alias)

    return _dedupe_preserve_order(values)


def build_meetup_urls(keywords: list[str]) -> list[str]:
    return [f"https://www.meetup.com/find/?keywords={quote_plus(keyword)}" for keyword in keywords]


def build_eventbrite_urls(keywords: list[str]) -> list[str]:
    urls: list[str] = []
    for keyword in keywords:
        slug = quote_plus(keyword).replace("+", "-").lower()
        urls.append(f"https://www.eventbrite.com/d/online/{slug}--events/")
    return urls


def infer_platform_key(source: str) -> str:
    lowered = str(source or "").lower()
    if "linkedin" in lowered:
        return "linkedin"
    if "meetup" in lowered:
        return "meetup"
    if "eventbrite" in lowered:
        return "eventbrite"
    if "website" in lowered or "company" in lowered:
        return "company"
    return "unknown"


def infer_event_type(title: str) -> tuple[str, str]:
    lowered = str(title or "").lower()
    for token, css_class, label in EVENT_TYPE_LOOKUP:
        if token in lowered:
            return css_class, label
    return "general", "General"


def build_company_domain_map() -> dict[str, list[dict]]:
    """Group configured company pages by URL domain."""
    domain_map: dict[str, list[dict]] = {}
    for page in COMPANY_EVENT_PAGES:
        url = str(page.get("url", "")).strip()
        if not url:
            continue
        domain = urlparse(url).netloc.lower()
        if not domain:
            continue
        domain_map.setdefault(domain, []).append(page)
    return domain_map


def list_company_domains() -> list[str]:
    return _dedupe_preserve_order(list(build_company_domain_map().keys()))


@contextmanager
def temporary_runtime_filters(keywords: list[str], location: str):
    """
    Apply UI keyword/location filters to utility globals during one aggregation run.

    This avoids changes to scraper internals while honoring runtime inputs.
    """
    previous_ai_keywords = list(utils.AI_TOPIC_KEYWORDS)
    previous_city_keywords = list(utils.TARGET_CITY_KEYWORDS)
    previous_location = str(utils.PREFERRED_LOCATION)

    try:
        utils.AI_TOPIC_KEYWORDS = expand_ai_topic_keywords(keywords)
        utils.TARGET_CITY_KEYWORDS = build_location_keywords(location)
        utils.PREFERRED_LOCATION = location.strip() or previous_location
        yield
    finally:
        utils.AI_TOPIC_KEYWORDS = previous_ai_keywords
        utils.TARGET_CITY_KEYWORDS = previous_city_keywords
        utils.PREFERRED_LOCATION = previous_location


def run_aggregation(input_data: AggregationInput, status_callback: StatusCallback) -> AggregationResult:
    """Run selected scrapers, then filter/rank results with existing project utilities."""
    events: list[dict] = []
    domain_map = build_company_domain_map()
    selected_platforms = [
        platform
        for platform in ("meetup", "eventbrite", "linkedin", "company")
        if platform in input_data.platforms
    ]
    warnings: list[str] = []
    if "linkedin" in selected_platforms:
        warnings.extend(CONFIG_WARNINGS)

    selected_company_pages: list[dict] = []
    if "company" in selected_platforms:
        selected_domains = {domain.lower() for domain in input_data.company_domains}
        for domain in selected_domains:
            selected_company_pages.extend(domain_map.get(domain, []))
        if not selected_company_pages:
            warnings.append(
                "Company Websites was selected, but no valid company domain was chosen. "
                "Select at least one domain to run the company scraper."
            )

    needs_webdriver = "linkedin" in selected_platforms or (
        "company" in selected_platforms and bool(selected_company_pages)
    )

    driver = None
    status_callback("Loading...", 0.03)

    try:
        with temporary_runtime_filters(input_data.keywords, input_data.location):
            if needs_webdriver:
                status_callback("Initializing browser automation...", 0.08)
                try:
                    driver = create_webdriver(headless=USE_HEADLESS_BROWSER)
                except Exception as exc:  # pragma: no cover - depends on local browser setup
                    warnings.append(
                        "Selenium WebDriver unavailable: "
                        + redact_sensitive_text(exc)
                    )

            total_platforms = max(1, len(selected_platforms))
            for index, platform in enumerate(selected_platforms, start=1):
                progress_base = 0.10 + ((index - 1) / total_platforms) * 0.72
                label = PLATFORM_KEY_TO_LABEL.get(platform, platform.title())
                status_callback(f"Fetching {label}...", progress_base)

                try:
                    scraped: list[dict] = []
                    if platform == "meetup":
                        scraped = scrape_meetup(urls=build_meetup_urls(input_data.keywords))
                    elif platform == "eventbrite":
                        scraped = scrape_eventbrite(urls=build_eventbrite_urls(input_data.keywords))
                    elif platform == "linkedin":
                        if driver is None:
                            warnings.append(
                                "LinkedIn scraper skipped because WebDriver initialization failed."
                            )
                        else:
                            # Pass keywords directly; LinkedIn scraper resolves these safely.
                            scraped = scrape_linkedin_events(driver=driver, urls=input_data.keywords)
                    elif platform == "company":
                        if not selected_company_pages:
                            scraped = []
                        elif driver is None:
                            warnings.append(
                                "Company Website scraper skipped because WebDriver initialization failed."
                            )
                        else:
                            scraped = scrape_company_pages(driver=driver, pages=selected_company_pages)

                    events.extend(scraped)
                    status_callback(
                        f"Completed {label}: {len(scraped)} events",
                        min(progress_base + 0.09, 0.90),
                    )
                except Exception as exc:
                    warnings.append(
                        f"{label} scraper failed: {redact_sensitive_text(exc)}"
                    )

            status_callback("Scoring and ranking events...", 0.93)
            ranked_df = events_to_dataframe(events)
            status_callback(f"Completed {len(ranked_df)} events", 1.0)
            return AggregationResult(df=ranked_df, raw_events=events, warnings=_dedupe_preserve_order(warnings))
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass


def sort_results(df: pd.DataFrame, sort_choice: str) -> pd.DataFrame:
    """Return a sorted copy of results based on UI selection."""
    sorted_df = df.copy()
    sorted_df["_sort_date"] = pd.to_datetime(sorted_df["Event Date"], errors="coerce")

    if sort_choice == "Date (Soonest First)":
        sorted_df = sorted_df.sort_values(by=["_sort_date", "Rank Score"], ascending=[True, False])
    elif sort_choice == "Date (Latest First)":
        sorted_df = sorted_df.sort_values(by=["_sort_date", "Rank Score"], ascending=[False, False])
    else:
        sorted_df = sorted_df.sort_values(by=["Rank Score", "_sort_date"], ascending=[False, True])

    return sorted_df.drop(columns=["_sort_date"], errors="ignore").reset_index(drop=True)


def safe_display_value(value: object, fallback: str) -> str:
    """Normalize empty/NaN-like values for predictable UI display."""
    if value is None:
        return fallback
    text = str(value).strip()
    if not text:
        return fallback
    if text.lower() in {"nan", "nat", "none"}:
        return fallback
    return text


def build_event_card_html(row: dict[str, object], index: int) -> str:
    """Render one event card as isolated HTML so one card cannot break others."""
    title = html.escape(safe_display_value(row.get("Event Title"), "Untitled Event"))
    event_date = html.escape(safe_display_value(row.get("Event Date"), "Unknown Date"))
    location = html.escape(safe_display_value(row.get("Location"), "Unknown Location"))
    source = safe_display_value(row.get("Platform / Source"), "Unknown Source")
    source_escaped = html.escape(source)
    platform_key = infer_platform_key(source)
    platform_badge = PLATFORM_KEY_TO_BADGE.get(platform_key, PLATFORM_KEY_TO_BADGE["unknown"])
    score_value = pd.to_numeric(row.get("Rank Score", 0), errors="coerce")
    score = int(score_value) if pd.notna(score_value) else 0
    event_type_class, event_type_label = infer_event_type(safe_display_value(row.get("Event Title"), ""))

    link = safe_display_value(row.get("Event Link"), "").strip()
    if link:
        link_button = (
            f"<a class='event-link-button' href='{html.escape(link)}' target='_blank' "
            f"rel='noopener noreferrer'>Open Event</a>"
        )
    else:
        link_button = "<span class='event-link-button disabled'>Link Not Available</span>"

    parity_class = "card-alt" if index % 2 else ""
    return f"""
        <div class='event-card {parity_class}'>
            <div class='card-header'>
                <span class='platform-badge platform-{platform_key}'>{platform_badge}</span>
                <span class='score-badge' title='Higher score means stronger relevance'>Score {score}</span>
            </div>
            <h3 class='event-title'>{title}</h3>
            <div class='card-meta'>
                <div class='meta-item'>
                    <span class='meta-label'>Date</span>
                    <span class='meta-value'>{event_date}</span>
                </div>
                <div class='meta-item'>
                    <span class='meta-label'>Location</span>
                    <span class='meta-value'>{location}</span>
                </div>
                <div class='meta-item'>
                    <span class='meta-label'>Source</span>
                    <span class='meta-value'>{source_escaped}</span>
                </div>
                <div class='meta-item'>
                    <span class='meta-label'>Type</span>
                    <span class='type-badge type-{event_type_class}'>{html.escape(event_type_label)}</span>
                </div>
            </div>
            <div class='card-cta'>{link_button}</div>
        </div>
    """


def render_event_cards(df: pd.DataFrame) -> None:
    """Render all events in a stable multi-column card layout."""
    records = df.to_dict(orient="records")
    if not records:
        return

    cards_per_row = 3
    for start in range(0, len(records), cards_per_row):
        row_records = records[start : start + cards_per_row]
        columns = st.columns(cards_per_row, gap="large")
        for offset, row in enumerate(row_records):
            card_index = start + offset
            with columns[offset]:
                st.markdown(build_event_card_html(row=row, index=card_index), unsafe_allow_html=True)


def load_existing_dataset() -> AggregationResult | None:
    """Load saved dataset for initial display when the app first opens."""
    if not os.path.exists(OUTPUT_CSV_PATH):
        return None

    try:
        df = pd.read_csv(OUTPUT_CSV_PATH)
    except Exception:
        return None

    if df.empty:
        return None

    for column in RESULTS_COLUMNS:
        if column not in df.columns:
            if column == "Rank Score":
                df[column] = 0
            else:
                df[column] = ""

    df = df[RESULTS_COLUMNS].copy()
    df["Rank Score"] = pd.to_numeric(df["Rank Score"], errors="coerce").fillna(0).astype(int)
    return AggregationResult(df=df, raw_events=df.to_dict(orient="records"), warnings=[])


def render_global_styles() -> None:
    """Inject app-wide styling for polished, readable visuals."""
    st.markdown(
        """
        <style>
        @import url('https://fonts.googleapis.com/css2?family=Manrope:wght@400;500;600;700;800&family=Space+Grotesk:wght@500;700&display=swap');

        :root {
            --bg-top: #f7fcff;
            --bg-bottom: #edf8f7;
            --text-main: #123441;
            --text-muted: #4f6c76;
            --accent: #0f8fa3;
            --accent-strong: #0a7c8f;
            --accent-soft: #d9f4f7;
            --border-soft: #d8e8ee;
            --card-shadow: 0 8px 24px rgba(17, 57, 70, 0.08);
        }

        .stApp {
            background:
                radial-gradient(circle at 10% 0%, rgba(128, 212, 232, 0.22), transparent 34%),
                linear-gradient(180deg, var(--bg-top), var(--bg-bottom));
            color: var(--text-main);
        }

        html, body, [class*="css"]  {
            font-family: 'Manrope', sans-serif;
            color: var(--text-main);
        }

        .hero-wrap {
            display: flex;
            align-items: center;
            gap: 0.9rem;
            margin-bottom: 0.5rem;
        }

        .hero-logo {
            width: 44px;
            height: 44px;
            border-radius: 12px;
            display: grid;
            place-items: center;
            font-size: 0.85rem;
            font-weight: 800;
            letter-spacing: 0.06em;
            color: #ffffff;
            background: linear-gradient(135deg, #0f8fa3, #1f7fb9);
            box-shadow: var(--card-shadow);
        }

        .hero-title {
            font-family: 'Space Grotesk', sans-serif;
            font-size: clamp(1.6rem, 3vw, 2.2rem);
            font-weight: 700;
            margin: 0;
            color: #0f3340;
        }

        .hero-subtitle {
            margin: 0.2rem 0 0;
            color: var(--text-muted);
            font-size: 1rem;
        }

        .status-line {
            margin-top: 0.35rem;
            border: 1px solid var(--border-soft);
            background: #ffffff;
            border-radius: 10px;
            padding: 0.55rem 0.75rem;
            font-weight: 600;
            color: #134757;
        }

        .status-log {
            margin-top: 0.6rem;
            border: 1px solid var(--border-soft);
            background: rgba(255, 255, 255, 0.8);
            border-radius: 10px;
            padding: 0.5rem 0.7rem;
        }

        .status-log ul {
            margin: 0;
            padding-left: 1rem;
        }

        .status-log li {
            color: var(--text-muted);
            margin: 0.2rem 0;
            font-size: 0.92rem;
        }

        .event-card-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
            gap: 0.95rem;
            margin-top: 0.6rem;
        }

        .event-card {
            border: 1px solid var(--border-soft);
            border-radius: 16px;
            background: #ffffff;
            box-shadow: var(--card-shadow);
            padding: 1rem 1rem 0.95rem;
            display: flex;
            flex-direction: column;
            gap: 0.7rem;
            margin-bottom: 0.9rem;
            transition: transform 0.18s ease, box-shadow 0.18s ease;
        }

        .event-card.card-alt {
            background: linear-gradient(180deg, #ffffff, #f6fcff);
        }

        .event-card:hover {
            transform: translateY(-2px);
            box-shadow: 0 14px 26px rgba(17, 57, 70, 0.14);
        }

        .card-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
        }

        .event-card .event-title {
            margin: 0;
            font-size: 1.04rem;
            line-height: 1.4;
            color: #0f3340;
            min-height: 2.8rem;
        }

        .platform-badge {
            display: inline-block;
            min-width: 2.1rem;
            padding: 0.18rem 0.5rem;
            border-radius: 999px;
            font-size: 0.72rem;
            font-weight: 700;
            letter-spacing: 0.04em;
            text-align: center;
            color: #ffffff;
        }

        .platform-linkedin { background: #0a66c2; }
        .platform-meetup { background: #e73a5f; }
        .platform-eventbrite { background: #f05537; }
        .platform-company { background: #0b7a75; }
        .platform-unknown { background: #607d8b; }

        .score-badge {
            background: #edf7fc;
            color: #0f4a69;
            border: 1px solid #c5e3f4;
            border-radius: 999px;
            font-size: 0.74rem;
            font-weight: 700;
            padding: 0.18rem 0.55rem;
        }

        .type-badge {
            padding: 0.18rem 0.52rem;
            border-radius: 999px;
            font-size: 0.7rem;
            font-weight: 700;
            border: 1px solid transparent;
        }

        .type-webinar {
            background: #eaf8ff;
            color: #116a8a;
            border-color: #b8e3f8;
        }

        .type-workshop {
            background: #e9fef3;
            color: #0d7c53;
            border-color: #bfeccc;
        }

        .type-conference {
            background: #fff5e8;
            color: #9a5a10;
            border-color: #f5d5ac;
        }

        .type-meetup {
            background: #fceefa;
            color: #944589;
            border-color: #f0c7e9;
        }

        .type-general {
            background: #f1f7fb;
            color: #4b6875;
            border-color: #d2e2ea;
        }

        .card-meta {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 0.55rem 0.7rem;
            font-size: 0.86rem;
            color: #47616b;
            border-top: 1px solid #eaf2f6;
            border-bottom: 1px solid #eaf2f6;
            padding: 0.55rem 0;
        }

        .meta-item {
            display: flex;
            flex-direction: column;
            gap: 0.2rem;
            min-height: 2.2rem;
        }

        .meta-label {
            font-size: 0.72rem;
            text-transform: uppercase;
            letter-spacing: 0.04em;
            color: #67828c;
            font-weight: 700;
        }

        .meta-value {
            font-size: 0.86rem;
            color: #244652;
            word-break: break-word;
        }

        .card-cta {
            margin-top: 0.4rem;
        }

        .event-link-button {
            display: inline-block;
            text-decoration: none;
            border-radius: 9px;
            padding: 0.45rem 0.78rem;
            font-size: 0.84rem;
            font-weight: 700;
            color: #ffffff;
            background: linear-gradient(135deg, var(--accent), #2f8ab9);
            border: none;
        }

        .event-link-button:hover {
            filter: brightness(0.95);
        }

        .event-link-button.disabled {
            background: #9db4bd;
            pointer-events: none;
        }

        .app-footer {
            margin-top: 1.5rem;
            text-align: center;
            color: var(--text-muted);
            font-size: 0.88rem;
        }

        div.stButton > button {
            background: linear-gradient(135deg, var(--accent), #2b87b7);
            color: #ffffff;
            border: none;
            border-radius: 12px;
            min-height: 3rem;
            font-size: 1.03rem;
            font-weight: 700;
            box-shadow: 0 8px 20px rgba(15, 143, 163, 0.25);
        }

        div.stButton > button:hover {
            background: linear-gradient(135deg, var(--accent-strong), #2478a2);
            color: #ffffff;
        }

        @media (max-width: 900px) {
            .card-meta {
                grid-template-columns: 1fr;
            }
            .hero-wrap {
                align-items: flex-start;
            }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def render_header() -> None:
    st.markdown(
        """
        <div class="hero-wrap">
            <div class="hero-logo">EIA</div>
            <div>
                <h1 class="hero-title">Event Intelligence Aggregator</h1>
                <p class="hero-subtitle">Discover and rank AI/ML events from multiple platforms</p>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.divider()


def render_input_panel() -> tuple[AggregationInput, bool]:
    """Render all runtime controls and return the selected values plus run signal."""
    st.subheader("Input Controls")

    keyword_default = ", ".join(KEYWORDS or DEFAULT_KEYWORDS)
    keyword_text = st.text_input(
        "Keywords",
        value=keyword_default,
        help="Comma-separated keywords used for query generation and AI/ML relevance filtering.",
        placeholder="Artificial Intelligence, Machine Learning, NLP",
    )

    location_options = _dedupe_preserve_order([PREFERRED_LOCATION, *COMMON_LOCATIONS])
    default_index = location_options.index(PREFERRED_LOCATION) if PREFERRED_LOCATION in location_options else 0
    location = st.selectbox(
        "Preferred location",
        options=location_options,
        index=default_index,
        help="Physical events are prioritized around this location, while online events remain global.",
    )

    platform_labels = ["LinkedIn", "Meetup", "Eventbrite", "Company Websites"]
    default_platform_labels = [
        PLATFORM_KEY_TO_LABEL[key]
        for key in TARGET_SITES
        if key in PLATFORM_KEY_TO_LABEL
    ]
    selected_platform_labels = st.multiselect(
        "Platforms",
        options=platform_labels,
        default=default_platform_labels or ["Meetup", "Eventbrite"],
        help="Choose which platforms to scrape in this run.",
    )
    selected_platform_keys = [PLATFORM_LABEL_TO_KEY[label] for label in selected_platform_labels]

    company_domains = list_company_domains()
    company_enabled = "company" in selected_platform_keys
    selected_company_domains = st.multiselect(
        "Company domains from .env",
        options=company_domains,
        default=company_domains if company_enabled else [],
        disabled=not company_enabled or not company_domains,
        help=(
            "Select one or more domains configured in COMPANY_LIST and COMPANY_<ID>_URL env values. "
            "This control is enabled when Company Websites is selected."
        ),
    )

    if company_enabled and not company_domains:
        st.info(
            "No company domains found in configuration. Add COMPANY_LIST and COMPANY_<ID>_URL values to .env."
        )

    st.markdown("<div style='height:0.2rem'></div>", unsafe_allow_html=True)
    left_col, center_col, right_col = st.columns([1, 2, 1])
    with center_col:
        run_clicked = st.button("Run Aggregation", use_container_width=True, type="primary")

    ui_input = AggregationInput(
        keywords=parse_keywords(keyword_text),
        location=location,
        platforms=selected_platform_keys,
        company_domains=selected_company_domains,
    )
    return ui_input, run_clicked


def create_status_callback() -> StatusCallback:
    """Render a status panel and return a callback used during execution."""
    st.subheader("Execution Feedback")
    status_placeholder = st.empty()
    progress_bar = st.progress(0)
    history_placeholder = st.empty()
    status_history: list[str] = []

    def update_status(message: str, fraction: float) -> None:
        safe_fraction = max(0.0, min(1.0, float(fraction)))
        progress_bar.progress(int(safe_fraction * 100))
        status_placeholder.markdown(
            f"<div class='status-line'>{html.escape(message)}</div>",
            unsafe_allow_html=True,
        )

        status_history.append(message)
        history_items = "".join(f"<li>{html.escape(item)}</li>" for item in status_history[-8:])
        history_placeholder.markdown(
            f"<div class='status-log'><ul>{history_items}</ul></div>",
            unsafe_allow_html=True,
        )

    return update_status


def render_results_panel(result: AggregationResult, last_input: AggregationInput) -> None:
    """Render ranked results, cards, tabular view, and export actions."""
    st.subheader("Results")

    for warning in result.warnings:
        st.warning(redact_sensitive_text(warning))

    if result.df.empty:
        st.info(
            "No events matched your current filters. Try broader keywords, enable more platforms, "
            "or use a wider location."
        )
        if "linkedin" in last_input.platforms and not (LINKEDIN_EMAIL and LINKEDIN_PASSWORD):
            st.caption(
                "Tip: LinkedIn credentials are missing in .env. The LinkedIn scraper may require manual login "
                "in a visible browser window."
            )
        return

    metric_col_1, metric_col_2, metric_col_3 = st.columns(3)
    metric_col_1.metric("Raw Events", len(result.raw_events))
    metric_col_2.metric("Ranked Events", len(result.df))
    top_score = int(pd.to_numeric(result.df["Rank Score"], errors="coerce").fillna(0).max())
    metric_col_3.metric("Top Score", top_score)

    display_df = result.df.copy()
    display_df["Event Title"] = display_df["Event Title"].map(lambda value: safe_display_value(value, "Untitled Event"))
    display_df["Event Date"] = display_df["Event Date"].map(lambda value: safe_display_value(value, "Unknown Date"))
    display_df["Location"] = display_df["Location"].map(lambda value: safe_display_value(value, "Unknown Location"))
    display_df["Platform / Source"] = display_df["Platform / Source"].map(
        lambda value: safe_display_value(value, "Unknown Source")
    )
    display_df["Event Link"] = display_df["Event Link"].map(lambda value: safe_display_value(value, ""))
    display_df["Rank Score"] = pd.to_numeric(display_df["Rank Score"], errors="coerce").fillna(0).astype(int)

    sort_choice = st.selectbox(
        "Sort results",
        options=["Score (High to Low)", "Date (Soonest First)", "Date (Latest First)"],
        help="Control card and table order by relevance score or event date.",
    )
    sorted_df = sort_results(display_df, sort_choice)

    render_event_cards(sorted_df)

    st.markdown("#### Tabular View")
    st.dataframe(
        sorted_df,
        hide_index=True,
        use_container_width=True,
        column_config={
            "Rank Score": st.column_config.NumberColumn(
                "Score",
                help="Higher score means stronger AI/ML relevance and metadata quality.",
            ),
            "Location": st.column_config.TextColumn(
                "Location",
                help="Detected location bucket from scraper context.",
            ),
            "Event Link": st.column_config.LinkColumn("Event Link"),
        },
    )

    csv_data = sorted_df.to_csv(index=False).encode("utf-8")
    st.download_button(
        "Download Current Results as CSV",
        data=csv_data,
        file_name="event_intelligence_results.csv",
        mime="text/csv",
    )

    if st.toggle("View raw JSON", value=False, help="Show raw unprocessed records from all selected scrapers."):
        st.json(result.raw_events)


def render_footer() -> None:
    repo_url = os.getenv("GITHUB_REPO_URL", "https://github.com/your-org/event-intelligence-aggregator")
    st.markdown("---")
    st.markdown(
        (
            "<div class='app-footer'>"
            "Built with Streamlit &mdash; Powered by Event Intelligence Aggregator "
            f"| <a href='{html.escape(repo_url)}' target='_blank' rel='noopener noreferrer'>GitHub Repository</a>"
            "</div>"
        ),
        unsafe_allow_html=True,
    )


def init_session_state() -> None:
    if "latest_result" not in st.session_state:
        st.session_state.latest_result = None
    if "last_input" not in st.session_state:
        st.session_state.last_input = None


def main() -> None:
    st.set_page_config(
        page_title="Event Intelligence Aggregator",
        layout="wide",
        initial_sidebar_state="collapsed",
    )

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    init_session_state()
    if st.session_state.latest_result is None:
        saved_result = load_existing_dataset()
        if saved_result is not None:
            st.session_state.latest_result = saved_result
            st.session_state.last_input = AggregationInput(
                keywords=list(KEYWORDS or DEFAULT_KEYWORDS),
                location=PREFERRED_LOCATION,
                platforms=[],
                company_domains=[],
            )
    render_global_styles()
    render_header()

    ui_input, run_clicked = render_input_panel()

    if run_clicked:
        if not ui_input.platforms:
            st.error("Select at least one platform before running aggregation.")
        else:
            status_callback = create_status_callback()
            with st.spinner("Running aggregation..."):
                result = run_aggregation(ui_input, status_callback)
            st.session_state.latest_result = result
            st.session_state.last_input = ui_input

    if st.session_state.latest_result is not None and st.session_state.last_input is not None:
        render_results_panel(st.session_state.latest_result, st.session_state.last_input)
    else:
        st.info("Choose filters above and click Run Aggregation to start.")

    render_footer()


if __name__ == "__main__":
    main()


