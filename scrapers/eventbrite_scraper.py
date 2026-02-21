"""Eventbrite scraper module."""

from __future__ import annotations

import logging

import requests
from bs4 import BeautifulSoup

from config import (
    CUSTOM_USER_AGENT,
    DEFAULT_MAX_EVENTS_PER_SOURCE,
    EVENTBRITE_SEARCH_URLS,
    REQUEST_TIMEOUT_SECONDS,
)
from security import redact_sensitive_text
from utils import extract_events_from_soup

LOGGER = logging.getLogger(__name__)


def _fetch_html(url: str) -> str | None:
    try:
        response = requests.get(
            url,
            headers={"User-Agent": CUSTOM_USER_AGENT},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.text
    except requests.RequestException as exc:
        LOGGER.warning(
            "Eventbrite request failed for %s: %s",
            redact_sensitive_text(url),
            redact_sensitive_text(exc),
        )
        return None


def scrape_eventbrite(
    urls: list[str] | None = None,
    max_events: int = DEFAULT_MAX_EVENTS_PER_SOURCE,
) -> list[dict]:
    """Scrape Eventbrite AI/ML searches via requests + BeautifulSoup."""
    events: list[dict] = []
    target_urls = urls or EVENTBRITE_SEARCH_URLS

    for url in target_urls:
        html = _fetch_html(url)
        if not html:
            continue

        soup = BeautifulSoup(html, "html.parser")
        extracted = extract_events_from_soup(
            soup=soup,
            base_url=url,
            source="Eventbrite",
            href_keywords=["eventbrite.com/e/", "/e/"],
            max_events=max_events,
        )
        events.extend(extracted)

    return events
