"""Market news + sentiment + economic calendar aggregator for the UI.

Pulls three things and packages them for the front-end news panel:

* SPY day stats from Yahoo Finance's public chart endpoint (no API key).
* Headlines from Yahoo Finance's RSS feed for SPY (no API key). Optionally
  augmented with IBKR's news API when a news subscription is available.
* Today's high-impact USD events from Forex Factory's free weekly JSON.

Results are cached in-memory for ``CACHE_TTL`` seconds so the UI can poll
without hammering external services.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, List, Optional
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger(__name__)

CACHE_TTL = 300  # seconds — refresh at most every 5 min
HTTP_TIMEOUT = 8.0
ET_TZ = ZoneInfo("America/New_York")

# Public market-news RSS feeds. Yahoo's ticker-scoped RSS
# (feeds.finance.yahoo.com/rss/2.0/headline?s=SPY) was historically the
# obvious choice but has been semi-abandoned — it frequently returns
# articles from months or years ago. The feeds below are actively
# maintained by their publishers and updated multiple times per hour.
RSS_FEEDS = [
    ("MarketWatch",         "https://feeds.marketwatch.com/marketwatch/topstories/"),
    ("MarketWatch Markets", "https://feeds.marketwatch.com/marketwatch/marketpulse/"),
    ("CNBC Top News",       "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
    ("CNBC Markets",        "https://www.cnbc.com/id/20409666/device/rss/rss.html"),
    ("Seeking Alpha",       "https://seekingalpha.com/market_currents.xml"),
]
# Drop headlines older than this many hours — keeps the panel focused on
# "today's" market pulse rather than a graveyard of stale articles.
MAX_HEADLINE_AGE_HOURS = 24
FOREX_FACTORY_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

# IBKR news providers that ship over the TWS API. The user must enable
# them under Global Configuration → API → News Configuration in TWS / IB
# Gateway, and BZ additionally requires the "Benzinga Breaking News via
# API" research subscription. ``reqNewsProvidersAsync`` returns only the
# codes the account is actually entitled to.
IBKR_PROVIDER_NAMES = {
    "BRFG":    "Briefing.com (General)",
    "BRFUPDN": "Briefing.com (Analyst Actions)",
    "DJNL":    "Dow Jones Newsletters",
    "DJ-N":    "Dow Jones Newswires",
    "DJ-RT":   "Dow Jones Real-Time",
    "BZ":      "Benzinga Pro",
    "FLY":     "theFly.com",
}
IBKR_HEADLINES_PER_PROVIDER = 10

# Headers — Yahoo blocks bare python-httpx UA.
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/xml, */*",
}

POSITIVE_WORDS = {
    "rally", "rallies", "surge", "surges", "soar", "soars", "jump", "jumps",
    "gain", "gains", "rise", "rises", "rose", "up", "higher", "beat", "beats",
    "strong", "growth", "bullish", "record", "outperform", "upgrade",
    "upgraded", "boost", "boosted", "optimism", "optimistic", "positive",
    "recovery", "rebound", "rebounds", "expansion", "profit", "profits",
}
NEGATIVE_WORDS = {
    "fall", "falls", "fell", "drop", "drops", "plunge", "plunges", "slump",
    "slumps", "tumble", "tumbles", "sink", "sinks", "loss", "losses", "down",
    "lower", "miss", "missed", "weak", "decline", "declines", "bearish",
    "recession", "warning", "warns", "cuts", "cut", "downgrade", "downgraded",
    "concern", "concerns", "fear", "fears", "selloff", "sell-off", "crash",
    "inflation", "tariff", "tariffs", "layoff", "layoffs",
}
_WORD_RE = re.compile(r"[a-zA-Z][a-zA-Z\-]+")


@dataclass
class Headline:
    title: str
    source: str
    url: str
    published: Optional[str]  # ISO8601
    sentiment: float          # [-1, 1]
    relevancy: Optional[int] = None  # 0-100, None when not scored


@dataclass
class EconomicEvent:
    time_et: Optional[str]    # "HH:MM" in ET, or None for all-day
    title: str
    country: str
    impact: str               # "high" / "medium" / "low"
    actual: Optional[str]
    forecast: Optional[str]
    previous: Optional[str]


@dataclass
class SpyTrend:
    last: Optional[float]
    prior_close: Optional[float]
    open: Optional[float]
    day_high: Optional[float]
    day_low: Optional[float]
    change: Optional[float]
    change_pct: Optional[float]
    trend: str                # "up" / "down" / "flat"


@dataclass
class MarketNewsPayload:
    spy: SpyTrend
    sentiment: dict
    headlines: List[Headline] = field(default_factory=list)
    economic: List[EconomicEvent] = field(default_factory=list)
    fetched_at: str = ""
    sources: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    ibkr_providers: List[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "spy": asdict(self.spy),
            "sentiment": self.sentiment,
            "headlines": [asdict(h) for h in self.headlines],
            "economic": [asdict(e) for e in self.economic],
            "fetched_at": self.fetched_at,
            "sources": self.sources,
            "errors": self.errors,
            "ibkr_providers": self.ibkr_providers,
        }


# --- Sentiment scoring -----------------------------------------------------

def score_text(text: str) -> float:
    """Return a sentiment score in [-1, 1] from naive keyword counting."""
    if not text:
        return 0.0
    words = {w.lower() for w in _WORD_RE.findall(text)}
    pos = len(words & POSITIVE_WORDS)
    neg = len(words & NEGATIVE_WORDS)
    if pos == 0 and neg == 0:
        return 0.0
    return (pos - neg) / max(pos + neg, 1)


def label_score(score: float) -> str:
    if score >= 0.2:
        return "bullish"
    if score <= -0.2:
        return "bearish"
    return "neutral"


# --- Network fetchers ------------------------------------------------------

# Prior-close cache: maps "YYYY-MM-DD" (today's ET date) -> prior daily close.
# Refreshed once per session to avoid re-pulling IBKR daily bars on every poll.
_prior_close_cache: dict[str, float] = {}


async def _fetch_prior_close_ibkr(ibkr_client: Any) -> Optional[float]:
    """Return SPY's prior daily close via IBKR historical daily bars, cached per session date."""
    if ibkr_client is None:
        return None
    today_et = datetime.now(ET_TZ).date().isoformat()
    if today_et in _prior_close_cache:
        return _prior_close_cache[today_et]
    try:
        from ib_async import Stock
        contract = Stock("SPY", "SMART", "USD")
        qualify = getattr(ibkr_client, "qualify_stock", None)
        if qualify is not None:
            qualified = await qualify("SPY")
            if qualified is not None:
                contract = qualified
        df = await ibkr_client.historical_bars(
            contract, duration="5 D", bar_size="1 day", what_to_show="TRADES", use_rth=True,
        )
        if df is None or df.empty or "close" not in df.columns:
            return None
        # Last fully-closed daily bar prior to today. If the last bar's
        # date equals today (live session), use the one before.
        closes = df["close"].dropna()
        if closes.empty:
            return None
        last_idx = closes.index[-1]
        try:
            last_date = last_idx.date()
        except AttributeError:
            last_date = None
        prior = float(closes.iloc[-2]) if (last_date and last_date.isoformat() == today_et and len(closes) >= 2) else float(closes.iloc[-1])
        _prior_close_cache[today_et] = prior
        return prior
    except Exception as e:  # noqa: BLE001
        log.debug("IBKR prior-close fetch failed: %s", e)
        return None


