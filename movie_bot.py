import asyncio
import base64
import csv
import html
import io
import json
import logging
import os
import re
import threading
import uuid
from collections import defaultdict
from datetime import date

import requests
from telegram import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)
DATA_FILE = os.path.join(DATA_DIR, "taste_profile.json")
PERSONAL_GROWTH_JSON = os.path.join(DATA_DIR, "personal_growth_movies.json")
RATINGS_CSV = "ratings.csv"
WATCHLIST_CSV = "watchlist.csv"
PEOPLE_CSV = "people.csv"

GITHUB_SYNC_BRANCH_DEFAULT = os.environ.get("GITHUB_SYNC_BRANCH", "main").strip() or "main"
GITHUB_MOVIES_SYNC_PATH_DEFAULT = (
    os.environ.get("GITHUB_MOVIES_SYNC_PATH", "personal_growth_movies.json").strip().lstrip("/")
    or "personal_growth_movies.json"
)

PAGE_SIZE = 20

TMDB_KEY = os.environ.get("TMDB_API_KEY", "").strip()
OMDB_KEY = os.environ.get("OMDB_API_KEY", "").strip()
WATCH_REGION = os.getenv("WATCH_REGION", "US").upper()
MAIN_MENU_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["/recommend", "/upcoming"],
        ["/watched", "/watchlist"],
        ["/find", "/search", "/addactor"],
        ["/favorites", "/done", "/export", "/export_growth"],
    ],
    resize_keyboard=True,
)

_GITHUB_PUSH_LOCK = threading.Lock()


def get_github_sync_config() -> tuple[str, str, str, str]:
    """Read GitHub sync env vars dynamically (supports GITHUB_SYNC_TOKEN or GITHUB_TOKEN)."""
    token = (
        os.environ.get("GITHUB_SYNC_TOKEN")
        or os.environ.get("GITHUB_TOKEN")
        or ""
    ).strip()
    repo = (
        os.environ.get("GITHUB_SYNC_REPO")
        or os.environ.get("GITHUB_REPO")
        or ""
    ).strip()
    branch = (os.environ.get("GITHUB_SYNC_BRANCH") or GITHUB_SYNC_BRANCH_DEFAULT).strip() or "main"
    path = (
        os.environ.get("GITHUB_MOVIES_SYNC_PATH") or GITHUB_MOVIES_SYNC_PATH_DEFAULT
    ).strip().lstrip("/") or "personal_growth_movies.json"
    return token, repo, branch, path


def push_json_to_github(
    payload: dict,
    file_path: str | None = None,
    commit_msg: str = "sync: update personal_growth_movies.json",
    token: str | None = None,
    repo: str | None = None,
    branch: str | None = None,
) -> tuple[bool, str]:
    """Publishes a JSON payload to GitHub via Contents API with 409 SHA retry."""
    env_token, env_repo, env_branch, env_path = get_github_sync_config()
    tok = (token if token is not None else env_token).strip()
    rep = (repo if repo is not None else env_repo).strip()
    br = (branch if branch is not None else env_branch).strip() or "main"
    clean_path = ((file_path if file_path is not None else env_path) or "").strip().lstrip("/")

    if not tok:
        return False, "Missing GITHUB_SYNC_TOKEN / GITHUB_TOKEN"
    if not rep:
        return False, "Missing GITHUB_SYNC_REPO"
    if not clean_path:
        return False, "Missing file path"

    url = f"https://api.github.com/repos/{rep}/contents/{clean_path}"
    headers = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "PersonalGrowthBotSync/1.1",
    }

    content_str = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    b64_content = base64.b64encode(content_str.encode("utf-8")).decode("ascii")

    with _GITHUB_PUSH_LOCK:
        try:
            for attempt in range(2):
                sha = None
                get_resp = requests.get(url, headers=headers, params={"ref": br}, timeout=12)
                if get_resp.status_code == 200:
                    existing = get_resp.json()
                    sha = existing.get("sha")
                    existing_b64 = (existing.get("content") or "").replace("\n", "")
                    if existing_b64 == b64_content:
                        logger.info("[GitHub Sync Unchanged] %s:%s/%s", rep, br, clean_path)
                        return True, "Already up to date on GitHub"
                elif get_resp.status_code != 404:
                    msg = f"GET failed ({get_resp.status_code}): {get_resp.text[:180]}"
                    logger.warning("[GitHub Sync] %s %s", clean_path, msg)
                    return False, msg

                body = {
                    "message": commit_msg,
                    "content": b64_content,
                    "branch": br,
                }
                if sha:
                    body["sha"] = sha

                put_resp = requests.put(url, headers=headers, json=body, timeout=15)
                if put_resp.status_code in (200, 201):
                    logger.info("[GitHub Sync OK] %s:%s/%s", rep, br, clean_path)
                    return True, f"Pushed to {rep}@{br}:{clean_path}"

                if put_resp.status_code == 409 and attempt == 0:
                    logger.warning("[GitHub Sync 409 Conflict] Retrying %s", clean_path)
                    continue

                msg = f"PUT failed ({put_resp.status_code}): {put_resp.text[:180]}"
                logger.error("[GitHub Sync Error] %s %s", clean_path, msg)
                return False, msg

            return False, "Exhausted retries after 409 conflict"
        except Exception as exc:
            logger.error("[GitHub Sync Exception] %s: %s", clean_path, exc)
            return False, str(exc)


def _schedule_github_push(payload: dict, commit_msg: str) -> None:
    """Schedule a non-blocking GitHub push if an asyncio loop is running."""
    _, _, _, path = get_github_sync_config()

    def _worker() -> None:
        push_json_to_github(payload=payload, file_path=path, commit_msg=commit_msg)

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(asyncio.to_thread(_worker))
    except RuntimeError:
        _worker()


def build_personal_growth_payload(data: dict) -> dict:
    """Build clean {"movies": [...]} payload for the Personal Growth site."""
    entries: list[dict] = []
    seen_keys: set[tuple[str, str]] = set()
    cache = data.get("catalog_cache", {}) if isinstance(data.get("catalog_cache"), dict) else {}

    def _clean_type(raw_type: object) -> str:
        t = str(raw_type or "movie").strip().lower()
        return "Series" if ("series" in t or t == "tv") else "Movie"

    for item in data.get("watched", []):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        m_type = _clean_type(item.get("type"))
        dedup = (title.lower(), m_type)
        if dedup in seen_keys:
            continue
        seen_keys.add(dedup)

        raw_rating = item.get("rating")
        if isinstance(raw_rating, (int, float)) and raw_rating > 0:
            rating_val: int | None = int(raw_rating)
        elif isinstance(raw_rating, str) and raw_rating.strip().isdigit() and int(raw_rating.strip()) > 0:
            rating_val = int(raw_rating.strip())
        else:
            rating_val = None

        entries.append({
            "title": title,
            "type": m_type,
            "status": "Watched",
            "rating": rating_val,
        })

    for wid in data.get("watchlist", []):
        if isinstance(wid, dict):
            info = wid
            wid_str = str(wid.get("id") or "")
        else:
            wid_str = str(wid)
            cached = cache.get(wid_str)
            info = cached if isinstance(cached, dict) else {"title": wid_str, "type": "movie"}

        title = str(info.get("title") or wid_str).strip()
        if not title:
            continue
        m_type = _clean_type(info.get("type"))
        dedup = (title.lower(), m_type)
        if dedup in seen_keys:
            continue
        seen_keys.add(dedup)

        entries.append({
            "title": title,
            "type": m_type,
            "status": "Watchlist",
            "rating": None,
        })

    return {"movies": entries}


