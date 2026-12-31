import sys
import random
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pydantic import BaseModel, HttpUrl
from ml.cluster import cluster_articles
from backend.app.ingestion.rss import enrich_articles, fetch_feed
from backend.app.ingestion.sources import SOURCES
from backend.app.db.supabase_client import insert_articles, insert_clusters, clear_db

# Configure structured logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("news.pipeline")

# Google News feeds get their own small pool so we don't get rate limited
GOOGLE_FEED_WORKERS = 4
FEED_WORKERS = 12
IMAGE_WORKERS = 10


class Article(BaseModel):
    id: str | None
    title: str
    url: HttpUrl
    description: str | None = None
    author: str | None = None
    published_at: datetime | None = None
    source: str
    cluster: str | None


class Event(BaseModel):
    id: str | None
    title: str
    summary: str | None = None
    image: str


def get_image_from_link(url: str) -> str:
    try:
        import requests
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10).text, "html.parser")
        return soup.find("meta", property="og:image")["content"]
    except Exception:
        return f"https://picsum.photos/seed/{random.randint(1, 1000)}/400/300"


def seconds_since(started: datetime) -> float:
    return (datetime.now(timezone.utc) - started).total_seconds()


def main() -> None:
    run_started = datetime.now(timezone.utc)
    logger.info("=" * 60)
    logger.info("PIPELINE START | news ingestion")
    logger.info("=" * 60)

    all_articles = []
    total_feeds = sum(len(s["feeds"]) for s in SOURCES.values())
    logger.info("Fetching articles | sources=%d | feeds=%d", len(SOURCES), total_feeds)

    # Fetch all feeds in parallel, then collect in SOURCES order (dedupe and clustering depend on it)
    fetch_started = datetime.now(timezone.utc)
    with ThreadPoolExecutor(GOOGLE_FEED_WORKERS) as google_pool, ThreadPoolExecutor(FEED_WORKERS) as feed_pool:
        futures = {}
        for source_key, source in SOURCES.items():
            futures[source_key] = [
                (google_pool if "news.google.com" in feed_url else feed_pool).submit(
                    fetch_feed, feed_url, source["name"], source.get("googlenews", False)
                )
                for feed_url in source["feeds"]
            ]

        for source_key, source in SOURCES.items():
            articles_for_source = 0
            for feed_url, future in zip(source["feeds"], futures[source_key]):
                try:
                    new_articles = future.result()
                    articles_for_source += len(new_articles)
                    all_articles.extend(new_articles)
                    logger.info("  [feed] %s | articles=%d", feed_url, len(new_articles))
                except Exception as e:
                    logger.error("  [feed] %s | FAILED: %s", feed_url, e)
            logger.info("[%s] Completed | feeds=%d | articles=%d", source["name"], len(source["feeds"]), articles_for_source)

    logger.info("-" * 60)
    logger.info("FETCH COMPLETE | total_articles=%d | duration=%.1fs", len(all_articles), seconds_since(fetch_started))

    if not all_articles:
        logger.warning("No articles fetched. Exiting.")
        return

    # Deduplicate by title
    seen_titles = set()
    unique_articles = []
    for a in all_articles:
        if a.title not in seen_titles:
            seen_titles.add(a.title)
            unique_articles.append(a)
    deduped_count = len(all_articles) - len(unique_articles)
    if deduped_count:
        logger.info("Deduplicated | removed=%d | remaining=%d", deduped_count, len(unique_articles))

    # Cluster articles
    logger.info("Clustering articles | count=%d", len(unique_articles))
    cluster_started = datetime.now(timezone.utc)
    results = cluster_articles(unique_articles)
    cluster_duration = seconds_since(cluster_started)

    events = results["events"]
    clustered_articles = results["articles"]
    logger.info("Clustering done | events=%d | articles=%d | duration=%.1fs", len(events), len(clustered_articles), cluster_duration)

    if not events:
        logger.warning("No events created. Exiting without touching the database.")
        return

    # Decode URLs and download full text, only for the articles we keep
    logger.info("Enriching articles | count=%d", len(clustered_articles))
    enrich_started = datetime.now(timezone.utc)
    clustered_articles = enrich_articles(clustered_articles)
    logger.info("Enrichment done | articles=%d | duration=%.1fs", len(clustered_articles), seconds_since(enrich_started))

    # Fetch images for events, using the first article of each
    logger.info("Fetching event images | events=%d", len(events))
    images_started = datetime.now(timezone.utc)
    first_articles = {}
    for article in clustered_articles:
        first_articles.setdefault(article.cluster, article)

    images_fetched = 0
    with ThreadPoolExecutor(IMAGE_WORKERS) as pool:
        image_futures = [
            (event, pool.submit(get_image_from_link, str(first_articles[event.id].url)))
            for event in events if event.id in first_articles
        ]
        for event, future in image_futures:
            try:
                event.image = future.result()
                images_fetched += 1
                logger.debug("  [image] event=%s | source=%s", event.id[:8], first_articles[event.id].source)
            except Exception as e:
                logger.warning("  [image] event=%s | FAILED: %s", event.id[:8], e)
    logger.info("Images fetched | success=%d | failed=%d | duration=%.1fs", images_fetched, len(events) - images_fetched, seconds_since(images_started))

    # Database operations
    logger.info("-" * 60)
    logger.info("DATABASE OPERATIONS")

    db_started = datetime.now(timezone.utc)
    logger.info("Clearing database...")
    clear_db()
    logger.info("Database cleared")

    logger.info("Inserting clusters | count=%d", len(events))
    insert_clusters(events)
    logger.info("Clusters inserted")

    logger.info("Inserting articles | count=%d", len(clustered_articles))
    insert_articles(clustered_articles)
    logger.info("Articles inserted")
    logger.info("Database updated | duration=%.1fs", seconds_since(db_started))

    # Final summary
    total_duration = seconds_since(run_started)
    logger.info("=" * 60)
    logger.info("PIPELINE COMPLETE")
    logger.info("  Duration: %.1fs", total_duration)
    logger.info("  Sources: %d", len(SOURCES))
    logger.info("  Articles fetched: %d", len(all_articles))
    logger.info("  Articles after dedup: %d", len(unique_articles))
    logger.info("  Events created: %d", len(events))
    logger.info("  Articles clustered: %d", len(clustered_articles))
    # logger.info("  Images fetched: %d", images_fetched)
    logger.info("=" * 60)


if __name__ == "__main__":
    main()