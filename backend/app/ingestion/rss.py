import re
import requests
import trafilatura
import feedparser as fp
from io import BytesIO
from html import unescape
from datetime import datetime 
from urllib.parse import urlsplit
from urllib.request import BaseHandler
from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dateutil.parser import parse
from pydantic import BaseModel, HttpUrl
from googlenewsdecoder import gnewsdecoder


class Article(BaseModel):
    id: str | None
    title: str
    url: HttpUrl
    description: str | None = None
    author: str | None = None
    published_at: datetime | None = None
    source: str
    cluster: str | None


FEED_TIMEOUT = 20
GOOGLE_NEWS_HOST = "news.google.com"

BAD_PATTERNS = [
    r"^login$",
    r"^sign in$",
    r"^subscribe",
    r"^advertisement",
    r"^also read",
    r"^latest news$",
    r"^photos?$",
    r"^videos?$",
    r"\d{1,2}\s([a-z]|[A-Z])+\s\d{1,4}"
]


def is_bad_title(title: str) -> bool:
    title = title.strip()

    # Obvious boilerplate
    if any(re.search(pattern, title, re.IGNORECASE) for pattern in BAD_PATTERNS):
        return True

    # Date-like title
    try:
        parse(title, fuzzy=False)
        return True
    except (ValueError, TypeError, OverflowError):
        pass

    return False


def extract_article_text(article_url: str) -> str | None:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/140.0 Safari/537.36"
        )
    }

    try:
        response = requests.get(
            article_url,
            headers=headers,
            timeout=15,
        )

        response.raise_for_status()

        text = trafilatura.extract(
            response.text,
            url=article_url,
            favor_precision=True,
        )

        return text

    except requests.RequestException as e:
        print(f"Failed to fetch {article_url}: {e}")
        return None

    except Exception as e:
        print(f"Failed to extract {article_url}: {e}")
        return None


class FeedTimeout(BaseHandler):
    # fp.parse(url) has no timeout option of its own
    def http_request(self, request):
        request.timeout = FEED_TIMEOUT
        return request

    https_request = http_request


def read_feed(outlet: str) -> fp.FeedParserDict:
    try:
        # Same user agent as fp.parse(url), some sites serve feeds differently to browsers
        response = requests.get(
            outlet,
            headers={"User-Agent": fp.USER_AGENT, "Accept": fp.http.ACCEPT_HEADER},
            timeout=FEED_TIMEOUT,
        )
        response.raise_for_status()

        return fp.parse(
            BytesIO(response.content),
            response_headers={
                "content-type": response.headers.get("content-type", ""),
                "content-location": response.url,
            },
        )

    except requests.RequestException as e:
        print(f"Failed to fetch feed {outlet}, retrying with feedparser: {e}")
        return fp.parse(outlet, handlers=[FeedTimeout()])


def clean_summary(summary: str | None) -> str:
    text = re.sub(r"<[^>]+>", " ", summary or "")
    return re.sub(r"\s+", " ", unescape(text)).strip()


def parse_entry(entry, source_name: str, google_news: bool) -> Article | None:
    better_title = unescape(entry.get("title")).strip()
    better_title = re.sub(r"<[^>]+>", "", better_title)
    better_title = re.sub(r"\s\|\s\w*", "", better_title)
    better_title = re.sub(r"\s+", " ", better_title).strip()

    if google_news and " -" in better_title:
        better_title = better_title[::-1].split("- ")[1][::-1]

    if is_bad_title(entry.get("title")):
        return None

    try:
        better_date = datetime.strptime(entry.get("published"),"%a, %d %b %Y %H:%M:%S %z")
    except (TypeError, ValueError):
        try:
            better_date = datetime.strptime(entry.get("published"),"%a, %d %b %Y %H:%M:%S GMT")
        except (TypeError, ValueError):
            better_date = datetime.now()

    return Article(
        id=None,
        title=better_title,
        url=entry.get("link"),
        description=better_title if google_news else clean_summary(entry.get("summary")),
        author=entry.get("author"),
        published_at=better_date,
        source=source_name,
        cluster=None
    )


def fetch_feed(outlet: str, source_name: str = "unknown", google_news = False) -> list[Article]:
    articles_list = []

    for entry in read_feed(outlet).entries:
        try:
            article = parse_entry(entry, source_name, google_news)
        except Exception as e:
            print(f"Skipped entry {entry.get('link')} in {outlet}: {e}")
            continue

        if article is not None:
            articles_list.append(article)

    return articles_list


def decode_google_url(url: str) -> HttpUrl | None:
    try:
        result = gnewsdecoder(url)
        if not result.get("decoded_url"):
            raise ValueError(result.get("message"))
        decoded = HttpUrl(result["decoded_url"])
        if decoded.host == GOOGLE_NEWS_HOST:
            raise ValueError("decoder returned a Google News URL")
        return decoded

    except Exception as e:
        print(f"Failed to decode {url}: {e}")
        return None


def enrich_articles(articles: list[Article], max_workers: int = 16, per_host: int = 2) -> list[Article]:
    enriched = list(articles)
    queues = defaultdict(deque)
    active = Counter()
    running = {}
    downloaded = 0
    decode_failures = 0

    for i, article in enumerate(enriched):
        queues[article.url.host].append(i)

    with ThreadPoolExecutor(max_workers) as pool:
        while running or any(queues.values()):
            # Longest queues first. A job is only submitted once its host has a free slot,
            # so workers never wait on a busy host.
            for host in sorted(queues, key=lambda h: len(queues[h]), reverse=True):
                while queues[host] and active[host] < per_host and len(running) < max_workers:
                    i = queues[host].popleft()
                    task = decode_google_url if host == GOOGLE_NEWS_HOST else extract_article_text
                    running[pool.submit(task, str(enriched[i].url))] = (host, i)
                    active[host] += 1

            done, _ = wait(running, return_when=FIRST_COMPLETED)

            for future in done:
                host, i = running.pop(future)
                active[host] -= 1
                result = None if future.exception() else future.result()

                if host == GOOGLE_NEWS_HOST:
                    if result:
                        enriched[i] = enriched[i].model_copy(update={"url": result})
                        queues[result.host].append(i)
                    else:
                        decode_failures += 1
                elif result:
                    enriched[i] = enriched[i].model_copy(update={"description": result})
                    downloaded += 1

    print(
        f"Enriched articles | total={len(enriched)} | downloaded={downloaded} "
        f"| fell back={len(enriched) - downloaded} | decode failures={decode_failures}"
    )

    return enriched

# print(fetch_feed(
#     outlet="https://news.google.com/rss/search?q=site%3Atelegraphindia.com&hl=en-IN&gl=IN&ceid=IN:en"
# )[0].published_at)

# print()

# print(fetch_feed(
#     outlet="https://www.hindustantimes.com/feeds/rss/india-news/rssfeed.xml"
# )[0])