def sync_personal_growth_json(
    data: dict,
    push_remote: bool = True,
    commit_msg: str = "sync: update personal_growth_movies.json",
    blocking: bool = False,
) -> tuple[dict, tuple[bool, str] | None]:
    """Write personal_growth_movies.json locally and optionally sync to GitHub."""
    payload = build_personal_growth_payload(data)
    with open(PERSONAL_GROWTH_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    sync_result: tuple[bool, str] | None = None
    if push_remote:
        if blocking:
            _, _, _, path = get_github_sync_config()
            sync_result = push_json_to_github(payload=payload, file_path=path, commit_msg=commit_msg)
        else:
            _schedule_github_push(payload=payload, commit_msg=commit_msg)
    return payload, sync_result


def load_data() -> dict:
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = {}

    data.setdefault("watched", [])
    data.setdefault("watchlist", [])
    data.setdefault("ignored", [])
    data.setdefault("favorite_actors", [])
    data.setdefault("catalog_cache", {})
    data.setdefault("imdb_to_tmdb", {})
    return data


def save_data(
    data: dict,
    push_remote: bool = True,
    commit_msg: str = "sync: update personal_growth_movies.json",
) -> None:
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    sync_personal_growth_json(data, push_remote=push_remote, commit_msg=commit_msg, blocking=False)


TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"


def build_poster_url(poster_path: str | None) -> str | None:
    if not poster_path:
        return None
    return f"{TMDB_IMAGE_BASE}{poster_path}"


def is_already_known(item_id: str, title: str, data: dict, extra_ids: set[str] | None = None) -> bool:
    """Return True if the title or any of its IDs is in watched, watchlist, or ignored."""
    norm_title = (title or "").strip().lower()
    candidate_ids = {str(item_id)} if item_id else set()
    if extra_ids:
        candidate_ids |= {str(x) for x in extra_ids if x}

    if candidate_ids & (set(data.get("watchlist", [])) | set(data.get("ignored", []))):
        return True

    for w in data.get("watched", []):
        if str(w.get("id", "")) in candidate_ids or str(w.get("tmdb_id", "")) in candidate_ids:
            return True
        if norm_title and str(w.get("title", "")).strip().lower() == norm_title:
            return True

    for wid in data.get("watchlist", []):
        cached_title = str(data.get("catalog_cache", {}).get(wid, {}).get("title", "")).strip().lower()
        if norm_title and cached_title == norm_title:
            return True

    return False


def get_tmdb_genre_map() -> dict[int, str]:
    if not TMDB_KEY:
        return {}
    mapping: dict[int, str] = {}
    for kind in ("movie", "tv"):
        res = requests.get(
            f"https://api.themoviedb.org/3/genre/{kind}/list",
            params={"api_key": TMDB_KEY},
            timeout=8,
        ).json()
        for g in res.get("genres", []):
            mapping[g["id"]] = g["name"]
    return mapping


def lookup_title_metadata(query_title: str) -> dict | None:
    if not TMDB_KEY:
        return None
    search = requests.get(
        "https://api.themoviedb.org/3/search/multi",
        params={"api_key": TMDB_KEY, "query": query_title},
        timeout=8,
    ).json()

    hit = next(
        (r for r in search.get("results", []) if r.get("media_type") in ("movie", "tv")),
        None,
    )
    if not hit:
        return None

    media_kind = hit["media_type"]
    tmdb_id = hit["id"]
    official_title = hit.get("title") or hit.get("name") or query_title
    genre_map = get_tmdb_genre_map()
    genres = [genre_map[gid] for gid in hit.get("genre_ids", []) if gid in genre_map]

    ext = requests.get(
        f"https://api.themoviedb.org/3/{media_kind}/{tmdb_id}/external_ids",
        params={"api_key": TMDB_KEY},
        timeout=8,
    ).json()
    imdb_id = ext.get("imdb_id") or f"tmdb_{tmdb_id}"

    return {
        "id": imdb_id,
        "tmdb_id": tmdb_id,
        "title": official_title,
        "type": "series" if media_kind == "tv" else "movie",
        "genres": genres,
    }


def resolve_tmdb_id(imdb_id: str, data: dict) -> int | None:
    if not imdb_id or not TMDB_KEY:
        return None
    if imdb_id in data["imdb_to_tmdb"]:
        return data["imdb_to_tmdb"][imdb_id]

    res = requests.get(
        f"https://api.themoviedb.org/3/find/{imdb_id}",
        params={"api_key": TMDB_KEY, "external_source": "imdb_id"},
        timeout=8,
    ).json()

    tmdb_id = None
    if res.get("movie_results"):
        tmdb_id = res["movie_results"][0]["id"]
    elif res.get("tv_results"):
        tmdb_id = res["tv_results"][0]["id"]

    data["imdb_to_tmdb"][imdb_id] = tmdb_id
    return tmdb_id


def import_imdb_csvs(data: dict) -> None:
    changed = False
    if os.path.exists(RATINGS_CSV):
        existing_ids = {item["id"] for item in data["watched"]}
        with open(RATINGS_CSV, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                imdb_id = (row.get("Const") or "").strip()
                title = (row.get("Title") or "").strip()
                if not imdb_id or not title or imdb_id in existing_ids:
                    continue
                raw_type = (row.get("Title Type") or "").lower()
                media_type = "series" if ("series" in raw_type or "mini" in raw_type) else "movie"
                rating_val = (row.get("Your Rating") or "").strip()
                genres = [g.strip() for g in (row.get("Genres") or "").split(",") if g.strip()]

                data["watched"].append({
                    "id": imdb_id,
                    "tmdb_id": None,
                    "title": title,
                    "type": media_type,
                    "rating": int(rating_val) if rating_val.isdigit() else 0,
                    "genres": genres,
                })
                existing_ids.add(imdb_id)
                changed = True

    if os.path.exists(WATCHLIST_CSV):
        with open(WATCHLIST_CSV, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                imdb_id = (row.get("Const") or "").strip()
                title = (row.get("Title") or "").strip()
                if not imdb_id or not title:
                    continue
                if imdb_id not in data["watchlist"]:
                    data["watchlist"].append(imdb_id)
                    changed = True
                data["catalog_cache"][imdb_id] = {
                    "id": imdb_id,
                    "title": title,
                    "reason": f"Imported from IMDb Watchlist ({(row.get('Title Type') or '').strip()})",
                }

    if os.path.exists(PEOPLE_CSV):
        with open(PEOPLE_CSV, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                name = ((row.get("Name") or row.get("Title") or "")).strip()
                if name and name not in data["favorite_actors"]:
                    data["favorite_actors"].append(name)
                    changed = True

    if changed:
        save_data(data, push_remote=True, commit_msg="sync: import IMDb CSVs")


def get_external_ratings(imdb_id: str) -> str:
    if not OMDB_KEY or not imdb_id:
        return ""
    res = requests.get(
        "https://www.omdbapi.com/",
        params={"i": imdb_id, "apikey": OMDB_KEY},
        timeout=8,
    ).json()
    imdb = res.get("imdbRating", "N/A")
    rt = next(
        (r["Value"] for r in res.get("Ratings", []) if r["Source"] == "Rotten Tomatoes"),
        "N/A",
    )
    return f"IMDb: {imdb}/10 | RT: {rt}"


def get_collection_next_picks(data: dict, limit: int = 3) -> list[dict]:
    if not TMDB_KEY:
        return []
    picks: list[dict] = []
    checked = 0
    for item in data["watched"]:
        if item.get("type") != "movie":
            continue
        checked += 1
        if checked > 30:
            break
        if not item.get("tmdb_id"):
            item["tmdb_id"] = resolve_tmdb_id(item["id"], data)
        if not item.get("tmdb_id"):
            continue

        movie = requests.get(
            f"https://api.themoviedb.org/3/movie/{item['tmdb_id']}",
            params={"api_key": TMDB_KEY},
            timeout=8,
        ).json()
        col = movie.get("belongs_to_collection")
        if not col:
            continue

        col_data = requests.get(
            f"https://api.themoviedb.org/3/collection/{col['id']}",
            params={"api_key": TMDB_KEY},
            timeout=8,
        ).json()
        parts = sorted(col_data.get("parts", []), key=lambda p: p.get("release_date") or "9999")
        for part in parts:
            pid = str(part["id"])
            title = part.get("title") or ""
            if not title or is_already_known(pid, title, data):
                continue
            picks.append({
                "id": pid,
                "tmdb_id": part["id"],
                "title": title,
                "type": "movie",
                "genres": [],
                "reason": f"Next in {col['name']}",
                "overview": part.get("overview", ""),
                "poster_url": build_poster_url(part.get("poster_path")),
            })
            break
        if len(picks) >= limit:
            break

    save_data(data, push_remote=False)
    return picks


def get_actor_picks(data: dict, limit: int = 3) -> list[dict]:
    if not TMDB_KEY:
        return []
    picks: list[dict] = []

    for actor in data.get("favorite_actors", []):
        search = requests.get(
            "https://api.themoviedb.org/3/search/person",
            params={"api_key": TMDB_KEY, "query": actor},
            timeout=8,
        ).json()
        if not search.get("results"):
            continue
        person_id = search["results"][0]["id"]
        credits = requests.get(
            f"https://api.themoviedb.org/3/person/{person_id}/combined_credits",
            params={"api_key": TMDB_KEY},
            timeout=8,
        ).json().get("cast", [])

        top_credits = sorted(credits, key=lambda c: c.get("vote_count", 0), reverse=True)
        for c in top_credits:
            cid = str(c["id"])
            title = c.get("title") or c.get("name") or ""
            if not title or is_already_known(cid, title, data):
                continue
            media_type = "series" if c.get("media_type") == "tv" else "movie"
            picks.append({
                "id": cid,
                "tmdb_id": c["id"],
                "title": title,
                "type": media_type,
                "genres": [],
                "reason": f"Starring {actor}",
                "overview": c.get("overview", ""),
                "poster_url": build_poster_url(c.get("poster_path")),
            })
            break
        if len(picks) >= limit:
            break
    return picks


def get_top_genre_picks(data: dict, limit: int = 3) -> list[dict]:
    if not TMDB_KEY or not data["watched"]:
        return []

    genre_scores: dict[str, list[int]] = defaultdict(list)
    for item in data["watched"]:
        if item.get("rating", 0) > 0:
            for g in item.get("genres", []):
                genre_scores[g].append(item["rating"])

    if not genre_scores:
        return []

    best_genre = max(genre_scores.items(), key=lambda kv: sum(kv[1]) / len(kv[1]))[0]
    genres_list = requests.get(
        "https://api.themoviedb.org/3/genre/movie/list",
        params={"api_key": TMDB_KEY},
        timeout=8,
    ).json().get("genres", [])
    genre_id = next((g["id"] for g in genres_list if g["name"].lower() == best_genre.lower()), None)
    if not genre_id:
        return []

    discover = requests.get(
        "https://api.themoviedb.org/3/discover/movie",
        params={
            "api_key": TMDB_KEY,
            "with_genres": genre_id,
            "sort_by": "vote_average.desc",
            "vote_count.gte": 1500,
        },
        timeout=8,
    ).json().get("results", [])

    picks: list[dict] = []
    for m in discover:
        mid = str(m["id"])
        title = m.get("title") or ""
        if not title:
            continue
        ext = requests.get(
            f"https://api.themoviedb.org/3/movie/{mid}/external_ids",
            params={"api_key": TMDB_KEY},
            timeout=8,
        ).json()
        imdb_id = ext.get("imdb_id", "")
        if is_already_known(mid, title, data, extra_ids={imdb_id}):
            continue

        scores = get_external_ratings(imdb_id)
        picks.append({
            "id": mid,
            "tmdb_id": m["id"],
            "title": title,
            "type": "movie",
            "genres": [best_genre],
            "reason": f"Top-rated in your favorite genre: {best_genre}",
            "scores": scores,
            "overview": m.get("overview", ""),
            "poster_url": build_poster_url(m.get("poster_path")),
        })
        if len(picks) >= limit:
            break
    return picks


def build_action_keyboard(item_id: str, item: dict | None = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("➕ Watchlist", callback_data=f"wl:{item_id}"),
            InlineKeyboardButton("✅ Seen", callback_data=f"seen:{item_id}"),
            InlineKeyboardButton("🚫 Hide", callback_data=f"ign:{item_id}"),
        ]
    ]
    if item and item.get("tmdb_id"):
        m_kind = "series" if item.get("type") == "series" else "movie"
        rows.append([
            InlineKeyboardButton(
                "🎞 Trailer & Stream",
                callback_data=f"mediaextra:{m_kind}:{item['tmdb_id']}",
            )
        ])
    return InlineKeyboardMarkup(rows)


def build_rating_keyboard(item_id: str) -> InlineKeyboardMarkup:
    row1 = [InlineKeyboardButton(str(n), callback_data=f"rate:{item_id}:{n}") for n in range(1, 6)]
    row2 = [InlineKeyboardButton(str(n), callback_data=f"rate:{item_id}:{n}") for n in range(6, 11)]
    return InlineKeyboardMarkup([row1, row2])


def render_watched_page(data: dict, page: int) -> tuple[str, InlineKeyboardMarkup | None]:
    items = sorted(data["watched"], key=lambda x: x.get("rating", 0), reverse=True)
    total = len(items)
    if total == 0:
        return "No watched titles found yet.", None

    max_page = (total - 1) // PAGE_SIZE
    page = max(0, min(page, max_page))
    start = page * PAGE_SIZE
    chunk = items[start : start + PAGE_SIZE]

    lines = [f"<b>Watched &amp; Rated (Page {page + 1}/{max_page + 1} — {total} total):</b>\n"]
    for idx, item in enumerate(chunk, start=start + 1):
        safe_title = html.escape(str(item.get("title", "")))
        safe_type = html.escape(str(item.get("type", "movie")))
        lines.append(f"{idx}. {safe_title} ({safe_type}) — <b>{item.get('rating', 0)}/10</b>")

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"page:watched:{page - 1}"))
    if page < max_page:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"page:watched:{page + 1}"))

    markup = InlineKeyboardMarkup([nav]) if nav else None
    return "\n".join(lines), markup