async def _compute_spy_trend(scalper_feed: Any, ibkr_client: Any) -> tuple[SpyTrend, Optional[str]]:
    """Build SPY day stats from the live scalper feed + IBKR prior close."""
    if scalper_feed is None:
        return (
            SpyTrend(None, None, None, None, None, None, None, "flat"),
            "spy_trend: scalper feed unavailable",
        )
    try:
        today_et = datetime.now(ET_TZ).date()
        bars = list(getattr(scalper_feed, "bars_1m", []) or [])
        today_bars = [b for b in bars if getattr(b, "ts", None) and b.ts.astimezone(ET_TZ).date() == today_et]
        last = None
        open_ = None
        day_high = None
        day_low = None
        if today_bars:
            open_ = today_bars[0].open
            day_high = max(b.high for b in today_bars)
            day_low = min(b.low for b in today_bars)
            last = today_bars[-1].close
        if last is None:
            # Fall back to feed state summary (5s close).
            summary = scalper_feed.state_summary() if hasattr(scalper_feed, "state_summary") else {}
            last = summary.get("last_5s_close")
        prior_close = await _fetch_prior_close_ibkr(ibkr_client)
        change = None
        change_pct = None
        if last is not None and prior_close not in (None, 0):
            change = float(last) - float(prior_close)
            change_pct = (change / float(prior_close)) * 100.0
        trend = "flat"
        if change_pct is not None:
            if change_pct > 0.15:
                trend = "up"
            elif change_pct < -0.15:
                trend = "down"
        return (
            SpyTrend(
                last=_safe_float(last),
                prior_close=_safe_float(prior_close),
                open=_safe_float(open_),
                day_high=_safe_float(day_high),
                day_low=_safe_float(day_low),
                change=_safe_float(change),
                change_pct=_safe_float(change_pct),
                trend=trend,
            ),
            None,
        )
    except Exception as e:  # noqa: BLE001
        return (
            SpyTrend(None, None, None, None, None, None, None, "flat"),
            f"spy_trend: {e}",
        )


