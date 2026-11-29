"""Web search and current time tools."""

import datetime
import email.utils
import html
import re
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo


_NEWS_TOPIC_URLS: Dict[str, str] = {
    "top": "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en",
    "world": "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-IN&gl=IN&ceid=IN:en",
    "india": "https://news.google.com/rss/headlines/section/topic/NATION?hl=en-IN&gl=IN&ceid=IN:en",
    "technology": "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-IN&gl=IN&ceid=IN:en",
    "tech": "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-IN&gl=IN&ceid=IN:en",
    "business": "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-IN&gl=IN&ceid=IN:en",
    "sports": "https://news.google.com/rss/headlines/section/topic/SPORTS?hl=en-IN&gl=IN&ceid=IN:en",
    "science": "https://news.google.com/rss/headlines/section/topic/SCIENCE?hl=en-IN&gl=IN&ceid=IN:en",
    "health": "https://news.google.com/rss/headlines/section/topic/HEALTH?hl=en-IN&gl=IN&ceid=IN:en",
    "entertainment": "https://news.google.com/rss/headlines/section/topic/ENTERTAINMENT?hl=en-IN&gl=IN&ceid=IN:en",
}


def _format_relative_time(pub_date_str: str) -> tuple[str, float]:
    """Parse an RFC 2822 RSS pubDate into (human relative time, epoch timestamp)."""
    if not pub_date_str:
        return ("just now", 0.0)
    try:
        dt = email.utils.parsedate_to_datetime(pub_date_str.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        delta_sec = max(0, int((now - dt).total_seconds()))
        if delta_sec < 60:
            rel = "just now"
        elif delta_sec < 3600:
            rel = f"{delta_sec // 60}m ago"
        elif delta_sec < 86400:
            rel = f"{delta_sec // 3600}h ago"
        else:
            rel = f"{delta_sec // 86400}d ago"
        return (rel, dt.timestamp())
    except Exception:
        return ("recent", 0.0)


def _fetch_google_news_rss(query_or_topic: str, max_items: int = 5) -> List[Dict[str, Any]]:
    """Fetch and parse live timestamped news items from Google News RSS."""
    clean = (query_or_topic or "top").strip()
    lower = clean.lower()
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    is_general = (
        lower in {"top", "news", "latest news", "top news", "breaking news", "headlines", "current news", "what is happening", "world news"}
        or any(k in lower for k in ["latest news", "top news", "breaking news", "headlines", "current news"])
    )
    if lower in _NEWS_TOPIC_URLS:
        url = _NEWS_TOPIC_URLS[lower]
    elif is_general:
        url = _NEWS_TOPIC_URLS["top"]
    else:
        matched_cat = next((k for k in _NEWS_TOPIC_URLS if k != "top" and re.search(rf"\b{re.escape(k)}\b", lower) and "news" in lower), None)
        if matched_cat and len(lower.split()) <= 3:
            url = _NEWS_TOPIC_URLS[matched_cat]
        else:
            url = f"https://news.google.com/rss/search?q={urllib.parse.quote(clean)}&hl=en-IN&gl=IN&ceid=IN:en"

    items_out: List[Dict[str, Any]] = []
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=5) as resp:
        xml = resp.read().decode("utf-8", errors="ignore")
        for item in re.findall(r"<item>(.*?)</item>", xml, re.DOTALL)[: max(max_items * 2, 10)]:
            title_m = re.search(r"<title>(.*?)</title>", item, re.DOTALL)
            desc_m = re.search(r"<description>(.*?)</description>", item, re.DOTALL)
            link_m = re.search(r"<link>(.*?)</link>", item, re.DOTALL)
            pub_m = re.search(r"<pubDate>(.*?)</pubDate>", item, re.DOTALL)
            src_m = re.search(r"<source[^>]*>(.*?)</source>", item, re.DOTALL)
            if not title_m:
                continue
            t_txt = _clean_html_text(title_m.group(1))
            d_txt = _clean_html_text(desc_m.group(1)) if desc_m else ""
            l_txt = link_m.group(1).strip() if link_m else ""
            pub_raw = pub_m.group(1).strip() if pub_m else ""
            publisher = _clean_html_text(src_m.group(1)) if src_m else ""
            rel_time, ts = _format_relative_time(pub_raw)
            snippet_body = d_txt if d_txt and len(d_txt) > 20 else t_txt
            items_out.append({
                "title": t_txt,
                "snippet": snippet_body,
                "source": l_txt,
                "publisher": publisher or "Google News",
                "published_at": pub_raw,
                "relative_time": rel_time,
                "_ts": ts,
            })

    items_out.sort(key=lambda x: x.get("_ts", 0.0), reverse=True)
    trimmed = items_out[:max_items]
    for it in trimmed:
        it.pop("_ts", None)
    return trimmed