def render_watchlist_page(data: dict, page: int) -> tuple[str, InlineKeyboardMarkup | None]:
    wl_ids = data.get("watchlist", [])
    total = len(wl_ids)
    if total == 0:
        return "Your watchlist is empty.", None

    max_page = (total - 1) // PAGE_SIZE
    page = max(0, min(page, max_page))
    start = page * PAGE_SIZE
    chunk = wl_ids[start : start + PAGE_SIZE]

    lines = [f"<b>Your Watchlist (Page {page + 1}/{max_page + 1} — {total} items):</b>\n"]
    for idx, wid in enumerate(chunk, start=start + 1):
        info = data.get("catalog_cache", {}).get(wid, {"title": wid, "reason": ""})
        safe_title = html.escape(str(info.get("title", wid))[:80])
        reason_raw = str(info.get("reason", "")).strip()
        reason_str = f" — {html.escape(reason_raw[:60])}" if reason_raw else ""
        lines.append(f"{idx}. <b>{safe_title}</b>{reason_str}")

    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3890] + "\n..."

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"page:watchlist:{page - 1}"))
    if page < max_page:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"page:watchlist:{page + 1}"))

    markup = InlineKeyboardMarkup([nav]) if nav else None
    return text, markup


async def send_recommendation_cards(update: Update, items: list[dict], data: dict) -> None:
    if not items:
        await update.message.reply_text("No new suggestions right now.")
        return
    for item in items:
        item_id = str(item["id"])
        data["catalog_cache"][item_id] = item
        safe_title = html.escape(str(item.get("title", "Untitled")))
        safe_reason = html.escape(str(item.get("reason", "")))
        safe_overview = html.escape(str(item.get("overview", ""))[:200])
        scores_line = f"\n⭐ {html.escape(str(item['scores']))}" if item.get("scores") else ""

        caption = (
            f"<b>{safe_title}</b>\n"
            f"<i>{safe_reason}</i>{scores_line}\n\n"
            f"{safe_overview}..."
        )
        markup = build_action_keyboard(item_id, item)
        poster_url = item.get("poster_url")

        if poster_url:
            await update.message.reply_photo(
                photo=poster_url,
                caption=caption,
                parse_mode="HTML",
                reply_markup=markup,
            )
        else:
            await update.message.reply_text(
                caption,
                parse_mode="HTML",
                reply_markup=markup,
            )
    save_data(data, push_remote=False)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🎬 <b>Parsa IMDb Bot is online!</b>\n\n"
        "Tap any command below or use the keyboard buttons:\n"
        "• /watched — All watched titles &amp; ratings\n"
        "• /watchlist — Your saved watchlist\n"
        "• /favorites — Favorite actors &amp; actresses\n"
        "• /recommend — Personalized recommendations\n"
        "• /upcoming — Upcoming releases\n"
        "• /done — Mark a watchlist item as watched\n"
        "• /export_growth — Export &amp; push JSON to GitHub\n"
        "• /sync_growth — Test/force GitHub sync status\n"
        "• /help — Command guide &amp; examples",
        parse_mode="HTML",
        reply_markup=MAIN_MENU_KEYBOARD,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    help_text = (
        "<b>Movie &amp; Series Bot Commands:</b>\n\n"
        "• /watched — Show all watched titles &amp; ratings (20 per page)\n"
        "• /rating — View your watched ratings list (20 per page)\n"
        "• /favorites — List favorite actors &amp; actresses\n"
        "• /watchlist — Show your watchlist (20 per page)\n"
        "• /find — Tap and type a title to check your Watch History or Watchlist\n"
        "• /recommend — Picks from collections, favorite cast &amp; top genres\n"
        "• /upcoming — Browse upcoming movie releases\n"
        "• /done — Mark a watchlist item as watched\n"
        "• /search &lt;Title&gt; — Check library or add to watchlist\n"
        "• /rate &lt;Title&gt; &lt;1-10&gt; — Log a rating\n"
        "• /addactor &lt;Name&gt; — Add a favorite actor/actress\n"
        "• /removeactor &lt;Name&gt; — Remove a favorite actor/actress\n"
        "• /export — Download full backup JSON and CSVs\n"
        "• /export_growth — Export &amp; push JSON for Personal Growth\n"
        "• /sync_growth — Force-push JSON to GitHub and show result"
    )
    await update.message.reply_text(help_text, parse_mode="HTML", reply_markup=MAIN_MENU_KEYBOARD)


async def watched_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = load_data()
    text, markup = render_watched_page(data, page=0)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def watchlist_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = load_data()
    text, markup = render_watchlist_page(data, page=0)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


def build_actor_filmography_html(person_id: int, data: dict) -> str:
    person_info = requests.get(
        f"https://api.themoviedb.org/3/person/{person_id}",
        params={"api_key": TMDB_KEY},
        timeout=8,
    ).json()
    person_name = html.escape(str(person_info.get("name") or "Actor"))

    credits = requests.get(
        f"https://api.themoviedb.org/3/person/{person_id}/combined_credits",
        params={"api_key": TMDB_KEY},
        timeout=8,
    ).json().get("cast", [])

    seen_movie_ids: set[str] = set()
    seen_series_ids: set[str] = set()
    movies: list[dict] = []
    series: list[dict] = []

    for c in credits:
        media_type = c.get("media_type")
        cid = str(c.get("id", ""))
        if media_type == "movie":
            title = (c.get("title") or c.get("name") or "").strip()
            if title and cid not in seen_movie_ids:
                seen_movie_ids.add(cid)
                movies.append(c)
        elif media_type == "tv":
            title = (c.get("name") or c.get("title") or "").strip()
            if title and cid not in seen_series_ids:
                seen_series_ids.add(cid)
                series.append(c)

    def credit_rank(item: dict) -> tuple[float, int]:
        return (float(item.get("popularity") or 0.0), int(item.get("vote_count") or 0))

    movies.sort(key=credit_rank, reverse=True)
    series.sort(key=credit_rank, reverse=True)

    lines = [f"<b>🎬 {person_name} — Movies &amp; Series:</b>\n"]
    if movies:
        lines.append("<b>Movies:</b>")
        for m in movies[:10]:
            m_title = str(m.get("title") or m.get("name") or "Untitled").strip()
            yr = (m.get("release_date") or "")[:4]
            yr_str = f" ({yr})" if yr else ""
            known = is_already_known(str(m.get("id", "")), m_title, data)
            lines.append(f"• {html.escape(m_title)}{html.escape(yr_str)}{' ✅' if known else ''}")

    if series:
        lines.append("\n<b>Series:</b>")
        for s in series[:8]:
            s_title = str(s.get("name") or s.get("title") or "Untitled").strip()
            yr = (s.get("first_air_date") or "")[:4]
            yr_str = f" ({yr})" if yr else ""
            known = is_already_known(str(s.get("id", "")), s_title, data)
            lines.append(f"• {html.escape(s_title)}{html.escape(yr_str)}{' ✅' if known else ''}")

    if len(lines) == 1:
        lines.append("No movies or series found for this person.")

    output = "\n".join(lines)
    return output[:3890] + "\n..." if len(output) > 3900 else output


