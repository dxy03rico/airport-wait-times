"""
Reddit scraper for airport wait time reports.
Fetches recent posts AND comments mentioning airport security wait times.

FRESHNESS RULE: Only reports from the last 6 hours are kept.
"""

import re
import asyncio
import logging
import time
from datetime import datetime, timezone

import httpx

logger = logging.getLogger(__name__)

# ── 6-hour freshness cutoff (seconds) ──
MAX_AGE_SECONDS = 6 * 3600

# Airport code -> alternative text names for matching
AIRPORT_ALIASES = {
    "ATL": ["atlanta airport", "hartsfield"],
    "IAH": ["houston intercontinental", "bush intercontinental"],
    "ORD": ["o'hare", "ohare", "o hare"],
    "DFW": ["dallas fort worth", "dallas/fort worth", "dfw airport"],
    "DEN": ["denver international", "denver airport", " dia "],
    "JFK": ["kennedy airport", "jfk airport"],
    "LAX": ["lax airport", "los angeles airport"],
    "SFO": ["san francisco airport", "sfo airport"],
    "MIA": ["miami airport", "miami international"],
    "SEA": ["seatac", "seattle tacoma", "sea-tac"],
    "EWR": ["newark liberty", "newark airport"],
    "MCO": ["orlando airport", "orlando international"],
    "LGA": ["laguardia", "la guardia"],
    "PHX": ["phoenix sky harbor", "phoenix airport"],
    "CLT": ["charlotte airport", "charlotte douglas"],
    "LAS": ["las vegas airport", "harry reid", "mccarran"],
    "MSP": ["minneapolis airport", "minneapolis st paul"],
    "DTW": ["detroit airport", "detroit metro"],
    "BOS": ["boston logan", "logan airport"],
    "PHL": ["philadelphia airport", "philly airport"],
    "FLL": ["fort lauderdale airport", "fll airport"],
    "BWI": ["baltimore airport", "bwi airport"],
    "IAD": ["dulles airport", "washington dulles"],
    "DCA": ["reagan national", "reagan airport"],
    "SLC": ["salt lake city airport", "slc airport"],
    "SAN": ["san diego airport"],
    "TPA": ["tampa airport", "tampa international"],
    "PDX": ["portland airport", "pdx airport"],
    "HNL": ["honolulu airport"],
    "AUS": ["austin airport", "austin bergstrom"],
    "BNA": ["nashville airport"],
    "MSY": ["new orleans airport", "louis armstrong airport"],
    "RDU": ["raleigh durham", "rdu airport"],
    "STL": ["st louis airport", "lambert airport"],
    "SJC": ["san jose airport"],
    "OAK": ["oakland airport"],
    "PIT": ["pittsburgh airport"],
    "IND": ["indianapolis airport"],
    "CLE": ["cleveland airport", "hopkins airport"],
    "CMH": ["columbus airport", "john glenn airport"],
}

SUBREDDITS = ["travel", "flights", "TSA", "airports", "TravelHacks"]

SEARCH_QUERIES = [
    "TSA wait time",
    "airport security line",
    "security checkpoint wait",
    "airport wait hours",
    "TSA line today",
]

HEADERS = {
    "User-Agent": "AirportWaitTimes/1.0 (educational project; contact: none)"
}


def find_airport_code(text: str, valid_codes: list[str]) -> str | None:
    """Find an airport code mentioned in text."""
    text_upper = text.upper()
    text_lower = text.lower()

    for code in valid_codes:
        if re.search(rf'\b{code}\b', text_upper):
            return code

    for code, aliases in AIRPORT_ALIASES.items():
        if code not in valid_codes:
            continue
        for alias in aliases:
            if alias in text_lower:
                return code

    return None


def extract_wait_minutes(text: str) -> int | None:
    """Extract wait time in minutes from text."""
    t = text.lower()

    # "X hours and Y minutes"
    hm = re.search(
        r'(\d+)\s*(?:hour|hr)s?\s*(?:and\s*)?(\d+)\s*(?:minute|min)s?', t
    )
    if hm:
        total = int(hm.group(1)) * 60 + int(hm.group(2))
        if 5 <= total <= 600:
            return total

    # "X.Y hours"
    dec = re.search(r'(\d+\.\d+)\s*(?:hour|hr)s?', t)
    if dec:
        total = int(float(dec.group(1)) * 60)
        if 5 <= total <= 600:
            return total

    # "X hours"
    hr = re.search(r'(\d+)\s*(?:hour|hr)s?', t)
    if hr and not hm:
        total = int(hr.group(1)) * 60
        if 5 <= total <= 600:
            return total

    # "X minutes" / "X min"
    mn = re.search(r'(\d+)\s*(?:minute|min)s?', t)
    if mn:
        total = int(mn.group(1))
        if 5 <= total <= 600:
            return total

    # "waited X" — assume minutes
    wt = re.search(r'wait(?:ed|ing)?\s+(?:for\s+)?(\d+)', t)
    if wt:
        val = int(wt.group(1))
        if 5 <= val <= 300:
            return val

    return None


def _is_fresh(created_utc: float) -> bool:
    """Return True if created_utc is within the last MAX_AGE_SECONDS."""
    return (time.time() - created_utc) < MAX_AGE_SECONDS