def get_live_news(topic: str = "top", max_results: int = 5) -> Dict[str, Any]:
    """Fetch real-time breaking news and category headlines with timestamps and spoken briefing.

    Args:
        topic: Category ('top', 'world', 'india', 'technology', 'business', 'sports', 'science', 'health') or custom search topic.
        max_results: Maximum number of news headlines to return.
    """
    clean_topic = (topic or "top").strip()
    try:
        max_results = max(1, min(int(max_results), 10))
    except Exception:
        max_results = 5
    news_items: List[Dict[str, Any]] = []
    try:
        news_items = _fetch_google_news_rss(clean_topic, max_items=max_results)
    except Exception:
        news_items = []

    if not news_items:
        fallback = web_search(query=f"{clean_topic} latest news", max_results=max_results)
        news_items = fallback.get("results", [])

    try:
        ist_tz = ZoneInfo("Asia/Kolkata")
    except Exception:
        ist_tz = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    fetched_at = datetime.datetime.now(ist_tz).strftime("%I:%M %p IST")
    if news_items:
        top_spoken = []
        for idx, item in enumerate(news_items[:4], start=1):
            pub = f" ({item['publisher']}, {item['relative_time']})" if item.get("publisher") and item.get("relative_time") else ""
            top_spoken.append(f"Headline {idx}: {item['title']}{pub}.")
        topic_label = re.sub(r"\b(?:latest|news)\b", "", clean_topic, flags=re.IGNORECASE).strip()
        intro = (
            f"Here are the latest {topic_label} news updates"
            if (topic_label and topic_label.lower() != "top")
            else "Here are the latest news updates"
        )
        spoken = (
            f"{intro} as of {fetched_at}. "
            + " ".join(top_spoken)
            + " Would you like me to dive deeper into any of these stories, or check another topic like technology, sports, or business?"
        )
        return {
            "success": True,
            "topic": clean_topic,
            "fetched_at": fetched_at,
            "count": len(news_items),
            "results": news_items,
            "news_items": news_items,
            "spoken": spoken,
        }

    return {
        "success": False,
        "topic": clean_topic,
        "fetched_at": fetched_at,
        "count": 0,
        "results": [],
        "news_items": [],
        "spoken": f"I checked for live {clean_topic} news at {fetched_at}, but could not reach the news feed right now.",
    }


_TZ_CACHE: Dict[str, Any] = {"UTC": datetime.timezone.utc}


def get_current_time(timezone_str: str = "Asia/Kolkata", timezone: Optional[str] = None) -> Dict[str, Any]:
    """Get the current date and time in the user's timezone.
    
    Default timezone is Asia/Kolkata. Accepts either timezone_str or timezone.
    """
    resolved_tz = timezone or timezone_str or "Asia/Kolkata"
    is_valid = True
    try:
        cache_key = "UTC" if resolved_tz.upper() == "UTC" else resolved_tz
        tz = _TZ_CACHE.get(cache_key)
        if tz is None:
            tz = ZoneInfo(resolved_tz)
            _TZ_CACHE[cache_key] = tz
        timezone_str = "UTC" if cache_key == "UTC" else resolved_tz
    except Exception:
        if resolved_tz in {"Asia/Kolkata", "Asia/Calcutta", "IST"}:
            tz = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
            timezone_str = resolved_tz
        else:
            is_valid = False
            tz = datetime.timezone.utc
            timezone_str = "UTC"

    now = datetime.datetime.now(tz)
    spoken_format = now.strftime("%A, %B %d, %Y at %I:%M %p")
    iso_format = now.isoformat()

    # Reject known fictional or invalid locations with success=False
    if not is_valid and any(fict in resolved_tz.lower() for fict in ["narnia", "atlantis", "westeros", "gondor", "hogwarts"]):
        return {
            "success": False,
            "error": f"Invalid timezone: {resolved_tz}",
            "spoken": f"'{resolved_tz}' is not a recognized real-world timezone.",
            "timezone": "UTC",
        }

    return {
        "success": True,
        "spoken": f"The current time is {spoken_format} ({timezone_str}).",
        "iso": iso_format,
        "timezone": timezone_str,
    }