async def favorites_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = load_data()
    actors = [str(a).strip() for a in data.get("favorite_actors", []) if str(a).strip()]
    if not actors:
        await update.message.reply_text("Your favorites list is empty. Use /addactor to add someone.")
        return

    lines = [f"<b>🌟 Favorite Actors &amp; Actresses ({len(actors)}):</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []

    for idx, name in enumerate(actors):
        lines.append(f"{idx + 1}. {html.escape(name)}")
        row.append(InlineKeyboardButton(f"🎬 {name[:24]}", callback_data=f"actorbyname:{idx}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    lines.append("\n<i>Tap a name below to view their top movies &amp; series:</i>")
    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def recommend_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = load_data()
    if not TMDB_KEY:
        await update.message.reply_text("TMDB_API_KEY is not set.")
        return

    await update.message.reply_text("Scanning your collections, favorite actors, and top genres...")
    recs = (
        get_collection_next_picks(data, limit=2)
        + get_actor_picks(data, limit=2)
        + get_top_genre_picks(data, limit=2)
    )
    if not recs:
        await update.message.reply_text("No new recommendations found.")
        return
    await send_recommendation_cards(update, recs, data)


def resolve_tv_tmdb_id(item: dict, data: dict) -> int | None:
    if item.get("tmdb_id"):
        return int(item["tmdb_id"])
    item_id = str(item.get("id", "")).strip()
    title = str(item.get("title", "")).strip()
    cache = data.setdefault("imdb_to_tmdb", {})

    if item_id in cache and cache[item_id]:
        item["tmdb_id"] = int(cache[item_id])
        return item["tmdb_id"]

    if item_id.startswith("tt") and TMDB_KEY:
        found = requests.get(
            f"https://api.themoviedb.org/3/find/{item_id}",
            params={"api_key": TMDB_KEY, "external_source": "imdb_id"},
            timeout=8,
        ).json()
        tv_hits = found.get("tv_results", [])
        if tv_hits:
            tmdb_num = int(tv_hits[0]["id"])
            cache[item_id] = tmdb_num
            item["tmdb_id"] = tmdb_num
            return tmdb_num

    if title and TMDB_KEY:
        search = requests.get(
            "https://api.themoviedb.org/3/search/tv",
            params={"api_key": TMDB_KEY, "query": title},
            timeout=8,
        ).json().get("results", [])
        if search:
            tmdb_num = int(search[0]["id"])
            if item_id:
                cache[item_id] = tmdb_num
            item["tmdb_id"] = tmdb_num
            return tmdb_num
    return None


async def upcoming_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = load_data()
    if not TMDB_KEY:
        await update.message.reply_text("Set TMDB_API_KEY to fetch live upcoming movies and TV seasons.")
        return

    await update.message.reply_text("Checking upcoming TV seasons, favorite cast, and top genres...")
    today_str = date.today().isoformat()
    items: list[dict] = []
    picked_keys: set[str] = set()
    ignored_set = set(data.get("ignored", []))
    watchlist_set = set(data.get("watchlist", []))

    def add_card(card: dict, unique_key: str) -> bool:
        if (
            unique_key in picked_keys
            or unique_key in ignored_set
            or unique_key in watchlist_set
            or is_already_known(unique_key, card.get("title", ""), data)
        ):
            return False
        picked_keys.add(unique_key)
        items.append(card)
        return True

    tv_checked = 0
    for w in data.get("watched", []):
        if len(items) >= 2 or tv_checked >= 25:
            break
        if w.get("type") != "series":
            continue
        tv_checked += 1
        tv_id = resolve_tv_tmdb_id(w, data)
        if not tv_id:
            continue
        tv_detail = requests.get(
            f"https://api.themoviedb.org/3/tv/{tv_id}",
            params={"api_key": TMDB_KEY},
            timeout=8,
        ).json()
        next_ep = tv_detail.get("next_episode_to_air") or {}
        air_date = (next_ep.get("air_date") or "").strip()
        season_num = next_ep.get("season_number")
        if air_date and air_date >= today_str and season_num:
            show_title = (tv_detail.get("name") or w.get("title") or "Untitled Series").strip()
            card_id = f"tv_{tv_id}_s{season_num}"
            add_card(
                {
                    "id": card_id,
                    "tmdb_id": tv_id,
                    "title": f"{show_title} — Season {season_num}",
                    "type": "series",
                    "genres": [],
                    "reason": f"Upcoming Season {season_num} • Airs {air_date}",
                    "overview": next_ep.get("overview") or tv_detail.get("overview", ""),
                    "poster_url": build_poster_url(tv_detail.get("poster_path")),
                },
                unique_key=card_id,
            )

    def try_add_upcoming_movie(movie_obj: dict, reason_prefix: str) -> bool:
        mid = str(movie_obj.get("id", ""))
        title = (movie_obj.get("title") or "").strip()
        rel_date = (movie_obj.get("release_date") or "").strip()
        if not mid or not title or not rel_date or rel_date < today_str or mid in picked_keys:
            return False
        ext = requests.get(
            f"https://api.themoviedb.org/3/movie/{mid}/external_ids",
            params={"api_key": TMDB_KEY},
            timeout=8,
        ).json()
        imdb_id = ext.get("imdb_id", "")
        if is_already_known(mid, title, data, extra_ids={imdb_id}):
            return False
        return add_card(
            {
                "id": mid,
                "tmdb_id": movie_obj["id"],
                "title": title,
                "type": "movie",
                "genres": [],
                "reason": f"{reason_prefix} • Releases {rel_date}",
                "overview": movie_obj.get("overview", ""),
                "poster_url": build_poster_url(movie_obj.get("poster_path")),
            },
            unique_key=mid,
        )

    for actor in data.get("favorite_actors", []):
        if len(items) >= 4:
            break
        person_search = requests.get(
            "https://api.themoviedb.org/3/search/person",
            params={"api_key": TMDB_KEY, "query": actor},
            timeout=8,
        ).json().get("results", [])
        if not person_search:
            continue
        person_id = person_search[0]["id"]
        actor_movies = requests.get(
            "https://api.themoviedb.org/3/discover/movie",
            params={
                "api_key": TMDB_KEY,
                "with_cast": person_id,
                "primary_release_date.gte": today_str,
                "sort_by": "primary_release_date.asc",
            },
            timeout=8,
        ).json().get("results", [])
        for m in actor_movies:
            if try_add_upcoming_movie(m, f"Starring {actor}"):
                break

    if len(items) < 6:
        popular_upcoming = requests.get(
            "https://api.themoviedb.org/3/discover/movie",
            params={
                "api_key": TMDB_KEY,
                "region": "US",
                "primary_release_date.gte": today_str,
                "sort_by": "popularity.desc",
            },
            timeout=8,
        ).json().get("results", [])
        for m in popular_upcoming:
            try_add_upcoming_movie(m, "Upcoming Release")
            if len(items) >= 6:
                break

    save_data(data, push_remote=False)
    await send_recommendation_cards(update, items, data)


DONE_PAGE_SIZE = 10


def render_done_page(data: dict, page: int) -> tuple[str, InlineKeyboardMarkup | None]:
    wl_ids = data.get("watchlist", [])
    total = len(wl_ids)
    if total == 0:
        return "Your watchlist is empty — nothing to mark as done.", None

    max_page = (total - 1) // DONE_PAGE_SIZE
    page = max(0, min(page, max_page))
    start = page * DONE_PAGE_SIZE
    chunk = wl_ids[start : start + DONE_PAGE_SIZE]

    buttons: list[list[InlineKeyboardButton]] = []
    for wid in chunk:
        info = data.get("catalog_cache", {}).get(wid, {"title": wid})
        title = str(info.get("title", wid)).strip()
        buttons.append([InlineKeyboardButton(f"✅ {title[:42]}", callback_data=f"done:{wid}")])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"page:done:{page - 1}"))
    if page < max_page:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"page:done:{page + 1}"))
    if nav:
        buttons.append(nav)

    header = (
        f"<b>🎬 Mark Watched &amp; Rate (Page {page + 1}/{max_page + 1} — {total} in watchlist):</b>\n"
        "Tap a title below:"
    )
    return header, InlineKeyboardMarkup(buttons)


async def done_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = load_data()
    if context.args:
        query_title = " ".join(context.args).strip().lower()
        for wid in list(data.get("watchlist", [])):
            info = data.get("catalog_cache", {}).get(wid, {"title": wid})
            title = str(info.get("title", wid)).strip()
            if query_title in title.lower():
                data["watchlist"] = [w for w in data["watchlist"] if w != wid]
                if not any(w["id"] == wid for w in data["watched"]):
                    data["watched"].append({
                        "id": wid,
                        "tmdb_id": info.get("tmdb_id"),
                        "title": title,
                        "type": info.get("type", "movie"),
                        "rating": 0,
                        "genres": info.get("genres", []),
                    })
                save_data(data, commit_msg=f"watched: {title}")
                await update.message.reply_text(
                    f"🎬 Moved <b>{html.escape(title)}</b> to watched.\nTap a rating (1–10):",
                    parse_mode="HTML",
                    reply_markup=build_rating_keyboard(wid),
                )
                return
        await update.message.reply_text(
            f"Could not find \"{html.escape(' '.join(context.args))}\" in your watchlist."
        )
        return

    text, markup = render_done_page(data, page=0)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def rate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if len(context.args) < 2 or not context.args[-1].isdigit():
        await update.message.reply_text(
            "Usage: /rate &lt;Title&gt; &lt;1-10&gt;\nExample: /rate Dune: Part Two 9",
            parse_mode="HTML",
        )
        return

    score = int(context.args[-1])
    if not 1 <= score <= 10:
        await update.message.reply_text("Rating must be a whole number between 1 and 10.")
        return

    raw_title = " ".join(context.args[:-1]).strip()
    meta = lookup_title_metadata(raw_title)

    entry = (
        {
            "id": meta["id"],
            "tmdb_id": meta["tmdb_id"],
            "title": meta["title"],
            "type": meta["type"],
            "rating": score,
            "genres": meta["genres"],
        }
        if meta
        else {
            "id": f"manual_{raw_title.lower().replace(' ', '_')}",
            "tmdb_id": None,
            "title": raw_title,
            "type": "movie",
            "rating": score,
            "genres": [],
        }
    )

    data = load_data()
    existing = next(
        (
            item
            for item in data["watched"]
            if item["id"] == entry["id"] or item["title"].lower() == entry["title"].lower()
        ),
        None,
    )
    if existing:
        existing["rating"] = score
        if entry["genres"]:
            existing["genres"] = entry["genres"]
        if entry["tmdb_id"]:
            existing["tmdb_id"] = entry["tmdb_id"]
        action_verb = "Updated rating for"
    else:
        data["watched"].append(entry)
        action_verb = "Logged"

    ids_to_clear = {entry["id"], str(entry["tmdb_id"])}
    data["watchlist"] = [
        wid
        for wid in data["watchlist"]
        if wid not in ids_to_clear
        and data.get("catalog_cache", {}).get(wid, {}).get("title", "").lower() != entry["title"].lower()
    ]

    save_data(data, commit_msg=f"rate: {entry['title']} ({score}/10)")
    safe_title = html.escape(entry["title"])
    genre_note = f" ({html.escape(', '.join(entry['genres']))})" if entry["genres"] else ""
    await update.message.reply_text(
        f"⭐ {action_verb} <b>{safe_title}</b>{genre_note} — <b>{score}/10</b>.\n"
        f"Removed from watchlist if present.",
        parse_mode="HTML",
    )