def _make_report(
    code: str, wait: int, title: str, created: float,
    subreddit: str, permalink: str, source_type: str = "post",
) -> dict:
    age_sec = time.time() - created
    if age_sec < 3600:
        age_label = f"{int(age_sec / 60)}m ago"
    else:
        age_label = f"{age_sec / 3600:.1f}h ago"

    return {
        "code": code,
        "wait_minutes": wait,
        "source": "reddit",
        "source_type": source_type,  # "post" or "comment"
        "title": title[:140],
        "subreddit": subreddit,
        "url": f"https://reddit.com{permalink}",
        "timestamp": created,
        "age_label": age_label,
        "reported_at": datetime.fromtimestamp(
            created, tz=timezone.utc
        ).strftime("%H:%M UTC"),
    }


async def _fetch_comments_for_thread(
    client: httpx.AsyncClient,
    permalink: str,
    airport_codes: list[str],
) -> list[dict]:
    """Fetch comments from a specific Reddit thread and parse them."""
    reports = []
    try:
        url = f"https://www.reddit.com{permalink}.json"
        resp = await client.get(url, params={"limit": 50, "sort": "new"})
        if resp.status_code != 200:
            return reports

        data = resp.json()
        if not isinstance(data, list) or len(data) < 2:
            return reports

        comments = data[1].get("data", {}).get("children", [])
        for c in comments:
            if c.get("kind") != "t1":
                continue
            cd = c.get("data", {})
            body = cd.get("body", "")
            created = cd.get("created_utc", 0)

            if not _is_fresh(created):
                continue

            code = find_airport_code(body, airport_codes)
            if not code:
                continue

            wait = extract_wait_minutes(body)
            if not wait:
                continue

            reports.append(
                _make_report(
                    code=code,
                    wait=wait,
                    title=body[:140],
                    created=created,
                    subreddit=cd.get("subreddit", ""),
                    permalink=cd.get("permalink", permalink),
                    source_type="comment",
                )
            )
    except Exception as e:
        logger.debug(f"Comment fetch error: {e}")

    return reports


async def fetch_reddit_reports(airport_codes: list[str]) -> list[dict]:
    """
    Fetch and parse recent Reddit posts + comments about airport wait times.

    FRESHNESS: Only returns items posted within the last 6 hours.
    Also fetches comments from relevant threads for more real-time data.
    """
    reports = []
    seen_ids: set[str] = set()
    thread_urls: list[str] = []  # threads to check comments

    async with httpx.AsyncClient(
        headers=HEADERS, timeout=15, follow_redirects=True
    ) as client:
        # ── Phase 1: Search posts ──
        for subreddit in SUBREDDITS:
            for query in SEARCH_QUERIES:
                try:
                    resp = await client.get(
                        f"https://www.reddit.com/r/{subreddit}/search.json",
                        params={
                            "q": query,
                            "sort": "new",
                            "restrict_sr": "on",
                            "t": "day",  # last 24h only
                            "limit": 20,
                        },
                    )

                    if resp.status_code == 429:
                        logger.warning("Reddit rate-limited, backing off 15s")
                        await asyncio.sleep(15)
                        continue

                    if resp.status_code != 200:
                        continue

                    data = resp.json()
                    children = data.get("data", {}).get("children", [])

                    for child in children:
                        post = child.get("data", {})
                        pid = post.get("id")
                        if not pid or pid in seen_ids:
                            continue
                        seen_ids.add(pid)

                        created = post.get("created_utc", 0)

                        # ★ Freshness filter: skip if > 6 hours old
                        if not _is_fresh(created):
                            # Still collect thread URL for comment scanning
                            permalink = post.get("permalink", "")
                            if permalink and post.get("num_comments", 0) > 2:
                                thread_urls.append(permalink)
                            continue

                        title = post.get("title", "")
                        selftext = post.get("selftext", "")
                        combined = f"{title} {selftext}"

                        code = find_airport_code(combined, airport_codes)
                        if not code:
                            # Thread might have relevant comments
                            permalink = post.get("permalink", "")
                            if permalink and post.get("num_comments", 0) > 2:
                                thread_urls.append(permalink)
                            continue

                        wait = extract_wait_minutes(combined)
                        if not wait:
                            permalink = post.get("permalink", "")
                            if permalink and post.get("num_comments", 0) > 2:
                                thread_urls.append(permalink)
                            continue

                        permalink = post.get("permalink", "")
                        reports.append(
                            _make_report(
                                code=code,
                                wait=wait,
                                title=title,
                                created=created,
                                subreddit=post.get("subreddit", subreddit),
                                permalink=permalink,
                                source_type="post",
                            )
                        )

                        # Also check comments on this relevant thread
                        if permalink and post.get("num_comments", 0) > 0:
                            thread_urls.append(permalink)

                except Exception as e:
                    logger.warning(f"Reddit error r/{subreddit} q='{query}': {e}")

                await asyncio.sleep(2)

        # ── Phase 2: Fetch comments from relevant threads ──
        # Limit to 10 threads to respect rate limits
        unique_threads = list(dict.fromkeys(thread_urls))[:10]
        for permalink in unique_threads:
            comment_reports = await _fetch_comments_for_thread(
                client, permalink, airport_codes
            )
            for cr in comment_reports:
                # Deduplicate by content similarity
                key = f"{cr['code']}_{cr['wait_minutes']}_{int(cr['timestamp'])}"
                if key not in seen_ids:
                    seen_ids.add(key)
                    reports.append(cr)
            await asyncio.sleep(2)

    # ── Final freshness filter (belt-and-suspenders) ──
    reports = [r for r in reports if _is_fresh(r["timestamp"])]

    reports.sort(key=lambda r: r["timestamp"], reverse=True)
    logger.info(
        f"Reddit scraper: {len(reports)} fresh reports (<6h) "
        f"from {len(seen_ids)} items, {len(unique_threads)} threads checked"
    )
    return reports