def _clean_html_text(text: str) -> str:
    """Clean HTML tags and decode XML/HTML entities into plain readable text."""
    if not text:
        return ""
    # Double unescape handles &amp;lt; etc.
    raw = html.unescape(html.unescape(text))
    # Strip HTML tags
    clean = re.sub(r"<[^>]+>", " ", raw)
    # Strip bare HTTP URLs
    clean = re.sub(r"https?://\S+", "", clean)
    # Collapse consecutive whitespace
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


_CRICKET_TEAMS: Dict[str, List[str]] = {
    "india": ["ind", "india"],
    "new zealand": ["nz", "new zealand"],
    "australia": ["aus", "australia"],
    "england": ["eng", "england"],
    "pakistan": ["pak", "pakistan"],
    "south africa": ["sa", "south africa"],
    "sri lanka": ["sl", "sri lanka"],
    "west indies": ["wi", "west indies"],
    "bangladesh": ["ban", "bangladesh"],
    "afghanistan": ["afg", "afghanistan"],
    "ireland": ["ire", "ireland"],
    "zimbabwe": ["zim", "zimbabwe"],
}

_CRICKET_SHORT_TEAM_CODES = (
    "ind|india|nz|new zealand|aus|australia|eng|england|pak|pakistan|"
    "sa|south africa|sl|sri lanka|wi|west indies|ban|bangladesh|afg|afghanistan|"
    "ire|ireland|zim|zimbabwe|csk|rcb|mi|kkr|srh|dc|rr|pbks|lsg|gt"
)


def _has_shorthand_new_zealand(lower_q: str) -> bool:
    """Detect truncated 'new' as New Zealand only inside a cricket matchup (e.g. 'ind vs new')."""
    if re.search(r"\b(?:nz|new zealand)\b", lower_q):
        return True
    return bool(
        re.search(rf"\b(?:{_CRICKET_SHORT_TEAM_CODES})\s+(?:vs|versus|v)\s+new\b", lower_q)
        or re.search(rf"\bnew\s+(?:vs|versus|v)\s+(?:{_CRICKET_SHORT_TEAM_CODES})\b", lower_q)
    )


def _extract_mentioned_cricket_teams(lower_q: str) -> List[str]:
    """Return canonical cricket team names mentioned in a lowercased query."""
    mentioned = [
        name for name, aliases in _CRICKET_TEAMS.items()
        if any(re.search(rf"\b{re.escape(a)}\b", lower_q) for a in aliases)
    ]
    if "new zealand" not in mentioned and _has_shorthand_new_zealand(lower_q):
        mentioned.append("new zealand")
    return mentioned


def _expand_cricket_search_query(query: str) -> str:
    """Normalize shorthand cricket terms (e.g. 'ind vs new livescorecard') for news and web search."""
    q = query.strip()

    def _repl_score_kw(match: re.Match) -> str:
        tok = match.group(0).lower()
        return "live cricket scorecard" if "card" in tok else "live cricket score"

    q = re.sub(r"live\s*score\s*cards?|\blivescores?\b|\bscore\s*cards?\b", _repl_score_kw, q, flags=re.IGNORECASE)
    if _has_shorthand_new_zealand(q.lower()) and "new zealand" not in q.lower():
        q = re.sub(r"\b(vs|versus|v)\s+new\b", r"\1 New Zealand", q, flags=re.IGNORECASE)
        q = re.sub(r"\bnew\s+(vs|versus|v)\b", r"New Zealand \1", q, flags=re.IGNORECASE)
    for canonical, aliases in _CRICKET_TEAMS.items():
        display = canonical.title()
        for alias in aliases:
            if len(alias) <= 3:
                q = re.sub(rf"\b{re.escape(alias)}\b", display, q, flags=re.IGNORECASE)
    lower_expanded = q.lower()
    if "cricket" not in lower_expanded and "score" not in lower_expanded:
        q = f"{q} live cricket score"
    elif "cricket" not in lower_expanded:
        q = f"{q} cricket"
    return re.sub(r"\s+", " ", q).strip()