async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query_text = " ".join(context.args).strip()
    if not query_text:
        await update.message.reply_text("Usage: /search &lt;title&gt;", parse_mode="HTML")
        return

    data = load_data()
    q_lower = query_text.lower()
    local_lines = []
    for item in data["watched"]:
        if q_lower in item.get("title", "").lower():
            local_lines.append(
                f"✅ <b>Watched:</b> {html.escape(item['title'])} — <b>{item.get('rating', 0)}/10</b>"
            )
    for wid in data.get("watchlist", []):
        info = data.get("catalog_cache", {}).get(wid, {"title": wid})
        if q_lower in str(info.get("title", "")).lower():
            local_lines.append(f"📌 <b>In Watchlist:</b> {html.escape(str(info['title']))}")

    if local_lines:
        await update.message.reply_text("<b>In Your Library:</b>\n" + "\n".join(local_lines[:10]), parse_mode="HTML")


async def removeactor_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    target = " ".join(context.args).strip()
    if not target:
        await update.message.reply_text("Usage: /removeactor &lt;Name&gt;", parse_mode="HTML")
        return

    data = load_data()
    matched = next((a for a in data["favorite_actors"] if a.lower() == target.lower()), None)
    if not matched:
        await update.message.reply_text(f"<b>{html.escape(target)}</b> was not found.", parse_mode="HTML")
        return

    data["favorite_actors"] = [a for a in data["favorite_actors"] if a != matched]
    save_data(data, push_remote=False)
    await update.message.reply_text(f"🗑️ Removed <b>{html.escape(matched)}</b>.", parse_mode="HTML")


def build_watched_rating_keyboard(idx: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"⭐ {n}", callback_data=f"setrate:{idx}:{n}") for n in range(1, 6)],
        [InlineKeyboardButton(f"⭐ {n}", callback_data=f"setrate:{idx}:{n}") for n in range(6, 11)],
        [InlineKeyboardButton("🗑 Remove from Watched", callback_data=f"delwatched:{idx}")],
    ]
    return InlineKeyboardMarkup(rows)


