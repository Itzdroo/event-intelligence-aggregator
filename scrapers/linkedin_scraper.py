"""LinkedIn Events scraper module.

This module uses deterministic URL navigation for LinkedIn events search:
login -> open /search/results/events/?keywords=... -> extract event cards.
"""

from __future__ import annotations

import logging
import os
import random
import re
import time
from typing import Any
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.webdriver import WebDriver
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from config import (
    DEFAULT_MAX_EVENTS_PER_SOURCE,
    LINKEDIN_EMAIL,
    LINKEDIN_HOME_URL,
    LINKEDIN_LOGIN_REQUIRED,
    LINKEDIN_MANUAL_LOGIN_TIMEOUT_SECONDS,
    LINKEDIN_PASSWORD,
    LINKEDIN_SCROLL_MAX_ROUNDS,
    LINKEDIN_SEARCH_KEYWORDS,
    LINKEDIN_SEARCH_URLS,
    SELENIUM_WAIT_SECONDS,
)
from security import redact_sensitive_text
from utils import (
    build_event_record,
    canonicalize_url,
    clean_text,
    extract_date_from_text,
    extract_time_datetime,
    infer_location,
    is_ai_related,
    is_navigation_or_ui_link,
    looks_like_event,
)

LOGGER = logging.getLogger(__name__)

LINKEDIN_EVENTS_SEARCH_BASE_URL = "https://www.linkedin.com/search/results/events/?keywords={query}"
REACT_HYDRATION_BUFFER_SECONDS = 0.6
LINKEDIN_DEBUG_ENV_VAR = "LINKEDIN_SCRAPER_DEBUG"

RESULTS_CONTAINER_SELECTORS = (
    "main[role='main']",
    "div[role='feed']",
    "ul[role='list']",
)

EVENTS_TAB_XPATHS = (
    "//a[normalize-space()='Events' or .//span[normalize-space()='Events']]",
    "//button[normalize-space()='Events' or .//span[normalize-space()='Events']]",
    "//*[@role='tab'][normalize-space()='Events' or .//span[normalize-space()='Events']]",
)

MORE_FILTER_XPATHS = (
    "//button[normalize-space()='More' or .//span[normalize-space()='More']]",
    "//button[contains(@aria-label, 'More')]",
    "//button[contains(@aria-label, 'filter')]",
)

EVENTS_OVERFLOW_XPATHS = (
    "//div[@role='menu']//*[normalize-space()='Events']/ancestor::*[self::button or self::a or self::li][1]",
    "//*[@role='menuitem'][normalize-space()='Events' or .//span[normalize-space()='Events']]",
    "//*[contains(@role, 'listbox')]//*[normalize-space()='Events']/ancestor::*[self::button or self::a or self::li][1]",
)

EVENT_CARD_LINK_SELECTOR = "a[href*='/events/']"
EVENT_CARD_CANDIDATE_SELECTORS = (
    "main a[href*='/events/']",
    "ul[role='list'] a[href*='/events/']",
    "article a[href*='/events/']",
    "section a[href*='/events/']",
    "a[href*='/events/']",
)
EVENT_CONTAINER_FALLBACK_XPATH = (
    "//*[self::li or self::article or self::section or self::div or @role='listitem']"
    "[.//a[contains(@href,'/events/')]]"
)
EVENT_TITLE_FALLBACK_XPATH = (
    "//*[self::h1 or self::h2 or self::h3 or self::span or self::a]"
    "[contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'event')"
    " or contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'webinar')"
    " or contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'session')"
    " or contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'conference')"
    " or contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'summit')]"
)

LOGIN_URL_HINTS = ("linkedin.com/login", "/checkpoint/", "/authwall")
LOGIN_TEXT_HINTS = ("join linkedin", "sign in", "session_key", "session_password", "forgot password")
LINKEDIN_USERNAME_SELECTOR = "input[name='session_key'], input#username, input[name='username']"
LINKEDIN_PASSWORD_SELECTOR = "input[name='session_password'], input#password, input[type='password']"
LINKEDIN_SUBMIT_SELECTOR = "button[type='submit'], button[data-litms-control-urn='login-submit']"