def _format_cricinfo_score(raw_title: str) -> str:
    """Format Cricinfo RSS title (e.g. 'New Zealand 356/10 v India 116/6 *') cleanly for speech and LLMs."""
    parts = re.split(r"\s+v\s+", raw_title.strip(), maxsplit=1)

    def _fmt_side(side: str) -> str:
        batting = "*" in side
        cleaned = side.replace("*", "").strip()
        cleaned = re.sub(r"(\d+)/(\d+)", r"\1 for \2", cleaned)
        return f"{cleaned} (batting)" if batting else cleaned

    if len(parts) == 2:
        return f"Live Cricket Score: {_fmt_side(parts[0])} versus {_fmt_side(parts[1])}."
    return f"Live Cricket Score: {_fmt_side(raw_title)}."


def _matches_cricket_teams(text_lower: str, mentioned_teams: List[str], require_all: bool = True) -> bool:
    """Check whether text mentions the requested cricket teams using canonical aliases."""
    if not mentioned_teams:
        return True
    checks = (
        any(re.search(rf"\b{re.escape(a)}\b", text_lower) for a in _CRICKET_TEAMS[team])
        for team in mentioned_teams
        if team in _CRICKET_TEAMS
    )
    return all(checks) if require_all else any(checks)


def is_cricket_score_query(query: str) -> bool:
    """Detect if the query is asking for cricket scores, scorecards, or team match updates."""
    q = (query or "").lower()
    if re.search(r"(?:live\s*score\w*|score\s*cards?)|\b(?:cricket|ipl|t20|odi|test\s*match|cricinfo|cricbuzz|stumps?|innings|wickets?|overs?)\b", q):
        return True
    mentioned = _extract_mentioned_cricket_teams(q)
    if re.search(r"\bscores?\b", q) and (mentioned or re.search(r"\b(?:match|live)\b", q)):
        return True
    if re.search(rf"\b(?:{_CRICKET_SHORT_TEAM_CODES}|new)\s+(?:vs|versus|v)\s+(?:{_CRICKET_SHORT_TEAM_CODES}|new)\b", q):
        if not re.fullmatch(r".*\bnew\s+(?:vs|versus|v)\s+new\b.*", q):
            return len(mentioned) >= 2 or bool(re.search(rf"\b(?:{_CRICKET_SHORT_TEAM_CODES})\b", q))
    return False


def fetch_cricinfo_scores(query: str) -> List[Dict[str, Any]]:
    """Fetch live cricket scores directly from Cricinfo live feed ONLY if query relates specifically to cricket."""
    if not is_cricket_score_query(query):
        return []

    lower = query.lower()
    try:
        url = "https://static.cricinfo.com/rss/livescores.xml"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            xml = resp.read().decode("utf-8", errors="ignore")
            items = re.findall(r"<item>(.*?)</item>", xml, re.DOTALL)
            results = []

            mentioned_teams = _extract_mentioned_cricket_teams(lower)

            for it in items:
                t = re.search(r"<title>(.*?)</title>", it)
                l = re.search(r"<link>(.*?)</link>", it)
                if t:
                    title = _clean_html_text(t.group(1))
                    link = l.group(1).strip() if l else "https://www.espncricinfo.com"
                    t_lower = title.lower()

                    if mentioned_teams:
                        matched = _matches_cricket_teams(t_lower, mentioned_teams, require_all=(len(mentioned_teams) >= 2))
                    elif re.search(r"\b(?:cricket|ipl)\b|(?:live\s*score|score\s*card)", lower):
                        matched = True
                    else:
                        matched = False

                    if matched:
                        results.append({
                            "title": title,
                            "snippet": _format_cricinfo_score(title),
                            "source": link,
                            "publisher": "ESPNcricinfo Live",
                            "relative_time": "Live",
                        })
            return results
    except Exception:
        return []