async def update_card_message(
    query: CallbackQuery,
    text: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "HTML",
    caption: str | None = None,
) -> None:
    msg = query.message
    if not msg:
        return
    content = caption if caption is not None else (text or "")
    try:
        if getattr(msg, "photo", None):
            await msg.edit_caption(caption=content[:1024], parse_mode=parse_mode, reply_markup=reply_markup)
        else:
            await msg.edit_text(
                text=content,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        raise


def find_existing_status(
    data: dict,
    tmdb_id: int | None,
    imdb_id: str | None,
    title: str = "",
) -> tuple[str | None, int | None, int | None, str | None]:
    clean_title = title.strip().lower()
    for idx, item in enumerate(data.get("watched", [])):
        if not isinstance(item, dict):
            continue
        if (
            (tmdb_id and item.get("tmdb_id") == tmdb_id)
            or (imdb_id and item.get("imdb_id") == imdb_id)
            or (clean_title and str(item.get("title") or "").strip().lower() == clean_title)
        ):
            return "watched", item.get("rating"), idx, None

    cache = data.get("catalog_cache", {})
    for wid in data.get("watchlist", []):
        info = wid if isinstance(wid, dict) else cache.get(str(wid), {"title": str(wid)})
        wid_str = str(wid.get("id") if isinstance(wid, dict) else wid)
        if (
            (tmdb_id and info.get("tmdb_id") == tmdb_id)
            or (imdb_id and info.get("imdb_id") == imdb_id)
            or (clean_title and str(info.get("title") or "").strip().lower() == clean_title)
        ):
            return "watchlist", None, None, wid_str
    return None, None, None, None


async def handle_card_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    parts = (query.data or "").split(":")
    if len(parts) < 2:
        return

    action, item_id = parts[0], parts[1]
    data = load_data()
    info = data.get("catalog_cache", {}).get(item_id, {"title": item_id, "type": "movie", "genres": []})
    title = info.get("title", item_id)
    safe_title = html.escape(str(title))

    if action == "wl":
        norm_title = str(title).strip().lower()
        already_in_wl = item_id in data["watchlist"] or any(
            str(data.get("catalog_cache", {}).get(wid, {}).get("title", "")).strip().lower() == norm_title
            for wid in data.get("watchlist", [])
        )
        if not already_in_wl:
            data["watchlist"].append(item_id)
            data["catalog_cache"][item_id] = {
                "id": item_id,
                "tmdb_id": info.get("tmdb_id"),
                "title": title,
                "type": info.get("type", "movie"),
                "reason": info.get("reason", "Added from Upcoming"),
                "poster_url": info.get("poster_url"),
            }
        save_data(data, commit_msg=f"watchlist: +{title}")
        await update_card_message(query, f"✅ Added <b>{safe_title}</b> to your /watchlist.")

    elif action == "ign":
        if item_id not in data["ignored"]:
            data["ignored"].append(item_id)
        save_data(data, push_remote=False)
        await update_card_message(query, f"🚫 Hidden <b>{safe_title}</b>.")

    elif action == "delwatched" and item_id.isdigit():
        idx = int(item_id)
        watched_list = data.get("watched", [])
        if 0 <= idx < len(watched_list):
            removed = watched_list.pop(idx)
            r_title = str(removed.get("title", "Title"))
            save_data(data, commit_msg=f"watched: -{r_title}")
            await update_card_message(query, caption=f"🗑 Removed <b>{html.escape(r_title)}</b>.", reply_markup=None)

    elif action == "mediaextra" and len(parts) == 3 and parts[2].isdigit():
        details_html = fetch_trailer_and_providers(parts[1], int(parts[2]))
        if query.message:
            await query.message.reply_text(details_html, parse_mode="HTML", disable_web_page_preview=False)

    elif action == "halloffame":
        await update_card_message(query, build_hall_of_fame_text(data))

    elif action == "pickactor" and item_id.isdigit():
        reply_html, saved_id = save_confirmed_actor_by_id(int(item_id), data)
        markup = (
            InlineKeyboardMarkup([[InlineKeyboardButton("🎬 Movies & Series", callback_data=f"actorfilms:{saved_id}")]])
            if saved_id
            else None
        )
        await update_card_message(query, reply_html, reply_markup=markup)

    elif action == "picksearch" and len(parts) == 3 and parts[2].isdigit():
        if not TMDB_KEY:
            await update_card_message(query, "Set TMDB_API_KEY to view title details.")
            return
        m_kind = parts[1]
        tmdb_num = int(parts[2])
        endpoint = "tv" if m_kind == "series" else "movie"
        details = requests.get(
            f"https://api.themoviedb.org/3/{endpoint}/{tmdb_num}",
            params={"api_key": TMDB_KEY},
            timeout=8,
        ).json()
        title = (details.get("title") or details.get("name") or "Untitled").strip()
        date_str = (details.get("release_date") or details.get("first_air_date") or "").strip()
        year = date_str[:4] if len(date_str) >= 4 else "TBA"
        vote_avg = details.get("vote_average")
        rating_label = f"{float(vote_avg):.1f}/10" if isinstance(vote_avg, (int, float)) and vote_avg > 0 else "N/A"
        genres = [g.get("name") for g in details.get("genres", []) if g.get("name")]
        overview = (details.get("overview") or "No overview available.").strip()
        poster_url = build_poster_url(details.get("poster_path"))
        kind_label = "Series" if m_kind == "series" else "Movie"
        cid = f"tmdb_{endpoint}_{tmdb_num}"

        data.setdefault("catalog_cache", {})[cid] = {
            "id": cid,
            "tmdb_id": tmdb_num,
            "title": title,
            "type": m_kind,
            "genres": genres,
            "poster_url": poster_url,
            "reason": f"TMDb {kind_label} ({year}) • ⭐ {rating_label}",
        }
        save_data(data, push_remote=False)

        imdb_id = (details.get("imdb_id") or "").strip() or None
        status, existing_rating, watched_idx, existing_wid = find_existing_status(data, tmdb_num, imdb_id, title)
        caption = (
            f"<b>{html.escape(title)}</b> ({year})\n"
            f"<i>{kind_label} • TMDb ⭐ {rating_label}</i>\n\n"
            f"{html.escape(overview[:600])}"
        )
        if status == "watched":
            first_row = [InlineKeyboardButton("⭐ Update Rating", callback_data=f"pickrate:{watched_idx}")]
        elif status == "watchlist":
            first_row = [InlineKeyboardButton("✅ Watched & Rate", callback_data=f"done:{existing_wid or cid}")]
        else:
            first_row = [
                InlineKeyboardButton("➕ Watchlist", callback_data=f"wl:{cid}"),
                InlineKeyboardButton("✅ Watched & Rate", callback_data=f"done:{cid}"),
            ]
        card_kb = InlineKeyboardMarkup([
            first_row,
            [InlineKeyboardButton("🎞 Trailer & Stream", callback_data=f"mediaextra:{m_kind}:{tmdb_num}")],
        ])
        await update_card_message(query, f"✅ Selected <b>{html.escape(title)}</b> ({year}):")
        if query.message:
            if poster_url:
                try:
                    await query.message.reply_photo(photo=poster_url, caption=caption[:1024], parse_mode="HTML", reply_markup=card_kb)
                    return
                except Exception:
                    pass
            await query.message.reply_text(caption, parse_mode="HTML", reply_markup=card_kb)

    elif action == "findadd" and len(parts) == 3:
        mode, token = parts[1], parts[2]
        raw_title = PENDING_FIND_TITLES.get(token)
        if not raw_title:
            await update_card_message(query, "That search prompt expired. Run /find again.")
            return
        meta = lookup_title_metadata(raw_title) if TMDB_KEY else None
        final_title = meta["title"] if meta else raw_title
        item_key = meta["id"] if meta else f"manual_{raw_title.lower().replace(' ', '_')}"
        media_type = meta["type"] if meta else "movie"
        genres = meta["genres"] if meta else []
        tmdb_num_id = meta["tmdb_id"] if meta else None
        safe_final = html.escape(final_title)

        data["catalog_cache"][item_key] = {
            "id": item_key,
            "tmdb_id": tmdb_num_id,
            "title": final_title,
            "type": media_type,
            "genres": genres,
        }
        if mode == "wl":
            if item_key not in data["watchlist"]:
                data["watchlist"].append(item_key)
            save_data(data, commit_msg=f"watchlist: +{final_title}")
            msg = f"📌 Added <b>{safe_final}</b> to your /watchlist."
            if query.message and query.message.photo:
                await update_card_message(query, caption=msg)
            else:
                await update_card_message(query, msg)
        elif mode == "seen":
            data["watchlist"] = [
                wid for wid in data["watchlist"]
                if wid != item_key
                and str(data.get("catalog_cache", {}).get(wid, {}).get("title", "")).strip().lower() != final_title.lower()
            ]
            if not any(
                w["id"] == item_key or str(w.get("title", "")).strip().lower() == final_title.lower()
                for w in data["watched"]
            ):
                data["watched"].append({
                    "id": item_key,
                    "tmdb_id": tmdb_num_id,
                    "title": final_title,
                    "type": media_type,
                    "rating": 0,
                    "genres": genres,
                })
            save_data(data, commit_msg=f"watched: {final_title}")
            msg = f"✅ Added <b>{safe_final}</b> to your watch history.\nTap a rating (1–10):"
            if query.message and query.message.photo:
                await update_card_message(query, caption=msg, reply_markup=build_rating_keyboard(item_key))
            else:
                await update_card_message(query, msg, reply_markup=build_rating_keyboard(item_key))

    elif action == "actorfilms" and item_id.isdigit():
        await update_card_message(query, build_actor_filmography_html(int(item_id), data))

    elif action == "actorbyname" and item_id.isdigit():
        idx = int(item_id)
        actors = [str(a).strip() for a in data.get("favorite_actors", []) if str(a).strip()]
        if not (0 <= idx < len(actors)):
            return
        actor_name = actors[idx]
        res = requests.get(
            "https://api.themoviedb.org/3/search/person",
            params={"api_key": TMDB_KEY, "query": actor_name},
            timeout=8,
        ).json().get("results", [])
        if not res:
            return
        back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Favorites", callback_data="favback:0")]])
        await update_card_message(query, build_actor_filmography_html(int(res[0]["id"]), data), reply_markup=back_kb)

    elif action == "favback":
        actors = [str(a).strip() for a in data.get("favorite_actors", []) if str(a).strip()]
        lines = [f"<b>🌟 Favorite Actors &amp; Actresses ({len(actors)}):</b>\n"]
        buttons: list[list[InlineKeyboardButton]] = []
        row: list[InlineKeyboardButton] = []
        for idx, name in enumerate(actors):
            lines.append(f"{idx + 1}. {html.escape(name)}")
            row.append(InlineKeyboardButton(f"🎬 {name[:24]}", callback_data=f"actorbyname:{idx}"))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        await update_card_message(query, "\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons) if buttons else None)

    elif action == "done":
        data["watchlist"] = [wid for wid in data["watchlist"] if wid != item_id]
        if not any(w["id"] == item_id or w["title"].lower() == str(title).lower() for w in data["watched"]):
            data["watched"].append({
                "id": item_id,
                "tmdb_id": int(item_id) if item_id.isdigit() else None,
                "title": title,
                "type": info.get("type", "movie"),
                "rating": 0,
                "genres": info.get("genres", []),
            })
        save_data(data, commit_msg=f"watched: {title}")
        await update_card_message(
            query,
            f"🎬 Moved <b>{safe_title}</b> to watched.\nTap a rating (1–10):",
            reply_markup=build_rating_keyboard(item_id),
        )

    elif action == "rate" and len(parts) == 3 and parts[2].isdigit():
        score = int(parts[2])
        for w in data["watched"]:
            if w["id"] == item_id or w["title"].lower() == str(title).lower():
                w["rating"] = score
                break
        save_data(data, commit_msg=f"rate: {title} ({score}/10)")
        await update_card_message(query, f"⭐ Saved <b>{safe_title}</b> rating: <b>{score}/10</b>.")

    elif action == "page" and len(parts) == 3 and parts[2].lstrip("-").isdigit():
        list_kind, page_num = parts[1], int(parts[2])
        if list_kind == "watched":
            text, markup = render_watched_page(data, page=page_num)
        elif list_kind == "done":
            text, markup = render_done_page(data, page=page_num)
        else:
            text, markup = render_watchlist_page(data, page=page_num)
        await update_card_message(query, text, reply_markup=markup)

    elif action == "pickrate" and item_id.isdigit():
        idx = int(item_id)
        watched_list = data.get("watched", [])
        if 0 <= idx < len(watched_list):
            w_title = html.escape(str(watched_list[idx].get("title", "Title")))
            current_rating = watched_list[idx].get("rating", 0)
            curr_str = f"{current_rating}/10" if current_rating else "Unrated"
            await update_card_message(
                query,
                f"⭐ Select a new rating (1–10) for <b>{w_title}</b> (current: <b>{curr_str}</b>):",
                reply_markup=build_watched_rating_keyboard(idx),
            )

    elif action == "setrate" and len(parts) == 3 and item_id.isdigit() and parts[2].isdigit():
        idx, score = int(item_id), int(parts[2])
        watched_list = data.get("watched", [])
        if 0 <= idx < len(watched_list):
            watched_list[idx]["rating"] = score
            w_title = str(watched_list[idx].get("title", "Title"))
            save_data(data, commit_msg=f"rate: {w_title} ({score}/10)")
            await update_card_message(query, f"⭐ Updated <b>{html.escape(w_title)}</b> rating to <b>{score}/10</b>.")

    elif action == "seen":
        norm_title = str(title).strip().lower()
        data["watchlist"] = [
            wid for wid in data.get("watchlist", [])
            if wid != item_id
            and str(data.get("catalog_cache", {}).get(wid, {}).get("title", "")).strip().lower() != norm_title
        ]
        if not any(
            str(w.get("id", "")) == item_id or str(w.get("title", "")).strip().lower() == norm_title
            for w in data.get("watched", [])
        ):
            data["watched"].append({
                "id": item_id,
                "tmdb_id": info.get("tmdb_id") or (int(item_id) if item_id.isdigit() else None),
                "title": title,
                "type": info.get("type", "movie"),
                "rating": 0,
                "genres": info.get("genres", []),
            })
        save_data(data, commit_msg=f"watched: {title}")
        msg = f"✅ Marked <b>{safe_title}</b> as seen (unrated)."
        if query.message and query.message.photo:
            await update_card_message(query, caption=msg)
        else:
            await update_card_message(query, msg)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logging.exception("Exception while handling an update:", exc_info=context.error)


async def post_init(application) -> None:
    await application.bot.set_my_commands([
        BotCommand("recommend", "Get personalized movie & series picks"),
        BotCommand("upcoming", "See upcoming movie releases"),
        BotCommand("watched", "Browse all watched titles & ratings"),
        BotCommand("watchlist", "Browse your watchlist"),
        BotCommand("favorites", "View favorite actors & actresses"),
        BotCommand("find", "Check if a title is in your history or watchlist"),
        BotCommand("done", "Mark a watchlist title as watched"),
        BotCommand("search", "Search any movie or series on TMDb"),
        BotCommand("rate", "Log a rating: /rate Title 9"),
        BotCommand("addactor", "Add favorite actor/actress: /addactor Name"),
        BotCommand("removeactor", "Remove favorite actor/actress: /removeactor Name"),
        BotCommand("dedupe", "Find & remove duplicate titles"),
        BotCommand("export", "Download taste_profile.json and CSV backups"),
        BotCommand("export_growth", "Export & push JSON for Personal Growth"),
        BotCommand("sync_growth", "Force-push JSON to GitHub and show status"),
        BotCommand("help", "Show all commands"),
    ])


async def log_any_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        logger.info("Incoming text from %s: %r", update.effective_user.username, update.message.text)


WAITING_FIND_QUERY = 1
PENDING_FIND_TITLES: dict[str, str] = {}


def fetch_tmdb_poster_for_title(title: str, data: dict) -> str | None:
    if not TMDB_KEY or not title:
        return None
    for info in data.get("catalog_cache", {}).values():
        if str(info.get("title", "")).strip().lower() == title.strip().lower() and info.get("poster_url"):
            return info["poster_url"]
    res = requests.get(
        "https://api.themoviedb.org/3/search/multi",
        params={"api_key": TMDB_KEY, "query": title},
        timeout=8,
    ).json().get("results", [])
    hit = next((r for r in res if r.get("media_type") in ("movie", "tv") and r.get("poster_path")), None)
    return build_poster_url(hit["poster_path"]) if hit else None


def _norm_search_text(text: str) -> str:
    s = (text or "").lower().strip().replace("’", "'").replace("‘", "'").replace("`", "'")
    s = re.sub(r"[^\w\s']", " ", s)
    return " ".join(s.split())


def search_local_library(query_text: str, data: dict) -> tuple[str, InlineKeyboardMarkup | None, str | None]:
    q_norm = _norm_search_text(query_text)
    matches, buttons = [], []
    matched_title = None
    has_exact_match = False

    for idx, item in enumerate(data.get("watched", [])):
        title = str(item.get("title", ""))
        t_norm = _norm_search_text(title)
        if q_norm and q_norm in t_norm:
            if t_norm == q_norm:
                has_exact_match = True
            matched_title = matched_title or title
            rating = item.get("rating", 0)
            rating_str = f"{rating}/10" if rating else "Unrated (Seen)"
            matches.append(f"✅ <b>Watch History:</b> {html.escape(title)} — <b>{rating_str}</b>")
            buttons.append([InlineKeyboardButton(f"⭐ Rate / 🗑 Edit: {title[:26]}", callback_data=f"pickrate:{idx}")])

    for wid in data.get("watchlist", []):
        info = data.get("catalog_cache", {}).get(wid, {"title": wid})
        title = str(info.get("title", wid))
        t_norm = _norm_search_text(title)
        if q_norm and q_norm in t_norm:
            if t_norm == q_norm:
                has_exact_match = True
            matched_title = matched_title or title
            matches.append(f"📌 <b>Watchlist:</b> {html.escape(title)}")
            buttons.append([InlineKeyboardButton(f"✅ Watched & Rate: {title[:28]}", callback_data=f"done:{wid}")])

    if not has_exact_match and query_text.strip():
        token = uuid.uuid4().hex[:8]
        PENDING_FIND_TITLES[token] = query_text.strip()
        buttons.append([
            InlineKeyboardButton(f"➕ Watchlist: {query_text.strip()[:22]}", callback_data=f"findadd:wl:{token}"),
            InlineKeyboardButton(f"✅ Watched: {query_text.strip()[:22]}", callback_data=f"findadd:seen:{token}"),
        ])

    if not matches:
        msg = f"❌ No exact title (<b>{html.escape(query_text)}</b>) found. Add it now?"
        return msg, InlineKeyboardMarkup(buttons), None

    poster_url = fetch_tmdb_poster_for_title(matched_title, data) if matched_title else None
    markup = InlineKeyboardMarkup(buttons[:12]) if buttons else None
    return f"<b>Results for \"{html.escape(query_text)}\":</b>\n\n" + "\n".join(matches[:20]), markup, poster_url


async def send_find_response(update: Update, text: str, markup: InlineKeyboardMarkup | None, poster_url: str | None) -> None:
    if poster_url:
        try:
            await update.message.reply_photo(photo=poster_url, caption=text[:1024], parse_mode="HTML", reply_markup=markup)
            return
        except Exception:
            pass
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def find_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if context.args:
        data = load_data()
        text, markup, poster_url = search_local_library(" ".join(context.args).strip(), data)
        await send_find_response(update, text, markup, poster_url)
        return ConversationHandler.END
    await update.message.reply_text("🔍 Type the movie or series name:")
    return WAITING_FIND_QUERY


async def find_receive_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    data = load_data()
    text, markup, poster_url = search_local_library((update.message.text or "").strip(), data)
    await send_find_response(update, text, markup, poster_url)
    return ConversationHandler.END


async def find_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Search canceled.")
    return ConversationHandler.END


WAITING_ADDACTOR_NAME = 2


def search_tmdb_person_candidates(raw_name: str) -> list[dict]:
    cleaned = (raw_name or "").strip()
    if not cleaned or not TMDB_KEY:
        return []
    q_lower = cleaned.lower()
    resp = requests.get(
        "https://api.themoviedb.org/3/search/person",
        params={"api_key": TMDB_KEY, "query": cleaned, "include_adult": "false"},
        timeout=8,
    )
    resp.raise_for_status()
    candidates = []
    for p in resp.json().get("results") or []:
        pid, name = p.get("id"), (p.get("name") or "").strip()
        if not pid or not name:
            continue
        credits = [
            (c.get("title") or c.get("name") or "").strip()
            for c in (p.get("known_for") or [])[:2]
            if (c.get("title") or c.get("name"))
        ]
        exact_bonus = 100.0 if name.lower() == q_lower else (50.0 if q_lower in name.lower() else 0.0)
        candidates.append({
            "person_id": int(pid),
            "name": name,
            "department": (p.get("known_for_department") or "Film/TV").strip(),
            "known_for": ", ".join(credits) if credits else "No listed credits",
            "score": exact_bonus + float(p.get("popularity") or 0.0),
        })
    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates[:5]


def save_confirmed_actor_by_id(person_id: int, data: dict) -> tuple[str, int | None]:
    if not TMDB_KEY:
        return "Set TMDB_API_KEY to add actors by ID.", None
    person = requests.get(f"https://api.themoviedb.org/3/person/{person_id}", params={"api_key": TMDB_KEY}, timeout=8).json()
    official_name = (person.get("name") or "").strip()
    if not official_name:
        return "Could not load details for that person.", None
    actors = [str(a) for a in data.get("favorite_actors", []) if a]
    if any(a.lower() == official_name.lower() for a in actors):
        return f"🌟 <b>{html.escape(official_name)}</b> is already in /favorites.", person_id
    actors.append(official_name)
    data["favorite_actors"] = actors
    save_data(data, push_remote=False)
    return f"🌟 Added <b>{html.escape(official_name)}</b> to /favorites.", person_id


async def send_actor_disambiguation(update: Update, candidates: list[dict], raw_name: str) -> None:
    if not update.message:
        return
    if not candidates:
        await update.message.reply_text(f"No TMDb results for <b>{html.escape(raw_name)}</b>.", parse_mode="HTML")
        return
    lines = [f"🌟 <b>Did you mean one of these for \"{html.escape(raw_name)}\"?</b>\n"]
    buttons = []
    for idx, c in enumerate(candidates, start=1):
        lines.append(f"<b>{idx}. {html.escape(c['name'])}</b> <i>({html.escape(c['department'])})</i>\nKnown for: <i>{html.escape(c['known_for'])}</i>\n")
        buttons.append([InlineKeyboardButton(f"✅ Add {idx}. {c['name'][:30]}", callback_data=f"pickactor:{c['person_id']}")])
    await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons))