JUNK_TITLE_PATTERNS = (
    r"^skip to main content$",
    r"^skip to search$",
    r"^skip to primary navigation$",
    r"^all filters$",
    r"^show more$",
    r"^more$",
)


def _wait_for_page_ready(driver: WebDriver, timeout_seconds: int = SELENIUM_WAIT_SECONDS) -> bool:
    """Wait for page completion and a short hydration buffer."""
    try:
        WebDriverWait(driver, timeout_seconds).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )
        WebDriverWait(driver, timeout_seconds).until(
            EC.presence_of_element_located((By.TAG_NAME, "body"))
        )
        time.sleep(REACT_HYDRATION_BUFFER_SECONDS)
        return True
    except TimeoutException:
        return False


def _wait_for_dom_stability(
    driver: WebDriver,
    timeout_seconds: int = 8,
    stable_cycles: int = 3,
    interval_seconds: float = 0.35,
) -> bool:
    """Wait until page HTML length remains stable across checks."""
    end_time = time.time() + timeout_seconds
    last_size = -1
    stable = 0

    while time.time() < end_time:
        try:
            current_size = int(
                driver.execute_script("return document.documentElement.outerHTML.length;") or 0
            )
        except WebDriverException:
            return False

        if current_size == last_size:
            stable += 1
            if stable >= stable_cycles:
                return True
        else:
            stable = 0
            last_size = current_size

        time.sleep(interval_seconds)

    return False


def _is_debug_html_enabled() -> bool:
    value = str(os.getenv(LINKEDIN_DEBUG_ENV_VAR, "")).strip().lower()
    return LOGGER.isEnabledFor(logging.DEBUG) or value in {"1", "true", "yes", "on"}


def _log_page_source_snippet(driver: WebDriver, reason: str, max_chars: int = 1200) -> None:
    url = redact_sensitive_text(str(driver.current_url or ""))
    title = redact_sensitive_text(str(getattr(driver, "title", "")))
    if not _is_debug_html_enabled():
        LOGGER.warning(
            "%s | URL: %s | Title: %s | HTML snippet suppressed (set %s=1 for debug).",
            reason,
            url,
            title,
            LINKEDIN_DEBUG_ENV_VAR,
        )
        return

    snippet = redact_sensitive_text(clean_text(str(driver.page_source or ""))[:max_chars])
    LOGGER.warning("%s | URL: %s | Title: %s | Snippet: %s", reason, url, title, snippet)


def _open_url(driver: WebDriver, url: str, label: str) -> bool:
    try:
        driver.get(url)
        if not _wait_for_page_ready(driver, SELENIUM_WAIT_SECONDS * 2):
            raise TimeoutException(f"{label} did not reach ready state.")
        _wait_for_dom_stability(driver, timeout_seconds=6)
        LOGGER.info(
            "LinkedIn navigation successful: %s",
            redact_sensitive_text(str(driver.current_url or "")),
        )
        return True
    except (TimeoutException, WebDriverException) as exc:
        LOGGER.warning("Failed to open %s: %s", label, redact_sensitive_text(exc))
        return False


def _is_headless_driver(driver: WebDriver) -> bool:
    try:
        args = driver.capabilities.get("goog:chromeOptions", {}).get("args", [])
        return any("headless" in str(arg).lower() for arg in args)
    except Exception:
        return False


def _has_login_form(driver: WebDriver) -> bool:
    try:
        username_fields = driver.find_elements(By.CSS_SELECTOR, LINKEDIN_USERNAME_SELECTOR)
        password_fields = driver.find_elements(By.CSS_SELECTOR, LINKEDIN_PASSWORD_SELECTOR)
        return bool(username_fields and password_fields)
    except WebDriverException:
        return False


def _login_required(driver: WebDriver) -> bool:
    url = str(driver.current_url or "").lower()
    if any(hint in url for hint in LOGIN_URL_HINTS):
        return True
    if _has_login_form(driver):
        return True

    source = str(driver.page_source or "").lower()
    if "authwall" in source:
        return True
    if any(hint in source for hint in LOGIN_TEXT_HINTS) and "/search/results/events" not in url:
        return True
    return False


