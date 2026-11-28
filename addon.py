"""
Stremio catalog add-on: recently released Hindi and Marathi movies and series
that are streaming in India on Netflix, Prime Video, ZEE5, SonyLIV and JioHotstar
(JioCinema merged into JioHotstar in 2025).

Plus one "must-watch" catalog: top-rated movies (no series) from the last
10 years in every other Indian language (Tamil, Telugu, Malayalam, ...).

Data source: TMDB "discover" API with India watch-provider filters
(provider availability on TMDB is supplied by JustWatch).

Speed: build_snapshot.py pre-builds every catalog twice a day (GitHub
Actions, 12 AM and 12 PM IST) into data/catalogs.json. The add-on serves that
file and only queries TMDB live when the file is missing.

Run:
    export TMDB_API_KEY=xxxxxxxx          # v3 key, or
    export TMDB_BEARER_TOKEN=eyJ...       # v4 read-access token
    uvicorn addon:app --host 0.0.0.0 --port 7000

Install in Stremio:  http://127.0.0.1:7000/manifest.json
"""

import asyncio
import json
import os
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qs

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
TMDB = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p"
API_KEY = os.getenv("TMDB_API_KEY", "")
BEARER = os.getenv("TMDB_BEARER_TOKEN", "")
REGION = "IN"
DAYS_BACK = int(os.getenv("DAYS_BACK", "365"))      # how far back "recent" goes
PAGE_SIZE = 20                                      # TMDB page size
CATALOG_TTL = int(os.getenv("CATALOG_TTL", "3600"))  # 1 hour
DETAIL_TTL = 24 * 3600

# Platform name -> TMDB watch-provider IDs for region IN.
# Several IDs per platform cover ad tiers and re-brands.
PLATFORMS = {
    "Netflix": [8, 1796],            # Netflix, Netflix Standard with Ads
    "Prime Video": [119, 2100],      # Amazon Prime Video (+ with Ads)
    "ZEE5": [232],
    "SonyLIV": [237],
    "JioHotstar": [2336, 220, 122],  # JioHotstar, JioCinema, Hotstar (legacy)
}
ID_TO_PLATFORM = {pid: name for name, ids in PLATFORMS.items() for pid in ids}

LANGUAGES = {"hi": "Hindi", "mr": "Marathi"}

# Stremio type -> how TMDB names things for that type.
KINDS = {
    "movie": {"path": "movie", "date": "primary_release_date"},
    "series": {"path": "tv", "date": "first_air_date"},
}
MAX_SEASONS = 30  # safety cap when listing episodes

# ---- "Must-watch" catalog: other Indian languages, movies only -------------
OTHER_LANGUAGES = {
    "ta": "Tamil", "te": "Telugu", "ml": "Malayalam", "kn": "Kannada",
    "bn": "Bengali", "pa": "Punjabi", "gu": "Gujarati", "as": "Assamese",
    "or": "Odia", "ur": "Urdu", "ne": "Nepali", "sd": "Sindhi",
    "ks": "Kashmiri", "sa": "Sanskrit",
}
MUST_WATCH_ID = "in-mustwatch"
MIN_RATING = float(os.getenv("MIN_RATING", "7.5"))   # TMDB score out of 10
MIN_VOTES = int(os.getenv("MIN_VOTES", "50"))        # ignore 10/10 from 3 voters
YEARS_BACK = int(os.getenv("YEARS_BACK", "10"))      # rolling window, moves each Jan 1
MAX_PAGES_PER_LANGUAGE = 5                           # 100 films per language at most

# TMDB movie genre ids. The default view shows the preferred genres.
GENRES = {
    "Comedy": 35, "Thriller": 53, "Mystery": 9648, "Crime": 80, "Drama": 18,
    "Action": 28, "Romance": 10749, "Family": 10751, "Horror": 27,
}
PREFERRED_GENRES = ["Comedy", "Thriller", "Mystery", "Crime"]
ALL_GENRES = "All genres"