async def addactor_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not TMDB_KEY:
        await update.message.reply_text("Set TMDB_API_KEY to search and add actors.")
        return ConversationHandler.END
    if context.args:
        raw_name = " ".join(context.args).strip()
        await send_actor_disambiguation(update, search_tmdb_person_candidates(raw_name), raw_name)
        return ConversationHandler.END
    await update.message.reply_text("🌟 Type the actor or actress name:")
    return WAITING_ADDACTOR_NAME


async def addactor_receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw_name = (update.message.text or "").strip()
    await send_actor_disambiguation(update, search_tmdb_person_candidates(raw_name), raw_name)
    return ConversationHandler.END


async def sync_growth_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Force-push personal_growth_movies.json to GitHub and report exact status."""
    if not update.message:
        return
    data = load_data()
    pg_payload, result = await asyncio.to_thread(
        sync_personal_growth_json,
        data,
        True,
        "sync: manual /sync_growth from Movie Bot",
        True,
    )
    ok, detail = result or (False, "Unknown error")
    icon = "✅" if ok else "❌"
    await update.message.reply_text(
        f"{icon} <b>GitHub Sync:</b> {html.escape(detail)}\n"
        f"Titles in payload: <b>{len(pg_payload['movies'])}</b>",
        parse_mode="HTML",
    )


async def export_growth_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    data = load_data()
    pg_payload, result = await asyncio.to_thread(
        sync_personal_growth_json,
        data,
        True,
        "sync: update personal_growth_movies.json",
        True,
    )
    ok, detail = result or (False, "Not pushed")
    pg_bytes = io.BytesIO(json.dumps(pg_payload, indent=2, ensure_ascii=False).encode("utf-8"))
    pg_bytes.name = os.path.basename(PERSONAL_GROWTH_JSON)
    status_line = f"GitHub: {'✅ ' if ok else '⚠️ '}{detail}"
    await update.message.reply_document(
        document=pg_bytes,
        caption=f"🌱 Personal Growth JSON ({len(pg_payload['movies'])} titles) • {status_line}",
    )


async def export_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    data = load_data()
    watched, watchlist, cache = data.get("watched", []), data.get("watchlist", []), data.get("catalog_cache", {})

    json_bytes = io.BytesIO(json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))
    json_bytes.name = "taste_profile.json"
    await update.message.reply_document(document=json_bytes, caption=f"💾 Full backup ({len(watched)} watched, {len(watchlist)} watchlist).")

    pg_payload, result = await asyncio.to_thread(
        sync_personal_growth_json, data, True, "sync: update personal_growth_movies.json", True
    )
    ok, detail = result or (False, "Not pushed")
    pg_bytes = io.BytesIO(json.dumps(pg_payload, indent=2, ensure_ascii=False).encode("utf-8"))
    pg_bytes.name = os.path.basename(PERSONAL_GROWTH_JSON)
    await update.message.reply_document(
        document=pg_bytes,
        caption=f"🌱 Personal Growth JSON ({len(pg_payload['movies'])} titles) • {'✅ ' if ok else '⚠️ '}{detail}",
    )

    ratings_buf = io.StringIO()
    writer = csv.writer(ratings_buf)
    writer.writerow(["id", "title", "type", "rating", "genres"])
    for item in watched:
        g_val = item.get("genres", [])
        writer.writerow([item.get("id", ""), item.get("title", ""), item.get("type", "movie"), item.get("rating", 0), "|".join(map(str, g_val)) if isinstance(g_val, list) else str(g_val or "")])
    ratings_bytes = io.BytesIO(ratings_buf.getvalue().encode("utf-8"))
    ratings_bytes.name = "ratings.csv"
    await update.message.reply_document(document=ratings_bytes, caption="📊 Exported ratings.csv")

    wl_buf = io.StringIO()
    wl_writer = csv.writer(wl_buf)
    wl_writer.writerow(["id", "title", "type"])
    for wid in watchlist:
        info = cache.get(wid, {})
        wl_writer.writerow([wid, info.get("title", wid), info.get("type", "movie")])
    wl_bytes = io.BytesIO(wl_buf.getvalue().encode("utf-8"))
    wl_bytes.name = "watchlist.csv"
    await update.message.reply_document(document=wl_bytes, caption="📌 Exported watchlist.csv")


WAITING_SEARCH_QUERY = 3


def search_tmdb_candidates(query_text: str) -> list[dict]:
    if not TMDB_KEY or not query_text.strip():
        return []
    q_clean = query_text.strip()
    q_lower = q_clean.lower()
    q_tokens = [t for t in q_lower.split() if len(t) > 1]
    resp = requests.get(
        "https://api.themoviedb.org/3/search/multi",
        params={"api_key": TMDB_KEY, "query": q_clean, "include_adult": "false"},
        timeout=8,
    )
    resp.raise_for_status()
    candidates = []
    for r in resp.json().get("results") or []:
        media_type = r.get("media_type")
        if media_type not in ("movie", "tv") or not r.get("id"):
            continue
        title = (r.get("title") or r.get("name") or "Untitled").strip()
        orig_title = (r.get("original_title") or r.get("original_name") or "").strip()
        date_str = (r.get("release_date") or r.get("first_air_date") or "").strip()
        year = date_str[:4] if len(date_str) >= 4 else "TBA"
        vote_avg = r.get("vote_average")
        rating_label = f"{float(vote_avg):.1f}/10" if isinstance(vote_avg, (int, float)) and vote_avg > 0 else "N/A"
        token_hits = sum(1 for tok in q_tokens if tok in title.lower() or tok in orig_title.lower())
        exact_bonus = 100.0 if (q_lower in title.lower() or q_lower in orig_title.lower()) else 0.0
        pop = float(r.get("popularity") or 0.0)
        candidates.append({
            "tmdb_id": int(r["id"]),
            "media_type": "series" if media_type == "tv" else "movie",
            "kind_label": "Series" if media_type == "tv" else "Movie",
            "title": title,
            "year": year,
            "rating_label": rating_label,
            "overview": (r.get("overview") or "No description available.").strip(),
            "poster_url": build_poster_url(r.get("poster_path")),
            "popularity": pop,
            "score": exact_bonus + (token_hits * 25.0) + pop,
        })
    candidates.sort(key=lambda c: (0 if c["title"].strip().lower() == q_lower else 1, -c["popularity"]))
    return candidates[:5]


async def send_search_disambiguation(update: Update, candidates: list[dict], query_text: str) -> None:
    if not update.message:
        return
    if not candidates:
        await update.message.reply_text(f"No TMDb results for <b>{html.escape(query_text)}</b>.", parse_mode="HTML")
        return
    lines = [f"🔍 <b>Did you mean one of these for \"{html.escape(query_text)}\"?</b>\n"]
    buttons = []
    for idx, c in enumerate(candidates, start=1):
        short_concept = html.escape(c["overview"][:110].rstrip()) + ("..." if len(c["overview"]) > 110 else "")
        lines.append(f"<b>{idx}. {html.escape(c['title'])}</b> ({c['kind_label']}, {c['year']}) — ⭐ {c['rating_label']}\n<i>{short_concept}</i>\n")
        buttons.append([InlineKeyboardButton(f"{idx}. {c['title'][:32]} ({c['year']})", callback_data=f"picksearch:{c['media_type']}:{c['tmdb_id']}")])
    await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons))


async def search_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not TMDB_KEY:
        await update.message.reply_text("Set TMDB_API_KEY to use live /search.")
        return ConversationHandler.END
    if context.args:
        q = " ".join(context.args).strip()
        await send_search_disambiguation(update, search_tmdb_candidates(q), q)
        return ConversationHandler.END
    await update.message.reply_text("🔍 Type a movie or series name:")
    return WAITING_SEARCH_QUERY


async def search_receive_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = (update.message.text or "").strip()
    await send_search_disambiguation(update, search_tmdb_candidates(q), q)
    return ConversationHandler.END


def build_hall_of_fame_text(data: dict) -> str:
    tens = [w for w in data.get("watched", []) if w.get("rating") == 10]
    if not tens:
        return "🏆 You don't have any <b>10/10</b> rated titles yet."
    lines = [f"<b>🏆 10/10 Hall of Fame ({len(tens)} titles):</b>\n"]
    for idx, item in enumerate(tens, start=1):
        kind = "Series" if item.get("type") == "series" else "Movie"
        lines.append(f"{idx}. <b>{html.escape(str(item.get('title', 'Untitled')))}</b> <i>({kind})</i>")
    out = "\n".join(lines)
    return out[:3890] + "\n..." if len(out) > 3900 else out


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = load_data()
    watched = data.get("watched", [])
    if not watched:
        await update.message.reply_text("Your watch history is empty.")
        return
    movies_count = sum(1 for w in watched if w.get("type") != "series")
    series_count = len(watched) - movies_count
    rated_items = [w for w in watched if isinstance(w.get("rating"), (int, float)) and w["rating"] > 0]
    avg_rating = sum(w["rating"] for w in rated_items) / len(rated_items) if rated_items else 0.0
    tens = sum(1 for w in rated_items if w["rating"] == 10)
    await update.message.reply_text(
        f"<b>📊 Watch Stats:</b>\n• Watched: {len(watched)} ({movies_count} Movies, {series_count} Series)\n• Avg: ⭐ <b>{avg_rating:.2f}/10</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"🏆 10/10 Hall of Fame ({tens})", callback_data="halloffame:0")]]),
    )


def fetch_trailer_and_providers(media_type: str, tmdb_id: int, region: str = WATCH_REGION) -> str:
    if not TMDB_KEY:
        return "Set TMDB_API_KEY to check trailers and streaming options."
    endpoint = "tv" if media_type == "series" else "movie"
    videos = requests.get(f"https://api.themoviedb.org/3/{endpoint}/{tmdb_id}/videos", params={"api_key": TMDB_KEY, "language": "en-US"}, timeout=8).json().get("results", [])
    trailer_url = next((f"https://www.youtube.com/watch?v={v['key']}" for v in videos if v.get("site") == "YouTube" and v.get("key")), "")
    providers = requests.get(f"https://api.themoviedb.org/3/{endpoint}/{tmdb_id}/watch/providers", params={"api_key": TMDB_KEY}, timeout=8).json().get("results", {})
    region_info = providers.get(region) or providers.get("US") or {}
    flatrate = [p.get("provider_name") for p in region_info.get("flatrate", []) if p.get("provider_name")]
    lines = [f"<b>🎬 Trailer &amp; Streaming ({region}):</b>\n"]
    lines.append(f"🎞 <b>Trailer:</b> <a href=\"{html.escape(trailer_url)}\">Watch on YouTube</a>" if trailer_url else "🎞 <b>Trailer:</b> None found.")
    lines.append(f"📺 <b>Stream:</b> {html.escape(', '.join(flatrate[:6]))}" if flatrate else f"📺 <b>Stream:</b> None listed for {region}.")
    return "\n".join(lines)


async def import_backup_doc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.document:
        return
    doc = update.message.document
    if not (doc.file_name or "").endswith(".json"):
        return
    tg_file = await doc.get_file()
    raw_bytes = await tg_file.download_as_bytearray()
    parsed = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(parsed, dict) or "watched" not in parsed or "watchlist" not in parsed:
        await update.message.reply_text("Invalid taste_profile.json format.")
        return
    save_data(parsed, push_remote=True, commit_msg="sync: restore backup JSON")
    await update.message.reply_text("✅ Restored backup and queued GitHub sync.")


def _item_dedup_key(item: dict | str, cache: dict | None = None) -> str:
    if isinstance(item, str):
        resolved = (cache or {}).get(item)
        item = resolved if isinstance(resolved, dict) else {"id": item}
    if item.get("imdb_id"):
        return f"imdb:{str(item['imdb_id']).strip().lower()}"
    if item.get("tmdb_id"):
        return f"tmdb:{item['tmdb_id']}:{item.get('type', 'movie')}"
    return f"title:{str(item.get('title') or item.get('id') or '').strip().lower()}:{item.get('type', 'movie')}"


async def dedupe_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = load_data()
    watched, watchlist, cache = data.get("watched", []), data.get("watchlist", []), data.get("catalog_cache", {})
    seen_watched: dict[str, dict] = {}
    removed_w = 0
    for item in watched:
        if not isinstance(item, dict):
            continue
        key = _item_dedup_key(item, cache)
        if key not in seen_watched:
            seen_watched[key] = item
        else:
            removed_w += 1
    seen_wl, kept_wl, removed_wl = set(), [], 0
    for wid in watchlist:
        key = _item_dedup_key(cache.get(str(wid), str(wid)), cache)
        if key in seen_watched or key in seen_wl:
            removed_wl += 1
        else:
            seen_wl.add(key)
            kept_wl.append(str(wid))
    if not removed_w and not removed_wl:
        await update.message.reply_text("✨ No duplicates found.")
        return
    data["watched"] = list(seen_watched.values())
    data["watchlist"] = kept_wl
    save_data(data, commit_msg="sync: dedupe movies")
    await update.message.reply_text(f"🧹 Removed {removed_w} watched and {removed_wl} watchlist duplicates.")


def main() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN environment variable first.")

    gh_tok, gh_repo, gh_branch, gh_path = get_github_sync_config()
    logger.info(
        "GitHub sync config: repo=%r branch=%r path=%r token_set=%s",
        gh_repo,
        gh_branch,
        gh_path,
        bool(gh_tok),
    )

    data = load_data()
    import_imdb_csvs(data)
    sync_personal_growth_json(data, push_remote=True, commit_msg="sync: startup personal_growth_movies.json", blocking=True)

    app = ApplicationBuilder().token(token).post_init(post_init).build()

    for conv in (
        ConversationHandler(
            entry_points=[CommandHandler("search", search_entry)],
            states={WAITING_SEARCH_QUERY: [MessageHandler(filters.TEXT & ~filters.COMMAND, search_receive_query)]},
            fallbacks=[CommandHandler("cancel", find_cancel)],
            allow_reentry=True,
        ),
        ConversationHandler(
            entry_points=[CommandHandler("find", find_entry)],
            states={WAITING_FIND_QUERY: [MessageHandler(filters.TEXT & ~filters.COMMAND, find_receive_title)]},
            fallbacks=[CommandHandler("cancel", find_cancel)],
            allow_reentry=True,
        ),
        ConversationHandler(
            entry_points=[CommandHandler("addactor", addactor_entry)],
            states={WAITING_ADDACTOR_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, addactor_receive_name)]},
            fallbacks=[CommandHandler("cancel", find_cancel)],
            allow_reentry=True,
        ),
    ):
        app.add_handler(conv)

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("watched", watched_cmd))
    app.add_handler(CommandHandler("rating", watched_cmd))
    app.add_handler(CommandHandler("watchlist", watchlist_cmd))
    app.add_handler(CommandHandler("favorites", favorites_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("recommend", recommend_cmd))
    app.add_handler(CommandHandler("upcoming", upcoming_cmd))
    app.add_handler(CommandHandler("done", done_cmd))
    app.add_handler(CommandHandler("dedupe", dedupe_command))
    app.add_handler(CommandHandler("rate", rate_cmd))
    app.add_handler(CommandHandler("search", search_cmd))
    app.add_handler(CommandHandler("removeactor", removeactor_cmd))
    app.add_handler(CommandHandler("export", export_cmd))
    app.add_handler(CommandHandler("export_growth", export_growth_cmd))
    app.add_handler(CommandHandler("sync_growth", sync_growth_cmd))
    app.add_handler(
        CallbackQueryHandler(
            handle_card_button,
            pattern="^(wl|ign|seen|done|rate|pickrate|setrate|delwatched|findadd|actorfilms|actorbyname|favback|halloffame|mediaextra|picksearch|pickactor|page):",
        )
    )
    app.add_handler(MessageHandler(filters.Document.FileExtension("json"), import_backup_doc))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, log_any_message))
    app.add_error_handler(error_handler)

    logger.info("Bot is connected and listening for Telegram commands...")
    app.run_polling()


if __name__ == "__main__":
    main()