async def _fetch_rss(
    client: httpx.AsyncClient, source: str, url: str
) -> tuple[List[Headline], Optional[str]]:
    """Generic RSS fetcher. Tolerates the slightly-different shapes
    MarketWatch / CNBC / Reuters / Seeking Alpha emit."""
    try:
        r = await client.get(url, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        root = ET.fromstring(r.text)
        items: List[Headline] = []
        # RSS 2.0 (<item>) and Atom (<entry>) both supported.
        for item in list(root.iter("item")) + list(root.iter("{http://www.w3.org/2005/Atom}entry")):
            title = _xml_first_text(item, ["title", "{http://www.w3.org/2005/Atom}title"])
            if not title:
                continue
            link = _xml_first_text(item, ["link", "{http://www.w3.org/2005/Atom}link"])
            pub = _xml_first_text(
                item,
                [
                    "pubDate",
                    "{http://purl.org/dc/elements/1.1/}date",
                    "{http://www.w3.org/2005/Atom}updated",
                    "{http://www.w3.org/2005/Atom}published",
                ],
            )
            published = _parse_any_date(pub) if pub else None
            items.append(
                Headline(
                    title=title.strip(),
                    source=source,
                    url=(link or "").strip(),
                    published=published,
                    sentiment=score_text(title),
                )
            )
        return items, None
    except Exception as e:  # noqa: BLE001
        return [], f"rss ({source}): {e}"


def _xml_first_text(item: ET.Element, tags: List[str]) -> str:
    """Return the first non-empty text across a list of candidate tag names.
    Atom <link> uses an ``href`` attribute rather than text, so we check that too."""
    for tag in tags:
        el = item.find(tag)
        if el is None:
            continue
        text = (el.text or "").strip()
        if not text and tag.endswith("link"):
            text = (el.attrib.get("href") or "").strip()
        if text:
            return text
    return ""


def _filter_fresh(
    items: List[Headline], max_age_hours: float = MAX_HEADLINE_AGE_HOURS
) -> List[Headline]:
    """Drop headlines older than ``max_age_hours``. Items without a parseable
    timestamp are kept (some feeds omit pubDate)."""
    cutoff = datetime.now(timezone.utc).timestamp() - max_age_hours * 3600.0
    out: List[Headline] = []
    for h in items:
        if not h.published:
            out.append(h)
            continue
        try:
            ts = datetime.fromisoformat(h.published.replace("Z", "+00:00")).timestamp()
        except Exception:
            out.append(h)
            continue
        if ts >= cutoff:
            out.append(h)
    return out


def _recency_ts(h: Headline) -> float:
    if not h.published:
        return 0.0
    try:
        return datetime.fromisoformat(h.published.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _sort_by_recency(items: List[Headline]) -> List[Headline]:
    return sorted(items, key=_recency_ts, reverse=True)


async def _fetch_economic_calendar(
    client: httpx.AsyncClient,
) -> tuple[List[EconomicEvent], Optional[str]]:
    """Pull this week's events from Forex Factory and keep today's USD/high."""
    try:
        r = await client.get(FOREX_FACTORY_URL, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        data = r.json()
        today_et = datetime.now(ET_TZ).date()
        impact_rank = {"high": 0, "medium": 1, "low": 2}
        events: List[EconomicEvent] = []
        for ev in data:
            country = (ev.get("country") or "").upper()
            if country != "USD":
                continue
            ts_raw = ev.get("date") or ""
            try:
                ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            except Exception:
                continue
            ts_et = ts.astimezone(ET_TZ)
            if ts_et.date() != today_et:
                continue
            impact = (ev.get("impact") or "").lower()
            if impact not in impact_rank:
                impact = "low"
            time_et: Optional[str] = ts_et.strftime("%H:%M")
            # Forex Factory uses 1970-01-01 for all-day events.
            if ts_et.hour == 0 and ts_et.minute == 0 and ts_et.year < 2000:
                time_et = None
            events.append(
                EconomicEvent(
                    time_et=time_et,
                    title=(ev.get("title") or "").strip(),
                    country=country,
                    impact=impact,
                    actual=(ev.get("actual") or None) or None,
                    forecast=(ev.get("forecast") or None) or None,
                    previous=(ev.get("previous") or None) or None,
                )
            )
        events.sort(key=lambda e: (impact_rank.get(e.impact, 9), e.time_et or "99:99"))
        return events, None
    except Exception as e:  # noqa: BLE001
        return [], f"economic_calendar: {e}"


async def _fetch_ibkr_news(
    ibkr_client: Any,
) -> tuple[List[Headline], List[str], Optional[str]]:
    """Pull IBKR historical news for SPY across all entitled providers.

    Returns ``(headlines, provider_codes, error)``. ``provider_codes`` is the
    list of codes ``reqNewsProvidersAsync`` actually returned, so the UI can
    show which IBKR news subscriptions are active. When the account has no
    news entitlements at all, returns ``([], [], None)`` silently.
    """
    try:
        ib = getattr(ibkr_client, "ib", None) or getattr(ibkr_client, "_ib", None)
        if ib is None or not getattr(ib, "isConnected", lambda: False)():
            return [], [], None
        providers = await ib.reqNewsProvidersAsync()
        if not providers:
            return [], [], None
        codes = [p.code for p in providers if getattr(p, "code", None)]
        if not codes:
            return [], [], None
        from ib_async import Stock
        spy = Stock("SPY", "SMART", "USD")
        await ib.qualifyContractsAsync(spy)
        if not getattr(spy, "conId", 0):
            return [], codes, "ibkr_news: SPY contract not qualified"

        # Query each provider individually so a single bad entitlement doesn't
        # poison the whole request (TWS returns "invalid tick type" otherwise),
        # and so we can attribute headlines to a specific source name.
        items: List[Headline] = []
        for code in codes:
            try:
                articles = await ib.reqHistoricalNewsAsync(
                    spy.conId, code, "", "", IBKR_HEADLINES_PER_PROVIDER
                )
            except Exception as e:  # noqa: BLE001
                log.debug("IBKR reqHistoricalNews(%s) failed: %s", code, e)
                continue
            friendly = IBKR_PROVIDER_NAMES.get(code, f"IBKR/{code}")
            for art in articles or []:
                title = getattr(art, "headline", "") or ""
                if not title:
                    continue
                ts = getattr(art, "time", None)
                published = ts.isoformat() if hasattr(ts, "isoformat") else None
                items.append(
                    Headline(
                        title=title,
                        source=friendly,
                        url="",
                        published=published,
                        sentiment=score_text(title),
                    )
                )
        return items, codes, None
    except Exception as e:  # noqa: BLE001
        # Don't surface as an error to the UI — IBKR news is optional.
        log.debug("IBKR news fetch failed: %s", e)
        return [], [], None


# --- Helpers ---------------------------------------------------------------

def _safe_float(v: Any) -> Optional[float]:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _parse_rfc822(s: str) -> Optional[str]:
    from email.utils import parsedate_to_datetime
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return None


def _parse_any_date(s: str) -> Optional[str]:
    """Best-effort date parser for RSS feeds. Tries RFC 822 (MarketWatch,
    CNBC) and ISO 8601 (Reuters dc:date, Atom updated)."""
    s = (s or "").strip()
    if not s:
        return None
    iso = _parse_rfc822(s)
    if iso is not None:
        return iso
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return None


def _dedupe_headlines(items: List[Headline]) -> List[Headline]:
    seen = set()
    out: List[Headline] = []
    for h in items:
        key = re.sub(r"\W+", "", h.title.lower())[:120]
        if key in seen:
            continue
        seen.add(key)
        out.append(h)
    return out


# --- Ollama relevancy scoring ----------------------------------------------

# Persistent in-process score cache: title hash → {"relevancy": int, "sentiment": str}.
# We cache the combined LLM result so a refresh only scores new headlines.
_relevancy_cache: dict[str, dict] = {}

# JSON schema for Ollama's structured-output mode. Passing this in
# ``format`` makes the model emit guaranteed-shape output and removes
# almost all parsing fragility versus raw ``format: "json"``.
RELEVANCY_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "relevancy": {"type": "integer", "minimum": 0, "maximum": 100},
                    "sentiment": {
                        "type": "string",
                        "enum": ["bullish", "bearish", "neutral"],
                    },
                },
                "required": ["relevancy", "sentiment"],
            },
        },
    },
    "required": ["results"],
}