MANIFEST = {
    "id": "community.indian-ott-recent",
    "version": "1.6.0",
    "name": "Indian OTT - New Hindi & Marathi Movies & Series",
    "description": (
        "Recently released Hindi and Marathi movies and series streaming in India on "
        "Netflix, Prime Video, ZEE5, SonyLIV and JioHotstar. "
        "Data from TMDB; streaming availability by JustWatch."
    ),
    "resources": [
        "catalog",
        {"name": "meta", "types": ["movie", "series"], "idPrefixes": ["tmdb:"]},
    ],
    "types": ["movie", "series"],
    "idPrefixes": ["tt", "tmdb:"],
    "catalogs": [
        {
            "type": type_,
            "id": f"{code}-recent",
            "name": f"New {name} {label} on OTT",
            "extra": [
                {"name": "genre", "options": list(PLATFORMS), "isRequired": False},
                {"name": "skip", "isRequired": False},
            ],
        }
        for type_, label in (("movie", "Movies"), ("series", "Series"))
        for code, name in LANGUAGES.items()
    ] + [
        {
            "type": "movie",
            "id": MUST_WATCH_ID,
            "name": "Must-Watch Indian Movies (Other Languages)",
            "extra": [
                {"name": "genre", "options": [ALL_GENRES, *GENRES], "isRequired": False},
                {"name": "skip", "isRequired": False},
            ],
        }
    ],
    "behaviorHints": {"configurable": False},
}

# --------------------------------------------------------------------------
# App, HTTP client, tiny TTL cache
# --------------------------------------------------------------------------
app = FastAPI(title=MANIFEST["name"])
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"],
                   allow_headers=["*"])

_client: httpx.AsyncClient | None = None
_cache: dict[str, tuple[float, object]] = {}
_sem = asyncio.Semaphore(10)  # be polite to TMDB


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        headers = {"Authorization": f"Bearer {BEARER}"} if BEARER else {}
        _client = httpx.AsyncClient(base_url=TMDB, headers=headers, timeout=20)
    return _client


async def tmdb_get(path: str, ttl: int, **params):
    """GET a TMDB endpoint with caching."""
    if not (API_KEY or BEARER):
        raise HTTPException(500, "Set TMDB_API_KEY or TMDB_BEARER_TOKEN")
    key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    if API_KEY:
        params["api_key"] = API_KEY
    for attempt in range(5):
        async with _sem:
            r = await client().get(path, params=params)
        if r.status_code != 429 and r.status_code < 500:
            break
        try:  # rate-limited or TMDB hiccup: wait and retry
            wait = float(r.headers.get("retry-after", 1))
        except ValueError:
            wait = 1.0
        await asyncio.sleep(wait + attempt)
    if r.status_code != 200:
        raise HTTPException(502, f"TMDB error {r.status_code}: {r.text[:200]}")
    data = r.json()
    _cache[key] = (time.time() + ttl, data)
    return data


# --------------------------------------------------------------------------
# TMDB -> Stremio conversion
# --------------------------------------------------------------------------
def platforms_of(detail: dict) -> list[str]:
    """Names of our tracked platforms that stream this movie in India."""
    region = detail.get("watch/providers", {}).get("results", {}).get(REGION, {})
    names = []
    for kind in ("flatrate", "free", "ads"):
        for p in region.get(kind, []):
            name = ID_TO_PLATFORM.get(p["provider_id"])
            if name and name not in names:
                names.append(name)
    return names


def nice_date(iso: str) -> str:
    """'2026-11-14' -> '14 Nov 2026'."""
    try:
        d = date.fromisoformat(iso)
    except ValueError:
        return iso
    return f"{d.day} {d:%b %Y}"


def newest_first(metas: list[dict]) -> list[dict]:
    """Order by release date, newest at the top; undated titles go last."""
    return sorted(metas, key=lambda m: m.get("released", ""), reverse=True)


