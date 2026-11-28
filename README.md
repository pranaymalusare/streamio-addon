# Indian OTT – New Hindi & Marathi Movies & Series (Stremio add-on)

A Stremio **catalog** add-on. It lists recently released Hindi and Marathi
movies streaming in India on Netflix, Prime Video, ZEE5, SonyLIV and
JioHotstar (JioCinema merged into JioHotstar in 2025).

## Run

1. Get a free TMDB key: themoviedb.org → Settings → API.
2. Install and start:

```bash
pip install -r requirements.txt
```

```bash
export TMDB_API_KEY=your_v3_key
```

```bash
uvicorn addon:app --host 0.0.0.0 --port 7000
```

3. In Stremio, paste `http://127.0.0.1:7000/manifest.json` into the add-on
   search box and click Install.

Use `TMDB_BEARER_TOKEN` instead of `TMDB_API_KEY` if you have the long
"API Read Access Token".

## What you get

- Four catalogs in Discover: **New Hindi/Marathi Movies on OTT** (Movies) and
  **New Hindi/Marathi Series on OTT** (Series).
- In these four, the genre dropdown filters by platform.
- Newest release first (movies by release date, series by first air date).
- Each description starts with the release date and "Streaming on: …".
- A fifth catalog in Discover → Movies: **Must-Watch Indian Movies (Other
  Languages)**. Movies only, no series.
  - Languages: Tamil, Telugu, Malayalam, Kannada, Bengali, Punjabi, Gujarati,
    Assamese, Odia and other Indian languages. Hindi and Marathi are excluded.
  - Rating 7.5+ (TMDB score, with at least 50 votes), newest release first.
  - Released in the last 10 years. The window moves forward every 1 January.
  - Default view: Comedy, Thriller, Mystery and Crime. The genre dropdown
    switches to one genre or to "All genres".

## Order of titles

- **Hindi and Marathi movies**: newest arrival on OTT first. The OTT date is
  TMDB's India digital release date; if TMDB has none, the day the twice-daily
  job first saw the film on a platform; if neither, the release date.
  Descriptions show "New on OTT" and "In cinemas" dates.
- **Hindi and Marathi series**: newest episode first, so a new season of an
  older show moves to the top. Descriptions show "Latest episode".
  Daily soaps and daily TV shows are left out: anything tagged "Soap" on
  TMDB, with more than 25 episodes in a season, airing on more than 2.5 days
  a week, or with a single episode listed on a TV channel.
- **Must-watch**: newest release first.

## When the data updates

A GitHub Actions job (`.github/workflows/refresh-catalogs.yml`) rebuilds all
catalogs at **12 AM and 12 PM IST** into `data/catalogs.json` and commits it.
Vercel redeploys with the new file, and the add-on serves it instantly.
GitHub may start scheduled jobs up to about an hour late at busy times.

One-time setup:

1. GitHub repository → Settings → Secrets and variables → Actions →
   New repository secret: name `TMDB_API_KEY`, value your TMDB key.
2. Actions tab → "Refresh catalogs" → Run workflow, to build the first copy.

Check `https://<your-address>/status.json` for the last rebuild time and the
number of titles per catalog. Without `data/catalogs.json` the add-on falls
back to querying TMDB live, ordered by release date.

## Settings (environment variables)

| Variable      | Default | Meaning                               |
|---------------|---------|---------------------------------------|
| `DAYS_BACK`   | 365     | How far back "recent" goes            |
| `CATALOG_TTL` | 3600    | Seconds to cache catalog pages        |
| `MIN_RATING`  | 7.5     | Must-watch: minimum TMDB rating       |
| `MIN_VOTES`   | 50      | Must-watch: minimum number of votes   |
| `YEARS_BACK`  | 10      | Must-watch: how many years back       |

## Notes

- Stremio on TV/phone or the web app needs an HTTPS URL. Deploy the add-on
  to a host such as Render or Fly.io for that; `127.0.0.1` works for the
  desktop app only.
- Sorting is by release date, not by the date a title landed on a platform
  (TMDB does not expose that date).
- Platform IDs live in `PLATFORMS` in `addon.py`. Check them against
  `/watch/providers/movie?watch_region=IN` on TMDB.
- Data from TMDB; streaming availability by JustWatch.