RELEVANCY_PROMPT = (
    "You analyze financial-news headlines for an SPY (S&P 500 ETF) intraday "
    "scalping system. For EACH headline, output two fields:\n\n"
    "  relevancy (integer 0-100): how much this headline matters to "
    "SPY/MES day-trading.\n"
    "    90-100 = Major macro / Fed / index-moving (CPI, PPI, FOMC, rate "
    "decision, jobs, GDP, tariffs, geopolitical shock, S&P 500 / Nasdaq / Dow level move).\n"
    "    70-89  = Mega-cap company news (AAPL, MSFT, NVDA, GOOGL, AMZN, "
    "META, TSLA, BRK, JPM) or broad market / sector rotation.\n"
    "    40-69  = Large-cap or sector news with possible index spillover; "
    "earnings of S&P 500 components; broad commodity / oil moves.\n"
    "    10-39  = Single mid-cap stock, foreign domestic news, narrow sector.\n"
    "    0-9    = Small-cap dividend declarations, micro-cap IPOs, "
    "lifestyle / sports / opinion.\n\n"
    "  sentiment (one of: \"bullish\", \"bearish\", \"neutral\"): expected "
    "directional impact on SPY. Bullish = pushes SPY higher (rate cut, "
    "soft CPI, strong earnings, peace deal, soft jobs report when Fed is "
    "cutting). Bearish = pushes SPY lower (hot CPI / PPI / inflation, "
    "rate hike fear, hawkish Fed, layoffs, geopolitical tension, hard "
    "landing risk, sanctions, war escalation). Neutral if mixed, "
    "ambiguous, or non-market.\n\n"
    "Return ONE object per headline, in the same order as input.\n\n"
    "Headlines:\n{items}"
)