def to_meta(detail: dict, type_: str, date_lines: list[str] | None = None) -> dict:
    """Build a Stremio meta object from a TMDB movie / TV detail record.

    date_lines replaces the default "Released: ..." line at the top of the
    description (the snapshot uses it for "New on OTT" / "Latest episode").
    """
    imdb_id = (detail.get("external_ids") or {}).get("imdb_id") or detail.get("imdb_id")
    on = platforms_of(detail)
    overview = detail.get("overview") or ""
    # Movies use title / release_date; series use name / first_air_date.
    release = detail.get("release_date") or detail.get("first_air_date") or ""
    language = OTHER_LANGUAGES.get(detail.get("original_language"))
    if date_lines is None:
        label = "Released" if type_ == "movie" else "First aired"
        date_lines = [f"{label}: {nice_date(release)}"] if release else []
    header = date_lines + \
             ([f"Language: {language}"] if language else []) + \
             ([f"Streaming on: {', '.join(on)}"] if on else [])
    description = ("\n".join(header) + "\n\n" if header else "") + overview
    runtime = detail.get("runtime") or next(iter(detail.get("episode_run_time") or []), None)
    meta = {
        "id": imdb_id or f"tmdb:{detail['id']}",
        "type": type_,
        "name": (detail.get("title") or detail.get("name")
                 or detail.get("original_title") or detail.get("original_name")),
        "description": description,
        "releaseInfo": release[:4],
        "genres": [g["name"] for g in detail.get("genres", [])],
        "language": detail.get("original_language"),
    }
    if release:
        meta["released"] = f"{release}T00:00:00.000Z"
    if detail.get("poster_path"):
        meta["poster"] = f"{IMG}/w500{detail['poster_path']}"
    if detail.get("backdrop_path"):
        meta["background"] = f"{IMG}/w1280{detail['backdrop_path']}"
    if detail.get("vote_average"):
        meta["imdbRating"] = f"{detail['vote_average']:.1f}"
    if runtime:
        meta["runtime"] = f"{runtime} min"
    return meta


async def title_detail(type_: str, tmdb_id: int) -> dict:
    return await tmdb_get(f"/{KINDS[type_]['path']}/{tmdb_id}", DETAIL_TTL,
                          append_to_response="external_ids,watch/providers")


async def episode_list(detail: dict) -> list[dict]:
    """Stremio 'videos' (episodes) for a series that has no IMDb id."""
    numbers = [s["season_number"] for s in detail.get("seasons", [])
               if s.get("season_number")][:MAX_SEASONS]          # skips specials (0)
    seasons = await asyncio.gather(
        *(tmdb_get(f"/tv/{detail['id']}/season/{n}", DETAIL_TTL) for n in numbers),
        return_exceptions=True,
    )
    videos = []
    for season in seasons:
        if not isinstance(season, dict):
            continue
        for ep in season.get("episodes", []):
            s_no, e_no = ep["season_number"], ep["episode_number"]
            video = {
                "id": f"tmdb:{detail['id']}:{s_no}:{e_no}",
                "title": ep.get("name") or f"Episode {e_no}",
                "season": s_no,
                "episode": e_no,
                "overview": ep.get("overview") or "",
            }
            if ep.get("air_date"):
                video["released"] = f"{ep['air_date']}T00:00:00.000Z"
            if ep.get("still_path"):
                video["thumbnail"] = f"{IMG}/w300{ep['still_path']}"
            videos.append(video)
    return videos


async def build_catalog(type_: str, lang: str, platform: str | None, skip: int) -> list[dict]:
    kind = KINDS[type_]
    provider_ids = PLATFORMS[platform] if platform else list(ID_TO_PLATFORM)
    today = date.today()
    page = await tmdb_get(
        f"/discover/{kind['path']}", CATALOG_TTL,
        with_original_language=lang,
        watch_region=REGION,
        with_watch_providers="|".join(map(str, provider_ids)),   # | means OR
        with_watch_monetization_types="flatrate|free|ads",
        sort_by=f"{kind['date']}.desc",
        **({"without_genres": SOAP_GENRE} if type_ == "series" else {}),
        **{f"{kind['date']}.lte": today.isoformat(),
           f"{kind['date']}.gte": (today - timedelta(days=DAYS_BACK)).isoformat()},
        include_adult="false",
        page=skip // PAGE_SIZE + 1,
    )
    details = await asyncio.gather(
        *(title_detail(type_, m["id"]) for m in page.get("results", [])),
        return_exceptions=True,
    )
    # TMDB already sends newest first; sort again so the order is guaranteed.
    return newest_first([to_meta(d, type_) for d in details if isinstance(d, dict)])


