"""Company event/blog page scraper module."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from bs4 import BeautifulSoup
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.webdriver import WebDriver
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from config import COMPANY_EVENT_PAGES, DEFAULT_MAX_EVENTS_PER_SOURCE, SELENIUM_WAIT_SECONDS
from security import redact_sensitive_text
from utils import extract_events_from_soup, page_has_event_sections

LOGGER = logging.getLogger(__name__)

RENDER_STABILITY_INTERVAL_SECONDS = 0.35
RENDER_STABILITY_CYCLES = 3
COMPANY_CONTENT_HINTS = ("event", "events", "webinar", "conference", "summit", "calendar")
DOM_SNAPSHOT_MAX_CHARS = 500
EVENT_CONTAINER_CANDIDATE_SELECTORS = (
    "article a[href*='event']",
    "section a[href*='event']",
    "a[href*='/events']",
    "a[href*='/event']",
    "a[href*='webinar']",
    "a[href*='/e/']",
)


def _safe_page_title(driver: WebDriver | None) -> str:
    if driver is None:
        return ""
    try:
        return redact_sensitive_text(" ".join(str(getattr(driver, "title", "") or "").split()))
    except WebDriverException:
        return ""


def _safe_current_url(driver: WebDriver | None) -> str:
    if driver is None:
        return ""
    try:
        return redact_sensitive_text(" ".join(str(driver.current_url or "").split()))
    except WebDriverException:
        return ""


def _safe_dom_snippet(driver: WebDriver | None, max_chars: int = DOM_SNAPSHOT_MAX_CHARS) -> str:
    if driver is None:
        return ""
    try:
        html = " ".join(str(driver.page_source or "").split())
        return redact_sensitive_text(html[:max_chars])
    except WebDriverException:
        return ""


def _collect_selector_counts(driver: WebDriver | None) -> dict[str, int]:
    counts: dict[str, int] = {}
    if driver is None:
        return counts

    for selector in EVENT_CONTAINER_CANDIDATE_SELECTORS:
        try:
            counts[selector] = len(driver.find_elements(By.CSS_SELECTOR, selector))
        except WebDriverException:
            counts[selector] = 0
    return counts


def _selector_match_total(selector_counts: dict[str, int] | None) -> int:
    if not selector_counts:
        return 0
    return sum(max(0, int(count)) for count in selector_counts.values())


def _log_selector_diagnostics(company_name: str, selector_counts: dict[str, int]) -> None:
    total = _selector_match_total(selector_counts)
    LOGGER.info("%s scraper: Found %s matching event containers", company_name, total)
    if LOGGER.isEnabledFor(logging.DEBUG):
        LOGGER.debug("%s scraper selector diagnostics: %s", company_name, selector_counts)


def _log_failure_diagnostics(
    company_name: str,
    stage: str,
    driver: WebDriver | None,
    *,
    exception: Exception | None = None,
    wait_timed_out: bool = False,
    selector_counts: dict[str, int] | None = None,
    notes: str = "",
) -> None:
    counts = selector_counts or _collect_selector_counts(driver)
    total_matches = _selector_match_total(counts)
    payload: dict[str, Any] = {
        "company": company_name,
        "stage": stage,
        "current_url": _safe_current_url(driver),
        "page_title": _safe_page_title(driver),
        "exception_type": type(exception).__name__ if exception else "",
        "exception_message": redact_sensitive_text(str(exception)) if exception else "",
        "selectors_returned_zero_elements": total_matches == 0,
        "candidate_elements_found": total_matches,
        "selector_counts": counts,
        "wait_timed_out": wait_timed_out,
        "dom_snippet": _safe_dom_snippet(driver),
        "notes": redact_sensitive_text(notes),
    }
    LOGGER.warning("%s scraper diagnostics: %s", company_name, json.dumps(payload, ensure_ascii=True))
    if exception and LOGGER.isEnabledFor(logging.DEBUG):
        LOGGER.debug("%s scraper traceback (%s)", company_name, stage, exc_info=True)


def _wait_for_page_ready(driver: WebDriver, timeout_seconds: int) -> bool:
    try:
        WebDriverWait(driver, timeout_seconds).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )
        WebDriverWait(driver, timeout_seconds).until(
            EC.presence_of_element_located((By.TAG_NAME, "body"))
        )
        return True
    except TimeoutException:
        return False


def _wait_for_dom_stability(
    driver: WebDriver,
    timeout_seconds: int = 8,
    stable_cycles: int = RENDER_STABILITY_CYCLES,
) -> bool:
    end_time = time.time() + timeout_seconds
    last_size = -1
    stable_count = 0

    while time.time() < end_time:
        try:
            html_size = int(
                driver.execute_script("return document.documentElement.outerHTML.length;") or 0
            )
        except WebDriverException:
            return False

        if html_size == last_size:
            stable_count += 1
            if stable_count >= stable_cycles:
                return True
        else:
            stable_count = 0
            last_size = html_size

        time.sleep(RENDER_STABILITY_INTERVAL_SECONDS)

    return False


def _wait_for_company_content(driver: WebDriver, timeout_seconds: int) -> bool:
    def _has_usable_content(web_driver: WebDriver) -> bool:
        try:
            if len(web_driver.find_elements(By.CSS_SELECTOR, "a[href]")) >= 8:
                return True
            page_lower = str(web_driver.page_source or "").lower()
            return any(token in page_lower for token in COMPANY_CONTENT_HINTS)
        except WebDriverException:
            return False

    try:
        WebDriverWait(driver, timeout_seconds).until(_has_usable_content)
        return True
    except TimeoutException:
        return False


def _fetch_rendered_html(
    driver: WebDriver,
    url: str,
    company_name: str,
) -> tuple[str | None, bool, dict[str, int]]:
    wait_timed_out = False
    try:
        driver.get(url)
        if not _wait_for_page_ready(driver, SELENIUM_WAIT_SECONDS * 2):
            wait_timed_out = True
            LOGGER.warning("%s scraper: Timed out waiting for page readiness", company_name)
            counts = _collect_selector_counts(driver)
            _log_failure_diagnostics(
                company_name,
                "wait_for_page_ready",
                driver,
                wait_timed_out=wait_timed_out,
                selector_counts=counts,
                notes=f"Target URL: {url}",
            )
            return None, wait_timed_out, counts

        if not _wait_for_company_content(driver, SELENIUM_WAIT_SECONDS):
            wait_timed_out = True
            LOGGER.warning(
                "%s scraper: Timed out waiting for events container/content signals",
                company_name,
            )

        if not _wait_for_dom_stability(driver):
            LOGGER.info("%s scraper: DOM stability wait did not fully converge", company_name)

        selector_counts = _collect_selector_counts(driver)
        _log_selector_diagnostics(company_name, selector_counts)
        return str(driver.page_source or ""), wait_timed_out, selector_counts
    except (TimeoutException, WebDriverException) as exc:
        selector_counts = _collect_selector_counts(driver)
        _log_failure_diagnostics(
            company_name,
            "selenium_navigation",
            driver,
            exception=exc,
            wait_timed_out=wait_timed_out,
            selector_counts=selector_counts,
            notes=f"Target URL: {url}",
        )
        return None, wait_timed_out, selector_counts


def scrape_company_pages(
    driver: WebDriver | None = None,
    pages: list[dict] | None = None,
    max_events_per_page: int = DEFAULT_MAX_EVENTS_PER_SOURCE,
) -> list[dict]:
    """Scrape configurable company event pages using Selenium-rendered HTML."""
    events: list[dict] = []
    target_pages = pages or COMPANY_EVENT_PAGES

    if driver is None:
        LOGGER.warning("Company scraping skipped because Selenium WebDriver is not available.")
        return events

    for page in target_pages:
        name = str(page.get("name", "Company")).strip() or "Company"
        url = str(page.get("url", "")).strip()
        href_keywords = page.get("href_keywords", ["event", "webinar", "conference"])
        if not url:
            LOGGER.warning("Skipping company target '%s' because URL is missing.", name)
            continue

        LOGGER.info("Scraping company target: %s (%s)", name, redact_sensitive_text(url))
        try:
            html, wait_timed_out, selector_counts = _fetch_rendered_html(driver, url, name)
            if not html:
                LOGGER.warning(
                    "Failed to render page for company target: %s (%s)",
                    name,
                    redact_sensitive_text(url),
                )
                continue

            soup = BeautifulSoup(html, "html.parser")
            if not page_has_event_sections(soup):
                _log_failure_diagnostics(
                    name,
                    "event_section_detection",
                    driver,
                    wait_timed_out=wait_timed_out,
                    selector_counts=selector_counts,
                    notes="page_has_event_sections returned False",
                )
                LOGGER.info(
                    "No event-like sections detected for %s (%s).",
                    name,
                    redact_sensitive_text(url),
                )
                continue

            extracted = extract_events_from_soup(
                soup=soup,
                base_url=url,
                source=f"{name} Website",
                href_keywords=href_keywords,
                max_events=max_events_per_page,
            )

            if extracted:
                LOGGER.info("Extracted %s event candidates from %s.", len(extracted), name)
                events.extend(extracted)
            else:
                _log_failure_diagnostics(
                    name,
                    "event_extraction",
                    driver,
                    wait_timed_out=wait_timed_out,
                    selector_counts=selector_counts,
                    notes="extract_events_from_soup returned zero events",
                )
                LOGGER.warning("No event candidates extracted from %s.", name)
        except Exception as exc:
            _log_failure_diagnostics(
                name,
                "company_scrape_exception",
                driver,
                exception=exc,
                selector_counts=_collect_selector_counts(driver),
                notes=f"Target URL: {url}",
            )
            raise

    return events
