"""Main runner for the Event Intelligence Aggregator project."""

from __future__ import annotations

import logging

from config import (
    CONFIG_WARNINGS,
    CONSOLE_TOP_N_EVENTS,
    OUTPUT_CSV_PATH,
    TARGET_SITES,
    USE_HEADLESS_BROWSER,
    is_target_site_enabled,
    validate_configuration,
)
from scrapers import (
    scrape_company_pages,
    scrape_eventbrite,
    scrape_linkedin_events,
    scrape_meetup,
)
from security import redact_sensitive_text
from utils import create_webdriver, events_to_dataframe, format_events_for_console


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


def run_scrapers() -> list[dict]:
    """Run all scraper modules and collect raw event records."""
    logger = logging.getLogger(__name__)
    events: list[dict] = []
    driver = None

    needs_webdriver = is_target_site_enabled("linkedin") or is_target_site_enabled("company")
    if needs_webdriver:
        try:
            driver = create_webdriver(headless=USE_HEADLESS_BROWSER)
            logger.info("Initialized shared Selenium WebDriver for dynamic sources.")
        except Exception as exc:
            logger.warning("Failed to initialize Selenium WebDriver: %s", redact_sensitive_text(exc))

    if is_target_site_enabled("meetup"):
        try:
            logger.info("Scraping Meetup...")
            events.extend(scrape_meetup())
        except Exception as exc:
            logger.warning("Meetup scraper failed: %s", redact_sensitive_text(exc))
    else:
        logger.info("Skipping Meetup (not enabled in TARGET_SITES).")

    if is_target_site_enabled("eventbrite"):
        try:
            logger.info("Scraping Eventbrite...")
            events.extend(scrape_eventbrite())
        except Exception as exc:
            logger.warning("Eventbrite scraper failed: %s", redact_sensitive_text(exc))
    else:
        logger.info("Skipping Eventbrite (not enabled in TARGET_SITES).")

    if is_target_site_enabled("linkedin"):
        if driver is None:
            logger.warning("Skipping LinkedIn because shared Selenium WebDriver is unavailable.")
        else:
            try:
                logger.info("Scraping LinkedIn events...")
                events.extend(scrape_linkedin_events(driver))
            except Exception as exc:
                logger.warning("LinkedIn scraper failed: %s", redact_sensitive_text(exc))
    else:
        logger.info("Skipping LinkedIn (not enabled in TARGET_SITES).")

    if is_target_site_enabled("company"):
        if driver is None:
            logger.warning("Skipping company pages because shared Selenium WebDriver is unavailable.")
        else:
            try:
                logger.info("Scraping company pages...")
                events.extend(scrape_company_pages(driver=driver))
            except Exception as exc:
                logger.warning("Company page scraper failed: %s", redact_sensitive_text(exc))
    else:
        logger.info("Skipping company pages (not enabled in TARGET_SITES).")

    if driver is not None:
        try:
            driver.quit()
        except Exception:
            pass

    logger.info("Collected %s raw event candidates.", len(events))
    return events


def main() -> None:
    setup_logging()
    logger = logging.getLogger(__name__)

    try:
        validate_configuration()
    except ValueError as exc:
        logger.error("%s", redact_sensitive_text(exc))
        return

    for warning in CONFIG_WARNINGS:
        logger.warning("%s", warning)

    logger.info("Enabled target sites: %s", ", ".join(TARGET_SITES))

    raw_events = run_scrapers()
    logger.info("Raw events scraped: %s", len(raw_events))

    df = events_to_dataframe(raw_events)
    logger.info("Events after filtering/dedup/scoring: %s", len(df))

    df.to_csv(OUTPUT_CSV_PATH, index=False)

    logger.info("Saved dataset to %s", OUTPUT_CSV_PATH)

    if not df.empty:
        top_n = min(CONSOLE_TOP_N_EVENTS, len(df))
        logger.info("Top ranked events (showing %s):", top_n)
        print(
            format_events_for_console(
                events=df.to_dict(orient="records"),
                top_n=CONSOLE_TOP_N_EVENTS,
                total_collected=len(raw_events),
            )
        )
    else:
        print("No events matched filters. CSV was generated with headers only.")


if __name__ == "__main__":
    main()