async def top_rated_in_language(lang: str, genre_ids: str | None,
                                max_pages: int = MAX_PAGES_PER_LANGUAGE) -> list[dict]:
    """All movies in one language that pass the must-watch filters."""
    params = {
        "with_original_language": lang,
        "with_origin_country": "IN",
        "vote_average.gte": MIN_RATING,
        "vote_count.gte": MIN_VOTES,
        "primary_release_date.gte": f"{date.today().year - YEARS_BACK}-01-01",
        "primary_release_date.lte": date.today().isoformat(),
        # Newest first, so the page cap keeps the most recent good films.
        "sort_by": "primary_release_date.desc",
        "include_adult": "false",
    }
    if genre_ids:
        params["with_genres"] = genre_ids
    first = await tmdb_get("/discover/movie", CATALOG_TTL, page=1, **params)
    last_page = min(first.get("total_pages", 1), max_pages)
    rest = await asyncio.gather(
        *(tmdb_get("/discover/movie", CATALOG_TTL, page=p, **params)
          for p in range(2, last_page + 1)),
        return_exceptions=True,
    )
    pages = [first] + [p for p in rest if isinstance(p, dict)]
    return [m for page in pages for m in page.get("results", [])]


async def build_must_watch(genre: str | None, skip: int) -> list[dict]:
    """Good movies of the last YEARS_BACK years, all other Indian languages, newest first."""
    if genre == ALL_GENRES:
        genre_ids = None
    elif genre:
        genre_ids = str(GENRES[genre])
    else:  # default view: preferred genres, | means OR
        genre_ids = "|".join(str(GENRES[g]) for g in PREFERRED_GENRES)
    per_language = await asyncio.gather(
        *(top_rated_in_language(lang, genre_ids) for lang in OTHER_LANGUAGES),
        return_exceptions=True,
    )
    movies = {m["id"]: m for group in per_language if isinstance(group, list)
              for m in group
              if m.get("original_language") in OTHER_LANGUAGES
              and m.get("vote_average", 0) >= MIN_RATING}
    if not movies:
        # Every language failed: surface the error instead of an empty list.
        for group in per_language:
            if isinstance(group, Exception):
                raise group
    # Newest release first; same-day releases ordered by rating.
    ranked = sorted(movies.values(),
                    key=lambda m: (m.get("release_date") or "", m.get("vote_average", 0)),
                    reverse=True)
    details = await asyncio.gather(
        *(title_detail("movie", m["id"]) for m in ranked[skip:skip + PAGE_SIZE]),
        return_exceptions=True,
    )
    return [to_meta(d, "movie") for d in details if isinstance(d, dict)]


# --------------------------------------------------------------------------
# Snapshot: every catalog pre-built twice a day by build_snapshot.py
# --------------------------------------------------------------------------
SNAPSHOT_DIR = Path(__file__).resolve().parent / "data"
SNAPSHOT_FILE = SNAPSHOT_DIR / "catalogs.json"
SNAPSHOT_URL = os.getenv("SNAPSHOT_URL", "")  # optional: raw URL of catalogs.json
SNAPSHOT_MAX_PAGES = 25      # up to 500 titles per TMDB query
SNAPSHOT_PAGE_SIZE = 100     # Stremio's own page size
BOOTSTRAP = "bootstrap"      # first_seen value for titles present on the first run

# ---- Daily-soap filter for the series catalogs -------------------------------
SOAP_GENRE = 10766           # TMDB TV genre "Soap"
MAX_SEASON_EPISODES = 25     # web series seasons are short; soaps run to hundreds
DAILY_PER_WEEK = 2.5         # more air days per week than this = daily show
STREAMING_NETWORKS = ("netflix", "prime", "amazon", "hotstar", "zee5", "sonyliv",
                      "jiocinema", "mx player", "minitv", "youtube", "alt balaji",
                      "altt", "aha", "hoichoi", "sun nxt", "lionsgate")


async def all_pages(path: str, params: dict, max_pages: int) -> list[dict]:
    """Results of every page of a TMDB discover query, up to max_pages."""
    first = await tmdb_get(path, CATALOG_TTL, page=1, **params)
    last = min(first.get("total_pages", 1), max_pages)
    rest = await asyncio.gather(
        *(tmdb_get(path, CATALOG_TTL, page=p, **params) for p in range(2, last + 1)),
        return_exceptions=True,
    )
    pages = [first] + [p for p in rest if isinstance(p, dict)]
    return [r for page in pages for r in page.get("results", [])]


def india_date(detail: dict, release_type: int) -> str | None:
    """Latest past India release date of one TMDB type (3 cinema, 4 digital)."""
    today = date.today().isoformat()
    for country in (detail.get("release_dates") or {}).get("results", []):
        if country.get("iso_3166_1") == REGION:
            found = [r["release_date"][:10] for r in country.get("release_dates", [])
                     if r.get("type") == release_type and r.get("release_date")
                     and r["release_date"][:10] <= today]
            return max(found) if found else None
    return None