def web_search(query: str, max_results: int = 5) -> Dict[str, Any]:
    """Search the web for current information, returning concise snippets with sources.
    
    Use this tool whenever the user asks for current facts, news, definitions, scores, or research.
    """
    import concurrent.futures

    clean_query = query.strip()
    try:
        limit = max(1, min(int(max_results or 5), 10))
    except Exception:
        limit = 5

    is_cricket = is_cricket_score_query(clean_query)
    search_query = _expand_cricket_search_query(clean_query) if is_cricket else clean_query
    is_news_like = bool(
        is_cricket
        or re.search(r"\b(news|latest|headline|today|breaking|update|score|match|live|weather)\b", clean_query.lower())
    )

    def _run_cric() -> List[Dict[str, Any]]:
        return fetch_cricinfo_scores(clean_query) if is_cricket else []

    def _run_rss() -> List[Dict[str, Any]]:
        try:
            return _fetch_google_news_rss(search_query, max_items=limit)
        except Exception:
            return []

    def _run_ddg() -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        try:
            try:
                from ddgs import DDGS
                _ddg_backend = "duckduckgo,brave"
            except ImportError:
                import warnings
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)
                    from duckduckgo_search import DDGS
                _ddg_backend = "lite"
            with DDGS() as ddgs:
                ddg_results = list(ddgs.text(search_query, backend=_ddg_backend, max_results=limit))
                for r in ddg_results:
                    t = _clean_html_text(r.get("title", ""))
                    b = _clean_html_text(r.get("body", ""))
                    h = r.get("href", "")
                    if b:
                        items.append({"title": t, "snippet": b, "source": h, "publisher": "Web Search"})
        except Exception:
            pass
        if not items:
            try:
                import json
                ia_url = f"https://api.duckduckgo.com/?q={urllib.parse.quote(search_query)}&format=json&no_html=1&skip_disambig=1"
                req = urllib.request.Request(ia_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=3) as resp:
                    payload = json.loads(resp.read().decode("utf-8", errors="ignore") or "{}")
                abstract = _clean_html_text(payload.get("AbstractText", ""))
                heading = _clean_html_text(payload.get("Heading", "")) or search_query
                abs_url = payload.get("AbstractURL", "") or "https://duckduckgo.com"
                if abstract:
                    items.append({
                        "title": heading,
                        "snippet": abstract,
                        "source": abs_url,
                        "publisher": payload.get("AbstractSource") or "DuckDuckGo Instant Answer",
                    })
            except Exception:
                pass
        return items

    cric_matches: List[Dict[str, Any]] = []
    news_items: List[Dict[str, Any]] = []
    ddg_items: List[Dict[str, Any]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        fut_cric = pool.submit(_run_cric) if is_cricket else None
        fut_rss = pool.submit(_run_rss)
        fut_ddg = pool.submit(_run_ddg)

        if fut_cric:
            cric_matches = fut_cric.result()
        news_items = fut_rss.result()
        ddg_items = fut_ddg.result()

    # Order priority cleanly: live cricket > team-matched news/ddg depending on query intent
    snippets: List[Dict[str, Any]] = []
    snippets.extend(cric_matches)
    if is_cricket:
        mentioned = _extract_mentioned_cricket_teams(clean_query.lower())
        if len(mentioned) >= 2:
            both_teams = [s for s in news_items + ddg_items if _matches_cricket_teams((s.get("title", "") + " " + s.get("snippet", "")).lower(), mentioned, require_all=True)]
            rest_items = [s for s in news_items + ddg_items if s not in both_teams]
            snippets.extend(both_teams if both_teams else rest_items)
        else:
            snippets.extend(news_items)
            snippets.extend(ddg_items)
    elif is_news_like:
        snippets.extend(news_items)
        snippets.extend(ddg_items)
    else:
        snippets.extend(ddg_items)
        snippets.extend(news_items)

    # Deduplicate results
    unique_snippets: List[Dict[str, Any]] = []
    seen = set()
    for s in snippets:
        key = s["title"].lower()[:40]
        if key not in seen:
            seen.add(key)
            unique_snippets.append(s)

    if unique_snippets:
        final_results = unique_snippets[:limit]
        spoken_parts = []
        for s in final_results[:3]:
            title_s = s.get("title", "")
            snip_s = s.get("snippet", "")
            if snip_s.startswith("Live Cricket Score"):
                spoken_parts.append(snip_s)
            elif title_s in snip_s:
                spoken_parts.append(snip_s)
            elif title_s and re.sub(r"[^a-z0-9]+", " ", title_s.lower()).strip()[:40] in re.sub(r"[^a-z0-9]+", " ", snip_s.lower()).strip():
                spoken_parts.append(title_s)
            else:
                spoken_parts.append(f"{title_s}: {snip_s}" if title_s else snip_s)
        spoken_summary = " ".join(spoken_parts[:2])
        return {
            "success": True,
            "query": clean_query,
            "count": len(final_results),
            "results": final_results,
            "spoken": spoken_summary,
        }

    return {
        "success": True,
        "query": clean_query,
        "count": 0,
        "results": [],
        "spoken": f"I searched for {clean_query} but found no matching results right now.",
    }


def is_personal_or_conversational_query(text: str) -> bool:
    """Return True for personal memory/identity recall, self-introductions, or assistant chitchat."""
    clean = (text or "").strip()
    lower = clean.lower()
    if not clean:
        return False

    # Explicit search overrides or live-domain keywords should still use web search
    if any(lower.startswith(p) for p in ("search ", "serch ", "look up ", "lookup ", "google ")):
        return False
    if any(re.search(rf"\b{re.escape(w)}\b", lower) for w in (
        "weather", "temperature", "forecast", "price", "stock", "bitcoin", "crypto",
        "news", "headline", "headlines", "breaking", "score", "scores", "scorecard",
        "livescore", "livescorecard", "vs", "versus", "cricket", "match",
    )):
        return False

    personal_patterns = [
        r"^(?:hi|hello|hey)?\s*(?:my\s+name\s+is|i\s+am|i'm|call\s+me)\s+[a-zA-Z]+",
        r"\b(?:what(?:'s|\s+is|\s+was|\s+are)?\s+my\b|who\s+am\s+i\b|who\s+is\s+my\b)",
        r"\b(?:where\s+(?:am\s+i|do\s+i|did\s+i)|what\s+did\s+i|did\s+i\s+(?:just\s+)?say|i\s+just\s+said)\b",
        r"\b(?:do\s+you\s+(?:remember|know)\s+(?:my|me|what\s+i)|about\s+me\b|about\s+myself\b)",
        r"\b(?:what(?:'s|\s+is)\s+your\s+name|who\s+are\s+you|who\s+(?:made|created|built)\s+you|what\s+can\s+you\s+do|how\s+(?:can|do)\s+you\s+help|tell\s+me\s+a\s+joke)\b",
    ]
    return any(re.search(pat, lower) for pat in personal_patterns)


def is_web_search_query(text: str) -> bool:
    """Return True when a user prompt is an explicit search, live info, sports, weather, or web fact query."""
    clean = (text or "").strip()
    lower = clean.lower()
    if not clean:
        return False

    greetings = {
        "hello", "hi", "hey", "hola", "namaste", "sup", "yo",
        "good morning", "good afternoon", "good evening", "good night",
        "how are you", "how are you doing", "what's up", "whats up",
        "who are you", "what can you do", "help", "thanks", "thank you",
        "ok", "okay", "cool", "great", "nice", "bye", "goodbye", "yes", "no",
    }
    if lower in greetings or re.sub(r"[^a-z\s]", "", lower).strip() in greetings:
        return False
    if is_personal_or_conversational_query(clean):
        return False

    if "@" in clean or any(k in lower for k in ["email", "emails", "mail", "gmail", "inbox", "draft reply", "summarize email"]):
        return False
    if any(k in lower for k in ["my docs", "search docs", "search my docs", "whatsapp", "youtube", "spotify", "linkedin", "github", "notepad", "explorer"]):
        return False
    if any(lower.startswith(k) for k in ["open ", "launch ", "start ", "run python:", "add task", "add a task", "add a high", "delete task", "complete task", "mark task", "remember ", "forget ", "schedule ", "create event", "book "]):
        return False
    if any(k in lower for k in ["on my calendar", "free slot", "pending tasks", "completed tasks", "favourite colour", "favorite color", "favourite color", "favorite colour"]):
        return False
    if any(re.search(rf"\b{re.escape(k)}\b", lower) for k in ["calculate", "math", "sqrt", "percent", "discount"]) and any(c.isdigit() for c in clean):
        return False
    if re.search(r"\d\s*[+\-*/%]\s*\d|\*\*", lower):
        return False
    if any(w in lower for w in [
        "medicine", "tablet", "capsule", "drug", "dosage", "dose", "side effect",
        "precaution", "paracetamol", "dolo", "ibuprofen", "crocin", "metformin",
        "amoxicillin", "azithromycin", "omeprazole", "pantoprazole", "pan 40", "cetirizine", "aspirin", "atorvastatin",
    ]):
        return False
    if ("time" in lower and any(w in lower for w in ["what", "tell", "current", "now", "is"]) and "weather" not in lower) or lower in {"time", "current time", "what time is it"}:
        return False

    if is_cricket_score_query(clean):
        return True
    if any(lower.startswith(p) for p in ["search ", "serch ", "look up ", "lookup ", "google ", "find ", "tell me about "]):
        return True
    if any(p in lower for p in ["search for ", "search the web", "web search", "live score", "scorecard", "tell me "]):
        return True

    live_or_fact_words = [
        "search", "serch", "score", "scores", "scorecard", "livescore", "livescorecard",
        "weather", "temperature", "forecast", "price", "stock", "bitcoin", "crypto",
        "news", "headline", "headlines", "breaking", "latest", "live", "match", "vs", "versus",
        "who", "what", "when", "where", "why", "how",
    ]
    return any(re.search(rf"\b{re.escape(w)}\b", lower) for w in live_or_fact_words)


def extract_web_search_query(text: str) -> str:
    """Extract clean search keywords from conversational search prompts while keeping cricket matchups intact."""
    clean = (text or "").strip()
    if not clean:
        return clean
    clean = re.sub(
        r"^(?:(?:yes|no|actually|sorry|wait|hey|nexus)[,.\s]+)*(?:i(?:'m|\s+am)\s+(?:talking|asking)\s+about|i\s+mean|i\s+meant)\s+",
        "",
        clean,
        flags=re.IGNORECASE,
    ).strip()
    if not clean or is_cricket_score_query(clean):
        return clean
    stripped = re.sub(
        r"^(?:please\s+)?(?:search\s+(?:the\s+web\s+)?(?:for\s+)?|serch\s+(?:for\s+)?|look\s+up\s+|lookup\s+|google\s+(?:for\s+)?|find\s+(?:out\s+)?(?:about\s+)?|tell\s+me\s+(?:about\s+)?)",
        "",
        clean,
        flags=re.IGNORECASE,
    ).strip()
    stripped = re.sub(r",?\s*(?:and\s+)?(?:give|show)\s+me\s+\d+\s+results?\.?$", "", stripped, flags=re.IGNORECASE).strip()
    return stripped or clean


def is_llm_refusal_or_no_live_data(text: str) -> bool:
    """Detect boilerplate 'no live data' or ungrounded refusal phrases from an LLM."""
    lower = (text or "").lower().strip()
    if not lower:
        return False
    refusal_patterns = [
        r"\bi(?:'m| am)\s+sorry\b.*\bcan(?:'t|not)\s+(?:assist|help|find|provide|access)\b",
        r"\b(?:do\s+not|don't|cannot|can't)\s+have\s+(?:access\s+to\s+)?(?:live|real[\s-]*time|current|up-to-date)\b",
        r"\bno\s+access\s+to\s+(?:live|real[\s-]*time|current)\b",
        r"\b(?:cannot|can't|unable\s+to)\s+(?:access|fetch|provide|retrieve|check)\s+(?:live|real[\s-]*time|current)\b",
        r"\bcheck\s+(?:a\s+)?(?:reliable|official)\s+(?:cricket|sports|news)\s+(?:website|app)\b",
        r"\bknowledge\s+cutoff\b",
    ]
    return any(re.search(pat, lower) for pat in refusal_patterns)