def _wait_for_manual_login(driver: WebDriver, timeout_seconds: int) -> bool:
    LOGGER.warning(
        "LinkedIn login is required. Complete login in the opened browser window. "
        "Waiting up to %s seconds.",
        timeout_seconds,
    )
    try:
        WebDriverWait(driver, timeout_seconds, poll_frequency=1.0).until(
            lambda d: not _login_required(d)
        )
        LOGGER.info("LinkedIn login detected as complete.")
        return True
    except TimeoutException:
        return False


def _attempt_credentials_login(driver: WebDriver, timeout_seconds: int = 30) -> bool:
    """Try LinkedIn login via env credentials before manual fallback."""
    email = clean_text(LINKEDIN_EMAIL)
    password = str(LINKEDIN_PASSWORD or "").strip()
    if not (email and password):
        return False

    if not _has_login_form(driver):
        return False

    try:
        username_field = WebDriverWait(driver, SELENIUM_WAIT_SECONDS).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, LINKEDIN_USERNAME_SELECTOR))
        )
        password_field = WebDriverWait(driver, SELENIUM_WAIT_SECONDS).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, LINKEDIN_PASSWORD_SELECTOR))
        )

        username_field.clear()
        username_field.send_keys(email)
        password_field.clear()
        password_field.send_keys(password)

        submitted = False
        try:
            submit_button = driver.find_element(By.CSS_SELECTOR, LINKEDIN_SUBMIT_SELECTOR)
            submitted = _safe_click(driver, submit_button)
        except WebDriverException:
            submitted = False

        if not submitted:
            password_field.submit()

        WebDriverWait(driver, timeout_seconds, poll_frequency=1.0).until(
            lambda d: not _login_required(d)
        )
        LOGGER.info("LinkedIn credential-based login completed.")
        return True
    except (TimeoutException, WebDriverException) as exc:
        LOGGER.warning("LinkedIn credential-based login failed: %s", redact_sensitive_text(exc))
        return False


def _move_mouse_slightly(driver: WebDriver, element: Any | None = None) -> None:
    """Simple cursor movement to mimic real interaction."""
    try:
        target = element
        if target is None:
            target = WebDriverWait(driver, SELENIUM_WAIT_SECONDS).until(
                EC.presence_of_element_located((By.TAG_NAME, "body"))
            )
        width = int(target.size.get("width", 800))
        height = int(target.size.get("height", 600))
        offset_x = random.randint(5, max(5, min(width - 5, 100)))
        offset_y = random.randint(5, max(5, min(height - 5, 80)))
        ActionChains(driver).move_to_element_with_offset(target, offset_x, offset_y).perform()
    except (TimeoutException, WebDriverException):
        return


def _safe_click(driver: WebDriver, element: Any) -> bool:
    try:
        _move_mouse_slightly(driver, element)
        element.click()
        return True
    except WebDriverException:
        try:
            driver.execute_script("arguments[0].click();", element)
            return True
        except WebDriverException:
            return False


def _extract_keyword_from_url_or_text(value: str) -> str:
    candidate = clean_text(value)
    if not candidate:
        return ""
    parsed = urlparse(candidate)
    if parsed.scheme and parsed.netloc:
        params = parse_qs(parsed.query)
        for key in ("keywords", "query", "q"):
            if key in params and params[key]:
                return clean_text(params[key][0])
        return ""
    return candidate


def _resolve_search_keywords(values: list[str] | None = None) -> list[str]:
    source_values = values if values else LINKEDIN_SEARCH_KEYWORDS
    extracted: list[str] = []

    for item in source_values:
        keyword = _extract_keyword_from_url_or_text(item)
        if keyword:
            extracted.append(keyword)

    if not extracted:
        for item in LINKEDIN_SEARCH_URLS:
            keyword = _extract_keyword_from_url_or_text(item)
            if keyword:
                extracted.append(keyword)

    deduped: list[str] = []
    seen: set[str] = set()
    for keyword in extracted:
        lowered = keyword.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        deduped.append(keyword)
    return deduped


def _build_events_search_url(keyword: str) -> str:
    return LINKEDIN_EVENTS_SEARCH_BASE_URL.format(query=quote_plus(clean_text(keyword)))