# Sentiment label → scalar in the existing [-1, 1] range used by the panel.
_SENTIMENT_NUM = {"bullish": 0.8, "bearish": -0.8, "neutral": 0.0}


def _title_key(title: str) -> str:
    return re.sub(r"\W+", "", title.lower())[:200]


async def _score_relevancy_ollama(
    headlines: List[Headline],
    base_url: str,
    model: str,
    timeout_s: float,
) -> tuple[List[Headline], Optional[str]]:
    """Score headlines for SPY relevancy + sentiment in one batched Ollama call.

    Uses Ollama's JSON-schema structured-output mode so the response is
    guaranteed to match ``RELEVANCY_SCHEMA``. The LLM's sentiment label
    replaces the keyword-based numeric sentiment on each headline when
    available; relevancy is added as an integer 0-100. Returns the same
    list of headlines with both fields filled in, plus an optional error
    string when the call failed.
    """
    if not headlines:
        return headlines, None
    # Apply cached results first; collect ones still to score.
    to_score: List[Headline] = []
    for h in headlines:
        cached = _relevancy_cache.get(_title_key(h.title))
        if cached is not None:
            h.relevancy = cached.get("relevancy")
            label = cached.get("sentiment")
            if label in _SENTIMENT_NUM:
                h.sentiment = _SENTIMENT_NUM[label]
        else:
            to_score.append(h)
    if not to_score:
        return headlines, None

    items_text = "\n".join(f"{i+1}. {h.title}" for i, h in enumerate(to_score))
    prompt = RELEVANCY_PROMPT.format(items=items_text)

    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            r = await client.post(
                f"{base_url.rstrip('/')}/api/generate",
                json={
                    "model": model,
                    "prompt": prompt,
                    "stream": False,
                    "format": RELEVANCY_SCHEMA,
                    "options": {"temperature": 0.0, "num_predict": 800},
                },
            )
            r.raise_for_status()
            raw = (r.json() or {}).get("response", "")
    except Exception as e:  # noqa: BLE001
        return headlines, f"ollama_relevancy: {e}"

    parsed = _parse_relevancy_response(raw, expected=len(to_score))
    if parsed is None:
        return headlines, f"ollama_relevancy: unparseable response: {raw[:160]!r}"

    for h, result in zip(to_score, parsed):
        h.relevancy = result["relevancy"]
        label = result["sentiment"]
        if label in _SENTIMENT_NUM:
            h.sentiment = _SENTIMENT_NUM[label]
        _relevancy_cache[_title_key(h.title)] = {
            "relevancy": result["relevancy"],
            "sentiment": label,
        }

    # Bound the cache so it doesn't grow forever.
    if len(_relevancy_cache) > 5000:
        keys = list(_relevancy_cache.keys())[: len(_relevancy_cache) // 2]
        for k in keys:
            _relevancy_cache.pop(k, None)

    return headlines, None


def _parse_relevancy_response(raw: str, expected: int) -> Optional[List[dict]]:
    """Extract a length-``expected`` list of ``{relevancy, sentiment}`` dicts.

    With structured-output enabled the response should already match
    ``RELEVANCY_SCHEMA``, but stay tolerant of older / wrapped shapes."""
    import json
    raw = (raw or "").strip()
    if not raw:
        return None
    candidates: List[Any] = []
    try:
        candidates.append(json.loads(raw))
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", raw)
    if m:
        try:
            candidates.append(json.loads(m.group(0)))
        except Exception:
            pass
    for obj in candidates:
        arr = obj.get("results") if isinstance(obj, dict) else obj
        if not isinstance(arr, list) or len(arr) != expected:
            continue
        out: List[dict] = []
        ok = True
        for item in arr:
            if not isinstance(item, dict):
                ok = False
                break
            try:
                rel = max(0, min(100, int(round(float(item.get("relevancy", 0))))))
            except Exception:
                ok = False
                break
            sent = str(item.get("sentiment", "neutral")).lower().strip()
            if sent not in _SENTIMENT_NUM:
                sent = "neutral"
            out.append({"relevancy": rel, "sentiment": sent})
        if ok:
            return out
    return None


# --- Top-level fetch + cache -----------------------------------------------

_cache: dict = {"payload": None, "ts": 0.0}
_lock = asyncio.Lock()


async def get_market_news(
    ibkr_client: Any = None,
    scalper_feed: Any = None,
    force_refresh: bool = False,
    relevancy_enabled: bool = False,
    ollama_base_url: str = "http://localhost:11434",
    ollama_model: str = "qwen2.5:3b",
    ollama_timeout_s: float = 20.0,
) -> MarketNewsPayload:
    """Return a cached MarketNewsPayload, refreshing if older than ``CACHE_TTL``."""
    now = time.time()
    cached = _cache.get("payload")
    if (
        not force_refresh
        and cached is not None
        and (now - _cache["ts"]) < CACHE_TTL
    ):
        return cached

    async with _lock:
        # Re-check after acquiring the lock.
        now = time.time()
        cached = _cache.get("payload")
        if (
            not force_refresh
            and cached is not None
            and (now - _cache["ts"]) < CACHE_TTL
        ):
            return cached

        # SPY trend uses live IBKR data via the scalper feed (and IBKR
        # historical daily bars for prior close) — same data the rest of
        # the app is consuming, so the news panel stays aligned.
        spy_task = _compute_spy_trend(scalper_feed, ibkr_client)
        async with httpx.AsyncClient(headers=DEFAULT_HEADERS, follow_redirects=True) as client:
            rss_tasks = [_fetch_rss(client, src, url) for src, url in RSS_FEEDS]
            cal_task = _fetch_economic_calendar(client)
            ibkr_task = _fetch_ibkr_news(ibkr_client) if ibkr_client is not None else None

            tasks = [spy_task, cal_task, *rss_tasks]
            if ibkr_task is not None:
                tasks.append(ibkr_task)
            results = await asyncio.gather(*tasks, return_exceptions=False)

        spy, spy_err = results[0]
        events, cal_err = results[1]
        rss_results = results[2 : 2 + len(rss_tasks)]
        ibkr_result = results[2 + len(rss_tasks)] if ibkr_task is not None else ([], [], None)

        headlines: List[Headline] = []
        errors: List[str] = []
        sources: List[str] = ["IBKR (SPY feed)"]
        rss_sources_used: List[str] = []
        for (src_name, _url), (hs, err) in zip(RSS_FEEDS, rss_results):
            if hs:
                headlines.extend(hs)
                rss_sources_used.append(src_name)
            if err:
                errors.append(err)
        if rss_sources_used:
            sources.append("RSS: " + ", ".join(rss_sources_used))
        ibkr_headlines, ibkr_providers, ibkr_err = ibkr_result
        if ibkr_err:
            errors.append(ibkr_err)
        if ibkr_headlines:
            # IBKR news first — same-day TWS news is usually more
            # market-relevant than general business RSS items.
            headlines = ibkr_headlines + headlines
        if ibkr_providers:
            friendly = [IBKR_PROVIDER_NAMES.get(c, c) for c in ibkr_providers]
            sources.append("IBKR News: " + ", ".join(friendly))
        headlines = _filter_fresh(headlines)
        headlines = _sort_by_recency(headlines)
        headlines = _dedupe_headlines(headlines)[:25]

        # Ollama relevancy pass: scored once per unique headline and cached.
        relevancy_used = False
        if relevancy_enabled and headlines:
            headlines, rel_err = await _score_relevancy_ollama(
                headlines,
                base_url=ollama_base_url,
                model=ollama_model,
                timeout_s=ollama_timeout_s,
            )
            if rel_err:
                errors.append(rel_err)
            else:
                relevancy_used = True
                sources.append(f"Ollama ({ollama_model}) relevancy")
                # Re-sort: relevancy first, recency as tiebreaker.
                headlines.sort(
                    key=lambda h: (
                        -(h.relevancy or 0),
                        -_recency_ts(h),
                    )
                )
        if spy_err:
            errors.append(spy_err)
        if cal_err:
            errors.append(cal_err)
        else:
            sources.append("Forex Factory")

        # Aggregate sentiment: 50% headlines, 50% SPY price action.
        if headlines:
            news_score = sum(h.sentiment for h in headlines) / len(headlines)
        else:
            news_score = 0.0
        spy_score = 0.0
        if spy.change_pct is not None:
            spy_score = max(-1.0, min(1.0, spy.change_pct / 1.0))  # ±1% = ±1.0
        agg = (news_score * 0.5) + (spy_score * 0.5)
        sentiment = {
            "score": round(agg, 3),
            "label": label_score(agg),
            "news_score": round(news_score, 3),
            "spy_score": round(spy_score, 3),
            "headline_count": len(headlines),
        }

        ibkr_provider_info = [
            {"code": c, "name": IBKR_PROVIDER_NAMES.get(c, c)}
            for c in (ibkr_providers or [])
        ]
        payload = MarketNewsPayload(
            spy=spy,
            sentiment=sentiment,
            headlines=headlines,
            economic=events,
            fetched_at=datetime.now(timezone.utc).isoformat(),
            sources=sources,
            errors=errors,
            ibkr_providers=ibkr_provider_info,
        )
        _cache["payload"] = payload
        _cache["ts"] = time.time()
        return payload