def unique_ids(groups: list) -> list[int]:
    """Ids from several result lists, de-duplicated; errors re-raised if all failed."""
    lists = [g for g in groups if isinstance(g, list)]
    if not lists:
        raise next(g for g in groups if isinstance(g, Exception))
    return list(dict.fromkeys(r["id"] for g in lists for r in g))


async def snapshot_movies(lang: str, first_seen: dict, bootstrap: bool) -> list[dict]:
    """Hindi/Marathi movies on our platforms, newest arrival on OTT first."""
    today = date.today()
    gte, lte = (today - timedelta(days=DAYS_BACK)).isoformat(), today.isoformat()
    base = {
        "with_original_language": lang,
        "watch_region": REGION,
        "with_watch_providers": "|".join(map(str, ID_TO_PLATFORM)),
        "with_watch_monetization_types": "flatrate|free|ads",
        "include_adult": "false",
        "sort_by": "primary_release_date.desc",
    }
    # 1) India digital (OTT) release in the window, even if the cinema
    #    release was earlier; 2) any release in the window.
    by_ott = {**base, "region": REGION, "with_release_type": "4",
              "release_date.gte": gte, "release_date.lte": lte}
    by_release = {**base, "primary_release_date.gte": gte, "primary_release_date.lte": lte}
    ids = unique_ids(await asyncio.gather(
        all_pages("/discover/movie", by_ott, SNAPSHOT_MAX_PAGES),
        all_pages("/discover/movie", by_release, SNAPSHOT_MAX_PAGES),
        return_exceptions=True,
    ))
    details = await asyncio.gather(
        *(tmdb_get(f"/movie/{i}", DETAIL_TTL,
                   append_to_response="external_ids,watch/providers,release_dates")
          for i in ids),
        return_exceptions=True,
    )
    items = []
    for d in details:
        if not isinstance(d, dict) or not (on := platforms_of(d)):
            continue
        key = f"movie:{d['id']}"
        first_seen.setdefault(key, BOOTSTRAP if bootstrap else lte)
        seen = None if first_seen[key] == BOOTSTRAP else first_seen[key]
        # OTT arrival: TMDB's India digital date, else the day we first saw it.
        ott = india_date(d, 4) or seen
        cinema = india_date(d, 3) or d.get("release_date") or None
        sort_date = max(x for x in (ott, cinema, "") if x is not None)
        if sort_date < gte:
            continue
        if ott and cinema and ott > cinema:
            lines = [f"New on OTT: {nice_date(ott)}", f"In cinemas: {nice_date(cinema)}"]
        else:
            lines = [f"Released: {nice_date(sort_date)}"] if sort_date else []
        items.append({"sort": sort_date, "platforms": on,
                      "meta": to_meta(d, "movie", lines)})
    return sorted(items, key=lambda i: i["sort"], reverse=True)