def _has_results_container(driver: WebDriver) -> bool:
    for selector in RESULTS_CONTAINER_SELECTORS:
        try:
            elements = driver.find_elements(By.CSS_SELECTOR, selector)
            if any(elem.is_displayed() for elem in elements):
                return True
        except WebDriverException:
            continue
    return False


def _count_visible_event_links_by_selector(driver: WebDriver, selector: str) -> int:
    try:
        return sum(
            1
            for element in driver.find_elements(By.CSS_SELECTOR, selector)
            if element.is_displayed() and clean_text(element.get_attribute("href") or "")
        )
    except WebDriverException:
        return 0


def _detect_results_presence(driver: WebDriver) -> tuple[str, int] | None:
    """Detect event results with selector fallbacks and report the matched strategy."""
    for selector in EVENT_CARD_CANDIDATE_SELECTORS:
        count = _count_visible_event_links_by_selector(driver, selector)
        if count > 0:
            return (f"event-card selector '{selector}'", count)

    try:
        containers = [
            elem
            for elem in driver.find_elements(By.XPATH, EVENT_CONTAINER_FALLBACK_XPATH)
            if elem.is_displayed()
        ]
        if len(containers) >= 2:
            return ("container fallback xpath", len(containers))
    except WebDriverException:
        pass

    try:
        title_candidates = [
            elem
            for elem in driver.find_elements(By.XPATH, EVENT_TITLE_FALLBACK_XPATH)
            if elem.is_displayed()
        ]
        if len(title_candidates) >= 3:
            return ("title-pattern fallback xpath", len(title_candidates))
    except WebDriverException:
        pass

    if _has_results_container(driver):
        return ("generic results container fallback", 1)
    return None


def _wait_for_results_container(driver: WebDriver, keyword: str) -> bool:
    for selector in EVENT_CARD_CANDIDATE_SELECTORS:
        try:
            WebDriverWait(driver, 4, poll_frequency=0.25).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, selector))
            )
            WebDriverWait(driver, 4, poll_frequency=0.25).until(
                lambda d: any(elem.is_displayed() for elem in d.find_elements(By.CSS_SELECTOR, selector))
            )
            count = _count_visible_event_links_by_selector(driver, selector)
            LOGGER.info(
                "LinkedIn results detected for keyword '%s' using direct card selector '%s' (count=%s).",
                keyword,
                selector,
                count,
            )
            if not _wait_for_dom_stability(driver, timeout_seconds=8):
                LOGGER.info("DOM did not fully stabilize before parse for keyword: %s", keyword)
            return True
        except TimeoutException:
            continue

    try:
        strategy = WebDriverWait(driver, SELENIUM_WAIT_SECONDS * 2).until(
            lambda d: _detect_results_presence(d)
        )
        LOGGER.info(
            "LinkedIn results detected for keyword '%s' using %s (count=%s).",
            keyword,
            strategy[0],
            strategy[1],
        )
    except TimeoutException:
        LOGGER.warning("Results container missing for LinkedIn keyword: %s", keyword)
        LOGGER.warning(
            "LinkedIn extraction context at failure | URL: %s | Title: %s",
            redact_sensitive_text(str(driver.current_url or "")),
            redact_sensitive_text(str(getattr(driver, "title", ""))),
        )
        _log_page_source_snippet(driver, "Events results container missing")
        return False

    if not _wait_for_dom_stability(driver, timeout_seconds=8):
        LOGGER.info("DOM did not fully stabilize before parse for keyword: %s", keyword)
    return True


def _events_tab_active(driver: WebDriver) -> bool:
    if "/search/results/events" in str(driver.current_url or "").lower():
        return True

    for xpath in EVENTS_TAB_XPATHS:
        try:
            for element in driver.find_elements(By.XPATH, xpath):
                if not element.is_displayed():
                    continue
                attrs = " ".join(
                    [
                        str(element.get_attribute("aria-current") or ""),
                        str(element.get_attribute("aria-selected") or ""),
                        str(element.get_attribute("class") or ""),
                    ]
                ).lower()
                if "true" in attrs or "active" in attrs or "selected" in attrs or "page" in attrs:
                    return True
        except WebDriverException:
            continue
    return False


