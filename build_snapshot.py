"""
Pre-build every catalog into data/catalogs.json so the add-on loads instantly.

Run by .github/workflows/refresh-catalogs.yml at 12 AM and 12 PM IST.
Needs TMDB_API_KEY (or TMDB_BEARER_TOKEN) in the environment.

    python build_snapshot.py            # writes data/catalogs.json
    python build_snapshot.py some/dir   # writes some/dir/catalogs.json

data/first_seen.json remembers the day each movie first appeared on one of
the platforms. That date is used as the "New on OTT" date when TMDB has no
India digital release date. Titles found on the very first run are marked
"bootstrap", because their real arrival date is unknown.
"""

import asyncio
import json
import sys
from pathlib import Path

import addon


def read_json(path: Path):
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None


async def main(out_dir: Path) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    catalogs_file = out_dir / "catalogs.json"
    first_seen_file = out_dir / "first_seen.json"

    old = read_json(catalogs_file)
    first_seen = read_json(first_seen_file)
    bootstrap = first_seen is None
    first_seen = first_seen or {}

    try:
        snapshot = await addon.build_snapshot(first_seen, bootstrap, old)
    finally:
        await addon.client().aclose()

    for key, error in snapshot["errors"].items():
        print(f"FAILED {key}: {error}", file=sys.stderr)
    for key, items in snapshot["catalogs"].items():
        print(f"{key}: {len(items)} titles")

    fresh = len(snapshot["catalogs"]) > 0 and \
        len(snapshot["errors"]) < len(addon.LANGUAGES) * 2 + 1
    if not fresh:
        print("Every catalog failed; keeping the previous files.", file=sys.stderr)
        return 1

    catalogs_file.write_text(
        json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), "utf-8")
    first_seen_file.write_text(
        json.dumps(dict(sorted(first_seen.items())), indent=0), "utf-8")
    return 0


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else addon.SNAPSHOT_DIR
    sys.exit(asyncio.run(main(target)))