async def daily_soap_reason(d: dict) -> str | None:
    """Why a TMDB TV record looks like a daily soap / daily TV show, else None."""
    if any(g.get("id") == SOAP_GENRE for g in d.get("genres", [])):
        return "soap genre"
    ep = d.get("last_episode_to_air") or {}
    count = ep.get("episode_number") or 0
    if count > MAX_SEASON_EPISODES:
        return f"{count} episodes in one season"
    if count <= 1:
        # TV soaps often have only episode 1 listed on TMDB; web shows don't.
        networks = " ".join(n.get("name", "") for n in d.get("networks", [])).lower()
        on_streaming = any(name in networks for name in STREAMING_NETWORKS)
        return None if on_streaming else "one episode, TV channel"
    # Count the days episodes went out: a soap airs most days, a web series
    # drops all episodes at once or in weekly batches.
    try:
        season = await tmdb_get(f"/tv/{d['id']}/season/{ep.get('season_number')}",
                                DETAIL_TTL)
    except Exception:
        return None
    today = date.today().isoformat()
    days = sorted({e["air_date"] for e in season.get("episodes", [])
                   if e.get("air_date") and e["air_date"] <= today})
    if len(days) >= 3:
        span = max((date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days, 1)
        if len(days) / (span / 7) > DAILY_PER_WEEK:
            return "airs several days a week"
    return None


async def snapshot_series(lang: str) -> list[dict]:
    """Hindi/Marathi series on our platforms, newest episode first."""
    today = date.today()
    gte, lte = (today - timedelta(days=DAYS_BACK)).isoformat(), today.isoformat()
    params = {
        "with_original_language": lang,
        "watch_region": REGION,
        "with_watch_providers": "|".join(map(str, ID_TO_PLATFORM)),
        "with_watch_monetization_types": "flatrate|free|ads",
        "include_adult": "false",
        "sort_by": "first_air_date.desc",
        "without_genres": SOAP_GENRE,
        # Any episode aired in the window: new shows and new seasons alike.
        "air_date.gte": gte,
        "air_date.lte": lte,
    }
    ids = unique_ids([await all_pages("/discover/tv", params, SNAPSHOT_MAX_PAGES)])
    details = await asyncio.gather(*(title_detail("series", i) for i in ids),
                                   return_exceptions=True)
    details = [d for d in details if isinstance(d, dict)]
    soap = await asyncio.gather(*(daily_soap_reason(d) for d in details))
    items = []
    for d, reason in zip(details, soap):
        if reason or not (on := platforms_of(d)):
            continue
        ep = d.get("last_episode_to_air") or {}
        latest = ep.get("air_date") if (ep.get("air_date") or "z") <= lte else None
        first = d.get("first_air_date") or None
        sort_date = latest or first or ""
        if sort_date < gte:
            continue
        lines = []
        if latest:
            lines.append(f"Latest episode: S{ep.get('season_number')} "
                         f"E{ep.get('episode_number')}, {nice_date(latest)}")
        if first:
            lines.append(f"First aired: {nice_date(first)}")
        items.append({"sort": sort_date, "platforms": on,
                      "meta": to_meta(d, "series", lines)})
    return sorted(items, key=lambda i: i["sort"], reverse=True)


async def snapshot_must_watch() -> list[dict]:
    """Must-watch movies in all genres; the add-on filters genres when serving."""
    groups = await asyncio.gather(
        *(top_rated_in_language(lang, None, max_pages=10) for lang in OTHER_LANGUAGES),
        return_exceptions=True,
    )
    lists = [g for g in groups if isinstance(g, list)]
    if not lists:
        raise next(g for g in groups if isinstance(g, Exception))
    movies = {m["id"]: m for g in lists for m in g
              if m.get("original_language") in OTHER_LANGUAGES
              and m.get("vote_average", 0) >= MIN_RATING}
    ranked = sorted(movies.values(),
                    key=lambda m: (m.get("release_date") or "", m.get("vote_average", 0)),
                    reverse=True)
    details = await asyncio.gather(*(title_detail("movie", m["id"]) for m in ranked),
                                   return_exceptions=True)
    return [{"sort": m.get("release_date") or "", "genre_ids": m.get("genre_ids", []),
             "meta": to_meta(d, "movie")}
            for m, d in zip(ranked, details) if isinstance(d, dict)]


async def build_snapshot(first_seen: dict, bootstrap: bool, old: dict | None) -> dict:
    """Every catalog, keyed "type/catalog-id". A failed one keeps its old copy."""
    jobs = {}
    for code in LANGUAGES:
        jobs[f"movie/{code}-recent"] = snapshot_movies(code, first_seen, bootstrap)
        jobs[f"series/{code}-recent"] = snapshot_series(code)
    jobs[f"movie/{MUST_WATCH_ID}"] = snapshot_must_watch()
    results = await asyncio.gather(*jobs.values(), return_exceptions=True)
    catalogs, errors = {}, {}
    for key, result in zip(jobs, results):
        if isinstance(result, list):
            catalogs[key] = result
        else:
            errors[key] = repr(result)[:300]
            if old and key in old.get("catalogs", {}):
                catalogs[key] = old["catalogs"][key]
    return {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "catalogs": catalogs, "errors": errors}


_snapshot: dict = {"data": None, "source": "none", "expires": 0.0}


async def load_snapshot() -> dict | None:
    """The pre-built catalogs: bundled file first, then SNAPSHOT_URL if set."""
    if _snapshot["data"] is not None and _snapshot["expires"] > time.time():
        return _snapshot["data"]
    data, source = None, "none"
    try:
        if SNAPSHOT_FILE.exists():
            data, source = json.loads(SNAPSHOT_FILE.read_text("utf-8")), "file"
        elif SNAPSHOT_URL:
            async with httpx.AsyncClient(timeout=10) as http:
                r = await http.get(SNAPSHOT_URL)
            if r.status_code == 200:
                data, source = r.json(), "url"
    except (OSError, ValueError, httpx.HTTPError):
        data = None
    # The bundled file never changes within a deploy; re-check the URL often.
    ttl = 24 * 3600 if source == "file" else 600
    _snapshot.update(data=data, source=source, expires=time.time() + ttl)
    return data


def serve_snapshot(items: list[dict], skip: int, keep) -> dict:
    """One page of a pre-built catalog after filtering."""
    chosen = [i["meta"] for i in items if keep(i)]
    return {"metas": chosen[skip:skip + SNAPSHOT_PAGE_SIZE], "cacheMaxAge": CATALOG_TTL}


# --------------------------------------------------------------------------
# Stremio routes
# --------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    """Landing page. Stremio itself must be given the /manifest.json address."""
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{MANIFEST["name"]}</title></head>
<body style="font-family:sans-serif;max-width:640px;margin:48px auto;padding:0 16px">
<h2>{MANIFEST["name"]}</h2>
<p>{MANIFEST["description"]}</p>
<p><a href="stremio://{host}/manifest.json">Install in Stremio</a></p>
<p>Or paste this address into the Stremio add-on search box:</p>
<pre>{scheme}://{host}/manifest.json</pre>
</body></html>"""


@app.get("/manifest.json")
async def manifest():
    return MANIFEST


@app.get("/catalog/{type_}/{catalog_id}.json")
@app.get("/catalog/{type_}/{catalog_id}/{extra}.json")
async def catalog(type_: str, catalog_id: str, extra: str = ""):
    args = {k: v[0] for k, v in parse_qs(extra).items()}
    try:
        skip = max(int(args.get("skip", 0) or 0), 0)
    except ValueError:
        skip = 0
    snapshot = await load_snapshot()
    items = (snapshot or {}).get("catalogs", {}).get(f"{type_}/{catalog_id}")

    if catalog_id == MUST_WATCH_ID:
        genre = args.get("genre")
        if type_ != "movie" or (genre and genre != ALL_GENRES and genre not in GENRES):
            return {"metas": []}
        if items is not None:
            if genre == ALL_GENRES:
                wanted = None
            elif genre:
                wanted = {GENRES[genre]}
            else:
                wanted = {GENRES[g] for g in PREFERRED_GENRES}
            return serve_snapshot(items, skip, lambda i: wanted is None
                                  or wanted & set(i.get("genre_ids", [])))
        metas = await build_must_watch(genre, skip)
        return {"metas": metas, "cacheMaxAge": CATALOG_TTL}

    lang = catalog_id.removesuffix("-recent")
    if type_ not in KINDS or lang not in LANGUAGES:
        return {"metas": []}
    platform = args.get("genre")
    if platform and platform not in PLATFORMS:
        return {"metas": []}
    if items is not None:
        return serve_snapshot(items, skip, lambda i: not platform
                              or platform in i.get("platforms", []))
    metas = await build_catalog(type_, lang, platform, skip)
    return {"metas": metas, "cacheMaxAge": CATALOG_TTL}


@app.get("/status.json")
async def status():
    """When the catalogs were last rebuilt, and how many titles each holds."""
    snapshot = await load_snapshot()
    if not snapshot:
        return {"source": "live TMDB (no snapshot yet)"}
    return {
        "source": f"snapshot ({_snapshot['source']})",
        "generated_at": snapshot.get("generated_at"),
        "titles": {k: len(v) for k, v in snapshot.get("catalogs", {}).items()},
        "errors": snapshot.get("errors", {}),
    }


@app.get("/meta/{type_}/{meta_id}.json")
async def meta(type_: str, meta_id: str):
    """Only used for titles without an IMDb id (ids like tmdb:12345)."""
    if type_ not in KINDS or not meta_id.startswith("tmdb:"):
        return {"meta": None}
    try:
        detail = await title_detail(type_, int(meta_id.split(":")[1]))
    except ValueError:
        return {"meta": None}
    result = to_meta(detail, type_)
    if type_ == "series":
        result["videos"] = await episode_list(detail)
    return {"meta": result, "cacheMaxAge": DETAIL_TTL}