def _click_events_tab_direct(driver: WebDriver) -> bool:
    for xpath in EVENTS_TAB_XPATHS:
        try:
            for element in driver.find_elements(By.XPATH, xpath):
                if element.is_displayed() and element.is_enabled():
                    if _safe_click(driver, element):
                        return True
        except WebDriverException:
            continue
    return False


def _click_events_tab_from_overflow(driver: WebDriver) -> bool:
    for more_xpath in MORE_FILTER_XPATHS:
        try:
            candidates = driver.find_elements(By.XPATH, more_xpath)
        except WebDriverException:
            continue

        for more_button in candidates:
            try:
                if not more_button.is_displayed() or not more_button.is_enabled():
                    continue
            except WebDriverException:
                continue

            if not _safe_click(driver, more_button):
                continue

            for events_xpath in EVENTS_OVERFLOW_XPATHS:
                try:
                    events_item = WebDriverWait(driver, SELENIUM_WAIT_SECONDS).until(
                        EC.element_to_be_clickable((By.XPATH, events_xpath))
                    )
                    if _safe_click(driver, events_item):
                        return True
                except TimeoutException:
                    continue
                except WebDriverException:
                    continue
    return False


def _ensure_events_context(driver: WebDriver, keyword: str) -> bool:
    """Direct events URL should already be correct; click fallback handles edge layouts."""
    if _events_tab_active(driver):
        return True

    if _click_events_tab_direct(driver):
        LOGGER.info("Clicked LinkedIn Events filter directly for keyword: %s", keyword)
    elif _click_events_tab_from_overflow(driver):
        LOGGER.info("Clicked LinkedIn Events filter via overflow menu for keyword: %s", keyword)
    else:
        LOGGER.warning("Events filter/tab not found for keyword: %s", keyword)
        _log_page_source_snippet(driver, "Events filter unavailable")
        return False

    try:
        WebDriverWait(driver, SELENIUM_WAIT_SECONDS * 2).until(_events_tab_active)
    except TimeoutException:
        LOGGER.warning("Events tab did not activate after click for keyword: %s", keyword)
        _log_page_source_snippet(driver, "Events tab activation failed")
        return False
    return True


def _count_visible_event_links(driver: WebDriver) -> int:
    max_count = 0
    for selector in EVENT_CARD_CANDIDATE_SELECTORS:
        max_count = max(max_count, _count_visible_event_links_by_selector(driver, selector))
    return max_count


def _scroll_events_results(driver: WebDriver, max_rounds: int = LINKEDIN_SCROLL_MAX_ROUNDS) -> None:
    """Scroll gradually and wait for lazy-loaded event cards."""
    previous_count = _count_visible_event_links(driver)
    try:
        previous_height = int(driver.execute_script("return document.body.scrollHeight") or 0)
    except WebDriverException:
        previous_height = 0
    stagnant_rounds = 0

    for _ in range(max_rounds):
        try:
            driver.execute_script("window.scrollBy(0, Math.max(320, Math.floor(window.innerHeight * 0.55)));")
            _move_mouse_slightly(driver)
        except WebDriverException:
            return

        try:
            WebDriverWait(driver, 4).until(
                lambda d: (
                    _count_visible_event_links(d) > previous_count
                    or int(d.execute_script("return document.body.scrollHeight") or 0) > previous_height
                )
            )
            previous_count = _count_visible_event_links(driver)
            try:
                previous_height = int(driver.execute_script("return document.body.scrollHeight") or previous_height)
            except WebDriverException:
                pass
            stagnant_rounds = 0
        except TimeoutException:
            stagnant_rounds += 1
            if stagnant_rounds >= 2:
                return

    LOGGER.info("LinkedIn visible event-card count after scrolling: %s", _count_visible_event_links(driver))


def _is_junk_title(value: str) -> bool:
    lowered = clean_text(value).lower()
    if not lowered:
        return True
    if lowered.startswith("skip to"):
        return True
    return any(re.fullmatch(pattern, lowered) for pattern in JUNK_TITLE_PATTERNS)


def _extract_event_title(anchor, container) -> str:
    candidates: list[str] = []
    candidates.append(clean_text(anchor.get("aria-label", "")))
    candidates.append(clean_text(anchor.get_text(" ", strip=True)))

    if container:
        for heading in container.find_all(["h1", "h2", "h3", "h4", "strong"], limit=3):
            candidates.insert(0, clean_text(heading.get_text(" ", strip=True)))

    for candidate in candidates:
        if candidate and not _is_junk_title(candidate):
            return candidate
    return ""


def _extract_event_location(container, context: str) -> str:
    if container:
        for node in container.find_all(["span", "div", "p", "li"]):
            text = clean_text(node.get_text(" ", strip=True))
            if not text:
                continue
            lowered = text.lower()
            if any(token in lowered for token in ("online", "virtual", "in person", "in-person", "hybrid")):
                return infer_location(text)
    return infer_location(context)


def _collect_event_anchor_candidates(soup: BeautifulSoup) -> tuple[list[Any], str]:
    """Collect event anchors from multiple selectors and report the matched strategy."""
    for selector in EVENT_CARD_CANDIDATE_SELECTORS:
        anchors = [a for a in soup.select(selector) if clean_text(a.get("href", ""))]
        if anchors:
            return anchors, f"css:{selector}"

    anchors = [
        a
        for a in soup.find_all("a", href=True)
        if "/events/" in clean_text(a.get("href", ""))
    ]
    if anchors:
        return anchors, "bs4 href fallback"
    return [], "none"


def _extract_events_from_events_page(
    html: str,
    base_url: str,
    max_events: int,
) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    events: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    anchors, anchor_strategy = _collect_event_anchor_candidates(soup)
    LOGGER.info("LinkedIn extraction anchor strategy: %s (candidates=%s)", anchor_strategy, len(anchors))

    for anchor in anchors:
        href = clean_text(anchor.get("href", ""))
        if not href:
            continue

        full_link = canonicalize_url(urljoin(base_url, href))
        if not full_link:
            continue

        container = anchor.find_parent(["article", "li", "section", "div"])
        title = _extract_event_title(anchor, container)
        if not title or _is_junk_title(title):
            continue
        if is_navigation_or_ui_link(title, full_link):
            continue

        context = clean_text(" ".join(container.stripped_strings)) if container else title
        date = extract_time_datetime(container) or extract_date_from_text(context)
        location = _extract_event_location(container, context)

        if not looks_like_event(title=title, context=context, link=full_link, event_date=date):
            continue
        if not is_ai_related(title, context):
            continue

        key = (full_link, title.lower(), clean_text(date or ""))
        if key in seen:
            continue
        seen.add(key)

        events.append(
            build_event_record(
                title=title,
                date=date,
                source="LinkedIn Events",
                link=full_link,
                location=location,
                context=context,
            )
        )

        if len(events) >= max_events:
            break

    if anchor_strategy != "none" and not events:
        LOGGER.warning("LinkedIn anchor strategy '%s' produced no final events.", anchor_strategy)
    if anchor_strategy.endswith("fallback"):
        LOGGER.info("LinkedIn extraction used fallback anchor strategy: %s", anchor_strategy)
    LOGGER.info("LinkedIn parsed event count from page: %s", len(events))
    return events


def _truncate_url(url: str, max_length: int = 72) -> str:
    value = clean_text(url)
    if len(value) <= max_length:
        return value
    return f"{value[: max_length - 3]}..."


def _log_extraction_preview(events: list[dict], max_rows: int = 8) -> None:
    if not events:
        return

    rows = []
    for record in events[:max_rows]:
        rows.append(
            {
                "Event Title": clean_text(record.get("Event Title", "")),
                "Date": clean_text(record.get("Event Date", "")),
                "Location": clean_text(record.get("Location", "")),
                "Event Link": _truncate_url(record.get("Event Link", "")),
            }
        )

    try:
        from tabulate import tabulate

        table = tabulate(rows, headers="keys", tablefmt="github", showindex=False)
    except Exception:
        header = f"{'Event Title':<42} {'Date':<14} {'Location':<12} {'Event Link'}"
        body = [
            f"{row['Event Title'][:42]:<42} {row['Date'][:14]:<14} "
            f"{row['Location'][:12]:<12} {row['Event Link']}"
            for row in rows
        ]
        table = "\n".join([header, *body])

    LOGGER.info("LinkedIn extracted %s events.\n%s", len(events), table)


def scrape_linkedin_events(
    driver: WebDriver,
    urls: list[str] | None = None,
    max_events: int = DEFAULT_MAX_EVENTS_PER_SOURCE,
) -> list[dict]:
    """Scrape LinkedIn events via deterministic events search URLs."""
    events: list[dict] = []
    seen_keys: set[tuple[str, str, str]] = set()
    search_keywords = _resolve_search_keywords(urls)

    if not search_keywords:
        LOGGER.warning("No LinkedIn keywords configured; skipping LinkedIn scraping.")
        return events

    if not _open_url(driver, LINKEDIN_HOME_URL, "LinkedIn home page"):
        return events

    if _login_required(driver):
        LOGGER.info("LinkedIn login required before events search flow starts.")
        if not _attempt_credentials_login(driver):
            if not LINKEDIN_LOGIN_REQUIRED:
                LOGGER.warning("Skipping LinkedIn because manual login is disabled in config.")
                return events
            if _is_headless_driver(driver):
                LOGGER.warning(
                    "LinkedIn manual login needs a visible browser. "
                    "Set USE_HEADLESS_BROWSER=False in config.py."
                )
                return events
            if not _wait_for_manual_login(driver, LINKEDIN_MANUAL_LOGIN_TIMEOUT_SECONDS):
                LOGGER.warning("Timed out waiting for manual LinkedIn login.")
                return events

    for keyword in search_keywords:
        try:
            search_url = _build_events_search_url(keyword)
            LOGGER.info("Opening LinkedIn events search URL for keyword '%s': %s", keyword, search_url)
            if not _open_url(driver, search_url, f"LinkedIn events results for '{keyword}'"):
                continue

            # Session might expire between keywords; retry login once then reload URL.
            if _login_required(driver):
                LOGGER.warning("LinkedIn login prompt detected while opening events URL: %s", keyword)
                if not _attempt_credentials_login(driver):
                    if not LINKEDIN_LOGIN_REQUIRED:
                        continue
                    if not _wait_for_manual_login(driver, LINKEDIN_MANUAL_LOGIN_TIMEOUT_SECONDS):
                        continue
                if not _open_url(driver, search_url, f"LinkedIn events results for '{keyword}' (post-login)"):
                    continue

            if not _wait_for_results_container(driver, keyword):
                continue
            if not _ensure_events_context(driver, keyword):
                continue

            _scroll_events_results(driver, max_rounds=LINKEDIN_SCROLL_MAX_ROUNDS)
            if _count_visible_event_links(driver) == 0:
                LOGGER.warning("No visible event cards after scrolling for keyword: %s", keyword)
                LOGGER.warning(
                    "LinkedIn extraction context | URL: %s | Title: %s",
                    redact_sensitive_text(str(driver.current_url or "")),
                    redact_sensitive_text(str(getattr(driver, "title", ""))),
                )
                _log_page_source_snippet(driver, "No visible events cards after scroll")
                continue

            _wait_for_dom_stability(driver, timeout_seconds=6)
            extracted = _extract_events_from_events_page(
                html=str(driver.page_source or ""),
                base_url=str(driver.current_url or search_url),
                max_events=max_events,
            )
            if not extracted:
                LOGGER.warning("No LinkedIn events extracted for keyword: %s", keyword)
                LOGGER.warning(
                    "LinkedIn extraction context | URL: %s | Title: %s",
                    redact_sensitive_text(str(driver.current_url or "")),
                    redact_sensitive_text(str(getattr(driver, "title", ""))),
                )
                _log_page_source_snippet(driver, "Extraction yielded zero events")
                continue

            for record in extracted:
                key = (
                    clean_text(record.get("Event Link", "")),
                    clean_text(record.get("Event Title", "")).lower(),
                    clean_text(record.get("Event Date", "")),
                )
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                events.append(record)
                if len(events) >= max_events:
                    break
            if len(events) >= max_events:
                break

        except Exception as exc:
            LOGGER.warning(
                "LinkedIn extraction failed for keyword '%s': %s",
                keyword,
                redact_sensitive_text(exc),
            )

    _log_extraction_preview(events)
    return events
