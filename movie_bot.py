import base64
import csv
import html
import io
import json
import logging
import os
import re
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

GITHUB_SYNC_TOKEN = os.environ.get("GITHUB_SYNC_TOKEN", "").strip()
GITHUB_SYNC_REPO = os.environ.get("GITHUB_SYNC_REPO", "").strip()
GITHUB_SYNC_BRANCH = os.environ.get("GITHUB_SYNC_BRANCH", "main").strip()
GITHUB_MOVIES_SYNC_PATH = os.environ.get(
    "GITHUB_MOVIES_SYNC_PATH", "personal_growth_movies.json"
).strip().lstrip("/")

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


def push_json_to_github(
    payload: dict,
    file_path: str,
    commit_msg: str,
    token: str = GITHUB_SYNC_TOKEN,
    repo: str = GITHUB_SYNC_REPO,
    branch: str = GITHUB_SYNC_BRANCH,
) -> bool:
    """Publishes a JSON payload to GitHub via Contents API if changed."""
    clean_path = (file_path or "").strip().lstrip("/")
    if not (token and repo and clean_path):
        return False

    url = f"https://api.github.com/repos/{repo}/contents/{clean_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "PersonalGrowthBotSync/1.0",
    }

    content_str = json.dumps(payload, indent=2, ensure_ascii=False)
    b64_content = base64.b64encode(content_str.encode("utf-8")).decode("ascii")

    try:
        get_resp = requests.get(url, headers=headers, params={"ref": branch}, timeout=12)
        sha = None
        if get_resp.status_code == 200:
            existing = get_resp.json()
            sha = existing.get("sha")
            existing_b64 = (existing.get("content") or "").replace("\n", "")
            if existing_b64 == b64_content:
                return True
        elif get_resp.status_code not in (404,):
            logger.warning("[GitHub Sync] GET %s: %s %s", clean_path, get_resp.status_code, get_resp.text[:200])

        body = {
            "message": commit_msg,
            "content": b64_content,
            "branch": branch,
        }
        if sha:
            body["sha"] = sha

        put_resp = requests.put(url, headers=headers, json=body, timeout=15)
        if put_resp.status_code in (200, 201):
            logger.info("[GitHub Sync OK] %s:%s/%s", repo, branch, clean_path)
            return True

        logger.error("[GitHub Sync Error] PUT %s: %s %s", clean_path, put_resp.status_code, put_resp.text[:200])
        return False
    except Exception as exc:
        logger.error("[GitHub Sync Exception] %s: %s", clean_path, exc)
        return False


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


def sync_personal_growth_json(data: dict, push_remote: bool = True) -> dict:
    """Write personal_growth_movies.json without altering taste_profile.json."""
    payload = build_personal_growth_payload(data)
    with open(PERSONAL_GROWTH_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    if push_remote:
        push_json_to_github(
            payload=payload,
            file_path=GITHUB_MOVIES_SYNC_PATH,
            commit_msg="sync: update personal_growth_movies.json",
        )
    return payload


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


def save_data(data: dict, push_remote: bool = True) -> None:
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    sync_personal_growth_json(data, push_remote=push_remote)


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
    """Fetch combined movie and TV genre ID -> name mapping from TMDb."""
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
    """Resolve a title on TMDb to get official name, type, genres, and IMDb ID."""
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

    media_kind = hit["media_type"]  # "movie" or "tv"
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
    """Convert an IMDb tt-ID into a TMDb numeric ID (cached)."""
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
    """Import ratings.csv (as watched + ratings), watchlist.csv, and people.csv."""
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

    save_data(data, push_remote=False)


def get_external_ratings(imdb_id: str) -> str:
    """Fetch IMDb and Rotten Tomatoes ratings from OMDb."""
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
    """Find next unwatched/un-watchlisted sequels in any collection the user started."""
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
    """Suggest unseen/un-watchlisted movies/series starring favorite actors/actresses."""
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
    """Recommend critically acclaimed movies from your highest-rated genres."""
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
    print(f"Received /start from {update.effective_user.username}")
    await update.message.reply_text(
        "🎬 <b>Parsa IMDb Bot is online!</b>\n\n"
        "Tap any command below or use the keyboard buttons:\n"
        "• /watched — All watched titles &amp; ratings\n"
        "• /watchlist — Your saved watchlist\n"
        "• /favorites — Favorite actors &amp; actresses\n"
        "• /recommend — Personalized recommendations\n"
        "• /upcoming — Upcoming releases\n"
        "• /done — Mark a watchlist item as watched\n"
        "• /export_growth — Export clean JSON for Personal Growth\n"
        "• /help — Command guide &amp; examples",
        parse_mode="HTML",
        reply_markup=MAIN_MENU_KEYBOARD,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    print("Received /help")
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
        "• /search &lt;Title&gt; — Check library or add to watchlist (e.g. /search Severance)\n"
        "• /rate &lt;Title&gt; &lt;1-10&gt; — Log a rating (e.g. /rate Dune: Part Two 9)\n"
        "• /addactor &lt;Name&gt; — Add a favorite actor/actress (e.g. /addactor Florence Pugh)\n"
        "• /removeactor &lt;Name&gt; — Remove a favorite actor/actress (e.g. /removeactor Florence Pugh)\n"
        "• /export — Download full backup JSON and CSVs\n"
        "• /export_growth — Export clean JSON for your Personal Growth site"
    )
    await update.message.reply_text(help_text, parse_mode="HTML", reply_markup=MAIN_MENU_KEYBOARD)


async def watched_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    print("Received /watched or /rating")
    data = load_data()
    text, markup = render_watched_page(data, page=0)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def watchlist_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    print("Received /watchlist")
    data = load_data()
    text, markup = render_watchlist_page(data, page=0)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


def build_actor_filmography_html(person_id: int, data: dict) -> str:
    """Fetch a person's TMDb combined credits and format movies and series (seen & unseen) in HTML."""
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
        pop = float(item.get("popularity") or 0.0)
        votes = int(item.get("vote_count") or 0)
        return (pop, votes)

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
            status_badge = " ✅" if known else ""
            lines.append(f"• {html.escape(m_title)}{html.escape(yr_str)}{status_badge}")

    if series:
        lines.append("\n<b>Series:</b>")
        for s in series[:8]:
            s_title = str(s.get("name") or s.get("title") or "Untitled").strip()
            yr = (s.get("first_air_date") or "")[:4]
            yr_str = f" ({yr})" if yr else ""
            known = is_already_known(str(s.get("id", "")), s_title, data)
            status_badge = " ✅" if known else ""
            lines.append(f"• {html.escape(s_title)}{html.escape(yr_str)}{status_badge}")

    if len(lines) == 1:
        lines.append("No movies or series found for this person.")

    output = "\n".join(lines)
    if len(output) > 3900:
        output = output[:3890] + "\n..."
    return output


async def favorites_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    print("Received /favorites")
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
    print("Received /recommend")
    data = load_data()
    if not TMDB_KEY:
        await update.message.reply_text("TMDB_API_KEY is not set. Set TMDB_API_KEY to use /recommend.")
        return

    await update.message.reply_text("Scanning your collections, favorite actors, and top genres...")
    print("Step 1/3: Checking collections...")
    col_picks = get_collection_next_picks(data, limit=2)
    print("Step 2/3: Checking favorite actors...")
    actor_picks = get_actor_picks(data, limit=2)
    print("Step 3/3: Checking top genres...")
    genre_picks = get_top_genre_picks(data, limit=2)

    recs = col_picks + actor_picks + genre_picks
    print(f"Finished /recommend scan with {len(recs)} picks.")
    if not recs:
        await update.message.reply_text("No new recommendations found.")
        return
    await send_recommendation_cards(update, recs, data)


def resolve_tv_tmdb_id(item: dict, data: dict) -> int | None:
    """Resolve a watched TV series entry to a TMDb numeric ID and cache it."""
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
    print("Received /upcoming")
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
        genre_scores: dict[str, list[int]] = defaultdict(list)
        for w in data.get("watched", []):
            if w.get("rating", 0) > 0:
                for g in w.get("genres", []):
                    genre_scores[g].append(w["rating"])

        top_genres = [
            g for g, _ in sorted(
                genre_scores.items(),
                key=lambda kv: sum(kv[1]) / len(kv[1]),
                reverse=True,
            )[:2]
        ]

        if top_genres:
            tmdb_genres = requests.get(
                "https://api.themoviedb.org/3/genre/movie/list",
                params={"api_key": TMDB_KEY},
                timeout=8,
            ).json().get("genres", [])
            name_to_id = {g["name"].lower(): g["id"] for g in tmdb_genres}

            for genre_name in top_genres:
                if len(items) >= 6:
                    break
                gid = name_to_id.get(genre_name.lower())
                if not gid:
                    continue
                genre_movies = requests.get(
                    "https://api.themoviedb.org/3/discover/movie",
                    params={
                        "api_key": TMDB_KEY,
                        "with_genres": gid,
                        "primary_release_date.gte": today_str,
                        "sort_by": "popularity.desc",
                    },
                    timeout=8,
                ).json().get("results", [])

                for m in genre_movies:
                    if try_add_upcoming_movie(m, f"Top Genre: {genre_name}") and len(items) >= 6:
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
        buttons.append([
            InlineKeyboardButton(f"✅ {title[:42]}", callback_data=f"done:{wid}")
        ])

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
    print("Received /done")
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
                save_data(data)
                await update.message.reply_text(
                    f"🎬 Moved <b>{html.escape(title)}</b> to watched.\nTap a rating (1–10):",
                    parse_mode="HTML",
                    reply_markup=build_rating_keyboard(wid),
                )
                return
        await update.message.reply_text(f"Could not find \"{html.escape(' '.join(context.args))}\" in your watchlist.")
        return

    text, markup = render_done_page(data, page=0)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def rate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log or update a movie/series rating: /rate <Title> <1-10>"""
    print("Received /rate")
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

    if meta:
        entry = {
            "id": meta["id"],
            "tmdb_id": meta["tmdb_id"],
            "title": meta["title"],
            "type": meta["type"],
            "rating": score,
            "genres": meta["genres"],
        }
    else:
        entry = {
            "id": f"manual_{raw_title.lower().replace(' ', '_')}",
            "tmdb_id": None,
            "title": raw_title,
            "type": "movie",
            "rating": score,
            "genres": [],
        }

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
        and data.get("catalog_cache", {}).get(wid, {}).get("title", "").lower()
        != entry["title"].lower()
    ]

    save_data(data)
    safe_title = html.escape(entry["title"])
    genre_note = f" ({html.escape(', '.join(entry['genres']))})" if entry["genres"] else ""
    await update.message.reply_text(
        f"⭐ {action_verb} <b>{safe_title}</b>{genre_note} — <b>{score}/10</b>.\n"
        f"Removed from watchlist if present.",
        parse_mode="HTML",
    )


async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Search your watched/watchlist history and TMDb: /search <title>"""
    print("Received /search")
    query_text = " ".join(context.args).strip()
    if not query_text:
        await update.message.reply_text(
            "Usage: /search &lt;title&gt;\nExample: /search Severance",
            parse_mode="HTML",
        )
        return

    data = load_data()
    q_lower = query_text.lower()

    local_lines = []
    for item in data["watched"]:
        if q_lower in item.get("title", "").lower():
            local_lines.append(
                f"✅ <b>Watched:</b> {html.escape(item['title'])} ({html.escape(item.get('type', 'movie'))}) — <b>{item.get('rating', 0)}/10</b>"
            )

    for wid in data.get("watchlist", []):
        info = data.get("catalog_cache", {}).get(wid, {"title": wid})
        if q_lower in str(info.get("title", "")).lower():
            local_lines.append(f"📌 <b>In Watchlist:</b> {html.escape(str(info['title']))}")

    if local_lines:
        await update.message.reply_text(
            "<b>In Your Library:</b>\n" + "\n".join(local_lines[:10]),
            parse_mode="HTML",
        )

    if not TMDB_KEY:
        if not local_lines:
            await update.message.reply_text("No local matches found (set TMDB_API_KEY to search online).")
        return

    res = requests.get(
        "https://api.themoviedb.org/3/search/multi",
        params={"api_key": TMDB_KEY, "query": query_text},
        timeout=8,
    ).json().get("results", [])

    hits = [r for r in res if r.get("media_type") in ("movie", "tv")][:3]
    if not hits and not local_lines:
        await update.message.reply_text(f"No results found for <b>{html.escape(query_text)}</b>.", parse_mode="HTML")
        return

    seen_titles = {w["title"].lower() for w in data["watched"]}
    wl_set = set(data["watchlist"])

    for h in hits:
        media_kind = h["media_type"]
        tmdb_id = str(h["id"])
        title = h.get("title") or h.get("name") or query_text
        date_str = h.get("release_date") or h.get("first_air_date") or ""
        year = f" ({date_str[:4]})" if len(date_str) >= 4 else ""
        label_type = "Series" if media_kind == "tv" else "Movie"

        ext = requests.get(
            f"https://api.themoviedb.org/3/{media_kind}/{tmdb_id}/external_ids",
            params={"api_key": TMDB_KEY},
            timeout=8,
        ).json()
        imdb_id = ext.get("imdb_id", "")
        scores = get_external_ratings(imdb_id) if imdb_id else ""
        score_line = f"\n⭐ {html.escape(scores)}" if scores else ""

        item_id = imdb_id or tmdb_id
        data["catalog_cache"][item_id] = {
            "id": item_id,
            "title": title,
            "type": "series" if media_kind == "tv" else "movie",
            "genres": [],
            "reason": f"{label_type}{year}",
            "overview": h.get("overview", ""),
        }

        already_saved = title.lower() in seen_titles or item_id in wl_set or tmdb_id in wl_set
        markup = None if already_saved else build_action_keyboard(item_id)
        status_note = "\n<i>(Already in your watched list or watchlist)</i>" if already_saved else ""

        text = (
            f"<b>{html.escape(title)}</b>{html.escape(year)} [{label_type}]{score_line}\n\n"
            f"{html.escape(h.get('overview', 'No description available.')[:220])}...{status_note}"
        )
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)

    save_data(data, push_remote=False)


async def removeactor_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove a favorite actor or actress: /removeactor <Name>"""
    print("Received /removeactor")
    target = " ".join(context.args).strip()
    if not target:
        await update.message.reply_text(
            "Usage: /removeactor &lt;Name&gt;\nExample: /removeactor Florence Pugh",
            parse_mode="HTML",
        )
        return

    data = load_data()
    matched = next(
        (a for a in data["favorite_actors"] if a.lower() == target.lower()),
        None,
    )
    if not matched:
        await update.message.reply_text(
            f"<b>{html.escape(target)}</b> was not found in your /favorites list.",
            parse_mode="HTML",
        )
        return

    data["favorite_actors"] = [a for a in data["favorite_actors"] if a != matched]
    save_data(data, push_remote=False)
    await update.message.reply_text(
        f"🗑️ Removed <b>{html.escape(matched)}</b> from your /favorites.",
        parse_mode="HTML",
    )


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
    """Edit a callback card message safely whether it has photo media or text."""
    msg = query.message
    if not msg:
        return

    content = caption if caption is not None else (text or "")

    try:
        if getattr(msg, "photo", None):
            await msg.edit_caption(
                caption=content[:1024],
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            )
        else:
            await msg.edit_text(
                text=content,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
    except BadRequest as exc:
        err_msg = str(exc).lower()
        if "message is not modified" in err_msg:
            return
        if "can't parse entities" in err_msg and parse_mode is not None:
            if getattr(msg, "photo", None):
                await msg.edit_caption(
                    caption=content[:1024],
                    parse_mode=None,
                    reply_markup=reply_markup,
                )
            else:
                await msg.edit_text(
                    text=content,
                    parse_mode=None,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
        else:
            raise


def find_existing_status(
    data: dict,
    tmdb_id: int | None,
    imdb_id: str | None,
    title: str = "",
) -> tuple[str | None, int | None, int | None, str | None]:
    """Return (status, rating, watched_index, watchlist_id) if title is already saved."""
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
        if isinstance(wid, dict):
            info = wid
            wid_str = str(wid.get("id") or "")
        else:
            wid_str = str(wid)
            info = cache.get(wid_str, {"title": wid_str})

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

    action = parts[0] if len(parts) > 0 else ""
    item_id = parts[1] if len(parts) > 1 else ""
    data = load_data()
    info = data.get("catalog_cache", {}).get(item_id, {"title": item_id, "type": "movie", "genres": []})
    title = info.get("title", item_id)
    safe_title = html.escape(str(title))

    if action == "wl":
        norm_title = str(title).strip().lower()
        already_in_wl = item_id in data["watchlist"] or any(
            str(data.get("catalog_cache", {}).get(wid, {}).get("title", "")).strip().lower()
            == norm_title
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
        save_data(data)
        await update_card_message(query, f"✅ Added <b>{safe_title}</b> to your /watchlist.")

    elif action == "ign":
        if item_id not in data["ignored"]:
            data["ignored"].append(item_id)
        save_data(data, push_remote=False)
        await update_card_message(query, f"🚫 Hidden <b>{safe_title}</b> — won't be suggested again.", parse_mode="HTML")

    elif action == "delwatched":
        idx_str = parts[1] if len(parts) > 1 else ""
        if not idx_str.isdigit():
            await update_card_message(
                query,
                caption="⚠️ Invalid item reference. Please run /find again.",
                reply_markup=None,
                parse_mode="HTML",
            )
            return

        idx = int(idx_str)
        watched_list = data.get("watched", [])
        if 0 <= idx < len(watched_list):
            removed = watched_list.pop(idx)
            r_title = html.escape(str(removed.get("title", "Title")))
            save_data(data)
            logger.info("Removed watched item at index %s: %s", idx, r_title)
            await update_card_message(
                query,
                caption=f"🗑 Removed <b>{r_title}</b> from your Watched list.",
                reply_markup=None,
                parse_mode="HTML",
            )
        else:
            await update_card_message(
                query,
                caption="⚠️ That item is no longer in your Watched list.",
                reply_markup=None,
                parse_mode="HTML",
            )

    elif action == "mediaextra" and len(parts) == 3 and parts[2].isdigit():
        m_kind = parts[1]
        tmdb_num = int(parts[2])
        details_html = fetch_trailer_and_providers(m_kind, tmdb_num)
        if query.message:
            await query.message.reply_text(
                details_html,
                parse_mode="HTML",
                disable_web_page_preview=False,
            )

    elif action == "halloffame":
        await update_card_message(query, build_hall_of_fame_text(data))

    elif action == "pickactor" and item_id.isdigit():
        person_id = int(item_id)
        reply_html, saved_id = save_confirmed_actor_by_id(person_id, data)
        markup = (
            InlineKeyboardMarkup([
                [InlineKeyboardButton("🎬 Movies & Series", callback_data=f"actorfilms:{saved_id}")]
            ])
            if saved_id
            else None
        )
        await update_card_message(query, reply_html, reply_markup=markup)

    elif action == "picksearch" and len(parts) == 3 and parts[2].isdigit():
        if not TMDB_KEY:
            await update_card_message(query, "Set TMDB_API_KEY to view title details.")
            return

        m_kind = parts[1]  # "movie" or "series"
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
        rating_label = (
            f"{float(vote_avg):.1f}/10"
            if isinstance(vote_avg, (int, float)) and vote_avg > 0
            else "N/A"
        )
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

        safe_title = html.escape(title)
        genre_line = f" • {html.escape(', '.join(genres[:3]))}" if genres else ""
        imdb_id = (details.get("imdb_id") or "").strip() or None
        status, existing_rating, watched_idx, existing_wid = find_existing_status(
            data, tmdb_num, imdb_id, title
        )

        caption = (
            f"<b>{safe_title}</b> ({year})\n"
            f"<i>{kind_label}{genre_line} • TMDb ⭐ {rating_label}</i>\n\n"
            f"{html.escape(overview[:600])}"
        )

        if status == "watched":
            rating_txt = f" ({existing_rating}/10)" if existing_rating else " (Unrated)"
            caption += f"\n\n✅ <b>Already in your Watched list{rating_txt}</b>"
            first_row = [
                InlineKeyboardButton("⭐ Update Rating", callback_data=f"pickrate:{watched_idx}"),
            ]
        elif status == "watchlist":
            caption += "\n\n📌 <b>Already in your Watchlist</b>"
            target_wid = existing_wid or cid
            first_row = [
                InlineKeyboardButton("✅ Watched & Rate", callback_data=f"done:{target_wid}"),
            ]
        else:
            first_row = [
                InlineKeyboardButton("➕ Watchlist", callback_data=f"wl:{cid}"),
                InlineKeyboardButton("✅ Watched & Rate", callback_data=f"done:{cid}"),
            ]

        card_kb = InlineKeyboardMarkup([
            first_row,
            [
                InlineKeyboardButton(
                    "🎞 Trailer & Stream",
                    callback_data=f"mediaextra:{m_kind}:{tmdb_num}",
                )
            ],
        ])

        await update_card_message(query, f"✅ Selected <b>{safe_title}</b> ({year}):")
        if query.message:
            if poster_url:
                try:
                    await query.message.reply_photo(
                        photo=poster_url,
                        caption=caption[:1024],
                        parse_mode="HTML",
                        reply_markup=card_kb,
                    )
                    return
                except Exception:
                    pass
            await query.message.reply_text(
                caption,
                parse_mode="HTML",
                reply_markup=card_kb,
            )

    elif action == "dedupe":
        watched = data.get("watched", [])
        watchlist = data.get("watchlist", [])
        seen_watched: dict[str, dict] = {}
        removed_w = 0
        for item in watched:
            key = _item_dedup_key(item)
            if key not in seen_watched:
                seen_watched[key] = item
            else:
                if seen_watched[key].get("rating") is None and item.get("rating") is not None:
                    seen_watched[key] = item
                removed_w += 1

        seen_wl: list[str] = []
        removed_wl = 0
        cache = data.get("catalog_cache", {})
        for wid in watchlist:
            info = cache.get(str(wid), {"title": str(wid)})
            key = _item_dedup_key(info if isinstance(info, dict) else {"title": str(wid)})
            if key in seen_watched or key in seen_wl:
                removed_wl += 1
            else:
                seen_wl.append(wid)

        if not removed_w and not removed_wl:
            await update_card_message(query, "✨ No duplicates found in your Watched or Watchlist.")
        else:
            data["watched"] = list(seen_watched.values())
            data["watchlist"] = seen_wl
            save_data(data)
            await update_card_message(
                query,
                f"🧹 Cleaned <b>{removed_w}</b> duplicate(s) from Watched and <b>{removed_wl}</b> from Watchlist.",
            )

    elif action == "findadd" and len(parts) == 3:
        mode = parts[1]
        token = parts[2]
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
            save_data(data)
            done_msg = f"📌 Added <b>{safe_final}</b> to your /watchlist."
            if query.message and query.message.photo:
                await update_card_message(query, caption=done_msg, parse_mode="HTML")
            else:
                await update_card_message(query, done_msg, parse_mode="HTML")

        elif mode == "seen":
            data["watchlist"] = [
                wid for wid in data["watchlist"]
                if wid != item_key
                and str(data.get("catalog_cache", {}).get(wid, {}).get("title", "")).strip().lower() != final_title.lower()
            ]
            already_watched = any(
                w["id"] == item_key or str(w.get("title", "")).strip().lower() == final_title.lower()
                for w in data["watched"]
            )
            if not already_watched:
                data["watched"].append({
                    "id": item_key,
                    "tmdb_id": tmdb_num_id,
                    "title": final_title,
                    "type": media_type,
                    "rating": 0,
                    "genres": genres,
                })
            save_data(data)
            seen_msg = f"✅ Added <b>{safe_final}</b> to your watch history.\nTap a rating (1–10) or leave unrated:"
            if query.message and query.message.photo:
                await update_card_message(
                    query,
                    caption=seen_msg,
                    parse_mode="HTML",
                    reply_markup=build_rating_keyboard(item_key),
                )
            else:
                await update_card_message(
                    query,
                    seen_msg,
                    parse_mode="HTML",
                    reply_markup=build_rating_keyboard(item_key),
                )

    elif action == "actorfilms" and item_id.isdigit():
        if not TMDB_KEY:
            await update_card_message(query, "Set TMDB_API_KEY to view actor filmographies.")
            return
        await update_card_message(query, build_actor_filmography_html(int(item_id), data))

    elif action == "actorbyname" and item_id.isdigit():
        if not TMDB_KEY:
            await update_card_message(query, "Set TMDB_API_KEY to view actor filmographies.")
            return
        idx = int(item_id)
        actors = [str(a).strip() for a in data.get("favorite_actors", []) if str(a).strip()]
        if not (0 <= idx < len(actors)):
            await update_card_message(query, "Could not find that person in your favorites.")
            return

        actor_name = actors[idx]
        res = requests.get(
            "https://api.themoviedb.org/3/search/person",
            params={"api_key": TMDB_KEY, "query": actor_name},
            timeout=8,
        ).json().get("results", [])

        if not res:
            await update_card_message(
                query,
                f"No TMDb filmography found for <b>{html.escape(actor_name)}</b>.",
            )
            return

        person_id = int(res[0]["id"])
        back_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅️ Back to Favorites", callback_data="favback:0")]
        ])
        await update_card_message(
            query,
            build_actor_filmography_html(person_id, data),
            reply_markup=back_kb,
        )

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
        lines.append("\n<i>Tap a name below to view their top movies &amp; series:</i>")
        await update_card_message(
            query,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
        )

    elif action == "done":
        data["watchlist"] = [wid for wid in data["watchlist"] if wid != item_id]
        already_watched = any(
            w["id"] == item_id or w["title"].lower() == str(title).lower() for w in data["watched"]
        )
        if not already_watched:
            data["watched"].append({
                "id": item_id,
                "tmdb_id": int(item_id) if item_id.isdigit() else None,
                "title": title,
                "type": info.get("type", "movie"),
                "rating": 0,
                "genres": info.get("genres", []),
            })
        save_data(data)
        await update_card_message(
            query,
            f"🎬 Moved <b>{safe_title}</b> to watched and removed from watchlist.\nTap a rating (1–10):",
            parse_mode="HTML",
            reply_markup=build_rating_keyboard(item_id),
        )

    elif action == "rate" and len(parts) == 3 and parts[2].isdigit():
        score = int(parts[2])
        for w in data["watched"]:
            if w["id"] == item_id or w["title"].lower() == str(title).lower():
                w["rating"] = score
                break
        save_data(data)
        await update_card_message(query, f"⭐ Saved <b>{safe_title}</b> rating: <b>{score}/10</b>.", parse_mode="HTML")

    elif action == "page" and len(parts) == 3 and parts[2].lstrip("-").isdigit():
        list_kind = parts[1]
        page_num = int(parts[2])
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
                parse_mode="HTML",
                reply_markup=build_watched_rating_keyboard(idx),
            )
        else:
            await update_card_message(query, "Could not find that watched item anymore.")

    elif action == "setrate" and len(parts) == 3 and item_id.isdigit() and parts[2].isdigit():
        idx = int(item_id)
        score = int(parts[2])
        watched_list = data.get("watched", [])
        if 0 <= idx < len(watched_list):
            watched_list[idx]["rating"] = score
            w_title = html.escape(str(watched_list[idx].get("title", "Title")))
            save_data(data)
            await update_card_message(
                query,
                f"⭐ Updated <b>{w_title}</b> rating to <b>{score}/10</b>.",
                parse_mode="HTML",
            )
        else:
            await update_card_message(query, "Could not find that watched item anymore.")

    elif action == "seen":
        norm_title = str(title).strip().lower()
        data["watchlist"] = [
            wid
            for wid in data.get("watchlist", [])
            if wid != item_id
            and str(data.get("catalog_cache", {}).get(wid, {}).get("title", "")).strip().lower()
            != norm_title
        ]
        already_watched = any(
            str(w.get("id", "")) == item_id or str(w.get("title", "")).strip().lower() == norm_title
            for w in data.get("watched", [])
        )
        if not already_watched:
            data["watched"].append({
                "id": item_id,
                "tmdb_id": info.get("tmdb_id") or (int(item_id) if item_id.isdigit() else None),
                "title": title,
                "type": info.get("type", "movie"),
                "rating": 0,
                "genres": info.get("genres", []),
            })
        save_data(data)
        msg = f"✅ Marked <b>{safe_title}</b> as seen (unrated) and removed from watchlist."
        if query.message and query.message.photo:
            await update_card_message(query, caption=msg, parse_mode="HTML")
        else:
            await update_card_message(query, msg, parse_mode="HTML")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    print(f"ERROR while handling update: {context.error}")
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
        BotCommand("export_growth", "Export clean JSON for Personal Growth"),
        BotCommand("help", "Show all commands"),
    ])


async def log_any_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        print(f"Incoming text from {update.effective_user.username}: {update.message.text!r}")


WAITING_FIND_QUERY = 1
PENDING_FIND_TITLES: dict[str, str] = {}


def fetch_tmdb_poster_for_title(title: str, data: dict) -> str | None:
    """Resolve a title's TMDb poster URL if available."""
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
    """Normalize curly quotes, apostrophes, and extra spaces for local search."""
    s = (text or "").lower().strip()
    s = s.replace("’", "'").replace("‘", "'").replace("`", "'")
    s = re.sub(r"[^\w\s']", " ", s)
    return " ".join(s.split())


def search_local_library(query_text: str, data: dict) -> tuple[str, InlineKeyboardMarkup | None, str | None]:
    """Search watched and watchlist; return (html_text, keyboard, poster_url)."""
    q_norm = _norm_search_text(query_text)
    matches = []
    buttons = []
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
            media_type = html.escape(str(item.get("type", "movie")))
            matches.append(
                f"✅ <b>Watch History:</b> {html.escape(title)} ({media_type}) — <b>{rating_str}</b>"
            )
            buttons.append([
                InlineKeyboardButton(f"⭐ Rate / 🗑 Edit: {title[:26]}", callback_data=f"pickrate:{idx}")
            ])

    for wid in data.get("watchlist", []):
        info = data.get("catalog_cache", {}).get(wid, {"title": wid})
        title = str(info.get("title", wid))
        t_norm = _norm_search_text(title)
        if q_norm and q_norm in t_norm:
            if t_norm == q_norm:
                has_exact_match = True
            matched_title = matched_title or title
            matches.append(f"📌 <b>Watchlist:</b> {html.escape(title)}")
            buttons.append([
                InlineKeyboardButton(f"✅ Watched & Rate: {title[:28]}", callback_data=f"done:{wid}")
            ])

    if not has_exact_match and query_text.strip():
        token = uuid.uuid4().hex[:8]
        PENDING_FIND_TITLES[token] = query_text.strip()
        buttons.append([
            InlineKeyboardButton(f"➕ Watchlist: {query_text.strip()[:22]}", callback_data=f"findadd:wl:{token}"),
            InlineKeyboardButton(f"✅ Watched: {query_text.strip()[:22]}", callback_data=f"findadd:seen:{token}"),
        ])

    if not matches:
        msg = f"❌ There is no exact title (<b>{html.escape(query_text)}</b>) in your watch history or watchlist.\nAdd it now?"
        return msg, InlineKeyboardMarkup(buttons), None

    poster_url = fetch_tmdb_poster_for_title(matched_title, data) if matched_title else None
    markup = InlineKeyboardMarkup(buttons[:12]) if buttons else None
    header = f"<b>Results for \"{html.escape(query_text)}\":</b>\n\n"
    return header + "\n".join(matches[:20]), markup, poster_url


async def send_find_response(
    update: Update,
    text: str,
    markup: InlineKeyboardMarkup | None,
    poster_url: str | None,
) -> None:
    if poster_url:
        try:
            await update.message.reply_photo(
                photo=poster_url,
                caption=text[:1024],
                parse_mode="HTML",
                reply_markup=markup,
            )
            return
        except Exception:
            pass
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def find_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Start /find flow: search immediately if args given, else prompt for title."""
    print("Received /find")
    if context.args:
        query_text = " ".join(context.args).strip()
        data = load_data()
        text, markup, poster_url = search_local_library(query_text, data)
        await send_find_response(update, text, markup, poster_url)
        return ConversationHandler.END

    await update.message.reply_text("🔍 Type the movie or series name to check your Watch History and Watchlist:")
    return WAITING_FIND_QUERY


async def find_receive_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Receive typed movie/series title and search local lists."""
    query_text = (update.message.text or "").strip()
    data = load_data()
    text, markup, poster_url = search_local_library(query_text, data)
    await send_find_response(update, text, markup, poster_url)
    return ConversationHandler.END


async def find_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Search canceled.")
    return ConversationHandler.END


WAITING_ADDACTOR_NAME = 2


def search_tmdb_person_candidates(raw_name: str) -> list[dict]:
    """Search TMDb for people matching raw_name and return up to 5 ranked candidates."""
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
    raw_results = resp.json().get("results") or []

    candidates: list[dict] = []
    for p in raw_results:
        pid = p.get("id")
        name = (p.get("name") or "").strip()
        if not pid or not name:
            continue

        dept = (p.get("known_for_department") or "Film/TV").strip()
        credits = [
            (c.get("title") or c.get("name") or "").strip()
            for c in (p.get("known_for") or [])[:2]
            if (c.get("title") or c.get("name"))
        ]
        known_for_str = ", ".join(credits) if credits else "No listed credits"

        exact_bonus = 100.0 if name.lower() == q_lower else (50.0 if q_lower in name.lower() else 0.0)
        popularity = float(p.get("popularity") or 0.0)

        candidates.append({
            "person_id": int(pid),
            "name": name,
            "department": dept,
            "known_for": known_for_str,
            "score": exact_bonus + popularity,
        })

    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates[:5]


def save_confirmed_actor_by_id(person_id: int, data: dict) -> tuple[str, int | None]:
    """Fetch confirmed person details from TMDb by ID and save to favorite_actors."""
    if not TMDB_KEY:
        return "Set TMDB_API_KEY to add actors by ID.", None

    person = requests.get(
        f"https://api.themoviedb.org/3/person/{person_id}",
        params={"api_key": TMDB_KEY},
        timeout=8,
    ).json()

    official_name = (person.get("name") or "").strip()
    if not official_name:
        return "Could not load details for that person.", None

    actors = [str(a) for a in data.get("favorite_actors", []) if a]
    data["favorite_actors"] = actors

    if any(a.lower() == official_name.lower() for a in actors):
        return f"🌟 <b>{html.escape(official_name)}</b> is already in your /favorites list.", person_id

    data["favorite_actors"].append(official_name)
    save_data(data, push_remote=False)
    print(f"Saved favorite actor: {official_name}")
    return f"🌟 Added <b>{html.escape(official_name)}</b> to your /favorites.", person_id


async def send_actor_disambiguation(
    update: Update,
    candidates: list[dict],
    raw_name: str,
) -> None:
    """Show a 'Did you mean' list with each person's department, known-for titles, and confirm button."""
    if not update.message:
        return

    if not candidates:
        await update.message.reply_text(
            f"No TMDb results found for <b>{html.escape(raw_name)}</b>.",
            parse_mode="HTML",
        )
        return

    lines = [f"🌟 <b>Did you mean one of these for \"{html.escape(raw_name)}\"?</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []

    for idx, c in enumerate(candidates, start=1):
        safe_name = html.escape(c["name"])
        safe_dept = html.escape(c["department"])
        safe_known = html.escape(c["known_for"])
        lines.append(
            f"<b>{idx}. {safe_name}</b> <i>({safe_dept})</i>\n"
            f"Known for: <i>{safe_known}</i>\n"
        )
        buttons.append([
            InlineKeyboardButton(
                f"✅ Add {idx}. {c['name'][:30]}",
                callback_data=f"pickactor:{c['person_id']}",
            )
        ])

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def addactor_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Start /addactor flow: show candidates immediately if name provided, else prompt for name."""
    print("Received /addactor")
    if not update.message:
        return ConversationHandler.END

    if not TMDB_KEY:
        await update.message.reply_text("Set TMDB_API_KEY to search and add actors.")
        return ConversationHandler.END

    if context.args:
        raw_name = " ".join(context.args).strip()
        candidates = search_tmdb_person_candidates(raw_name)
        await send_actor_disambiguation(update, candidates, raw_name)
        return ConversationHandler.END

    await update.message.reply_text("🌟 Type the actor or actress name to search:")
    return WAITING_ADDACTOR_NAME


async def addactor_receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Receive typed actor/actress name and show candidate picker."""
    if not update.message:
        return ConversationHandler.END

    raw_name = (update.message.text or "").strip()
    print(f"Received actor name input: {raw_name!r}")
    candidates = search_tmdb_person_candidates(raw_name)
    await send_actor_disambiguation(update, candidates, raw_name)
    return ConversationHandler.END


async def export_growth_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Export clean JSON file for Personal Growth site syncing."""
    print("Received /export_growth")
    if not update.message:
        return

    data = load_data()
    pg_payload = sync_personal_growth_json(data, push_remote=True)
    pg_bytes = io.BytesIO(
        json.dumps(pg_payload, indent=2, ensure_ascii=False).encode("utf-8")
    )
    pg_bytes.name = os.path.basename(PERSONAL_GROWTH_JSON)
    await update.message.reply_document(
        document=pg_bytes,
        caption=f"🌱 Personal Growth sync JSON ({len(pg_payload['movies'])} titles).",
    )


async def export_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    print("Received /export")
    if not update.message:
        return

    data = load_data()
    watched = data.get("watched", [])
    watchlist = data.get("watchlist", [])
    cache = data.get("catalog_cache", {})

    # 1. Full taste_profile.json
    json_bytes = io.BytesIO(
        json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
    )
    json_bytes.name = "taste_profile.json"
    await update.message.reply_document(
        document=json_bytes,
        caption=f"💾 Full backup ({len(watched)} watched, {len(watchlist)} watchlist).",
    )

    # 2. Clean Personal Growth JSON
    pg_payload = sync_personal_growth_json(data, push_remote=True)
    pg_bytes = io.BytesIO(
        json.dumps(pg_payload, indent=2, ensure_ascii=False).encode("utf-8")
    )
    pg_bytes.name = os.path.basename(PERSONAL_GROWTH_JSON)
    await update.message.reply_document(
        document=pg_bytes,
        caption=f"🌱 Personal Growth sync JSON ({len(pg_payload['movies'])} titles).",
    )

    # 3. ratings.csv
    ratings_buf = io.StringIO()
    writer = csv.writer(ratings_buf)
    writer.writerow(["id", "title", "type", "rating", "genres"])
    for item in watched:
        genres_val = item.get("genres", [])
        if isinstance(genres_val, list):
            genres_str = "|".join(str(g) for g in genres_val)
        else:
            genres_str = str(genres_val or "")
        writer.writerow([
            item.get("id", ""),
            item.get("title", ""),
            item.get("type", "movie"),
            item.get("rating", 0),
            genres_str,
        ])
    ratings_bytes = io.BytesIO(ratings_buf.getvalue().encode("utf-8"))
    ratings_bytes.name = "ratings.csv"
    await update.message.reply_document(
        document=ratings_bytes,
        caption="📊 Exported ratings.csv",
    )

    # 4. watchlist.csv
    wl_buf = io.StringIO()
    wl_writer = csv.writer(wl_buf)
    wl_writer.writerow(["id", "title", "type"])
    for wid in watchlist:
        info = cache.get(wid, {})
        wl_writer.writerow([
            wid,
            info.get("title", wid),
            info.get("type", "movie"),
        ])
    wl_bytes = io.BytesIO(wl_buf.getvalue().encode("utf-8"))
    wl_bytes.name = "watchlist.csv"
    await update.message.reply_document(
        document=wl_bytes,
        caption="📌 Exported watchlist.csv",
    )


WAITING_SEARCH_QUERY = 3


def search_tmdb_candidates(query_text: str) -> list[dict]:
    """Search TMDb for movies and TV shows, rank by relevance + popularity, and return up to 5 candidates."""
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
    raw_results = resp.json().get("results") or []

    candidates: list[dict] = []
    for r in raw_results:
        media_type = r.get("media_type")
        if media_type not in ("movie", "tv"):
            continue

        tmdb_id = r.get("id")
        if not tmdb_id:
            continue

        title = (r.get("title") or r.get("name") or "Untitled").strip()
        orig_title = (r.get("original_title") or r.get("original_name") or "").strip()
        title_lower = title.lower()
        orig_lower = orig_title.lower()

        date_str = (r.get("release_date") or r.get("first_air_date") or "").strip()
        year = date_str[:4] if len(date_str) >= 4 else "TBA"
        vote_avg = r.get("vote_average")
        rating_label = (
            f"{float(vote_avg):.1f}/10"
            if isinstance(vote_avg, (int, float)) and vote_avg > 0
            else "N/A"
        )
        overview = (r.get("overview") or "No description available.").strip()
        poster_url = build_poster_url(r.get("poster_path"))
        kind_label = "Movie" if media_type == "movie" else "Series"

        token_hits = sum(1 for tok in q_tokens if tok in title_lower or tok in orig_lower)
        exact_bonus = 100.0 if (q_lower in title_lower or q_lower in orig_lower) else 0.0
        popularity = float(r.get("popularity") or 0.0)
        score = exact_bonus + (token_hits * 25.0) + popularity

        candidates.append({
            "tmdb_id": int(tmdb_id),
            "media_type": "series" if media_type == "tv" else "movie",
            "kind_label": kind_label,
            "title": title,
            "year": year,
            "rating_label": rating_label,
            "overview": overview,
            "poster_url": poster_url,
            "popularity": popularity,
            "score": score,
        })

    candidates.sort(key=lambda c: c["score"], reverse=True)

    q_exact = q_clean.strip().lower()
    candidates.sort(
        key=lambda c: (
            0 if str(c.get("title") or c.get("name") or "").strip().lower() == q_exact else 1,
            -(float(c.get("popularity") or 0.0)),
        )
    )

    return candidates[:5]


async def send_search_disambiguation(
    update: Update,
    candidates: list[dict],
    query_text: str,
) -> None:
    """Show a 'Did you mean' list with short concepts and buttons to pick the exact title."""
    if not update.message:
        return

    if not candidates:
        await update.message.reply_text(
            f"No TMDb movies or series found for <b>{html.escape(query_text)}</b>.",
            parse_mode="HTML",
        )
        return

    lines = [f"🔍 <b>Did you mean one of these for \"{html.escape(query_text)}\"?</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []

    for idx, c in enumerate(candidates, start=1):
        safe_title = html.escape(c["title"])
        short_concept = html.escape(c["overview"][:110].rstrip())
        if len(c["overview"]) > 110:
            short_concept += "..."
        lines.append(
            f"<b>{idx}. {safe_title}</b> ({c['kind_label']}, {c['year']}) — ⭐ {c['rating_label']}\n"
            f"<i>{short_concept}</i>\n"
        )
        btn_label = f"{idx}. {c['title'][:32]} ({c['year']})"
        buttons.append([
            InlineKeyboardButton(
                btn_label,
                callback_data=f"picksearch:{c['media_type']}:{c['tmdb_id']}",
            )
        ])

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def search_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    print("Received /search")
    if not update.message:
        return ConversationHandler.END

    if not TMDB_KEY:
        await update.message.reply_text("Set TMDB_API_KEY to use live /search.")
        return ConversationHandler.END

    if context.args:
        query_text = " ".join(context.args).strip()
        candidates = search_tmdb_candidates(query_text)
        await send_search_disambiguation(update, candidates, query_text)
        return ConversationHandler.END

    await update.message.reply_text("🔍 Type a movie or series name to search TMDb:")
    return WAITING_SEARCH_QUERY


async def search_receive_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END

    query_text = (update.message.text or "").strip()
    candidates = search_tmdb_candidates(query_text)
    await send_search_disambiguation(update, candidates, query_text)
    return ConversationHandler.END


def build_hall_of_fame_text(data: dict) -> str:
    """Format all 10/10 rated titles in HTML."""
    tens = [w for w in data.get("watched", []) if w.get("rating") == 10]
    if not tens:
        return "🏆 You don't have any <b>10/10</b> rated titles yet."

    lines = [f"<b>🏆 10/10 Hall of Fame ({len(tens)} titles):</b>\n"]
    for idx, item in enumerate(tens, start=1):
        title = html.escape(str(item.get("title", "Untitled")))
        kind = "Series" if item.get("type") == "series" else "Movie"
        lines.append(f"{idx}. <b>{title}</b> <i>({kind})</i>")

    output = "\n".join(lines)
    if len(output) > 3900:
        output = output[:3890] + "\n..."
    return output


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    print("Received /stats")
    if not update.message:
        return

    data = load_data()
    watched = data.get("watched", [])
    watchlist = data.get("watchlist", [])
    favorites = data.get("favorite_actors", [])

    if not watched:
        await update.message.reply_text("Your watch history is empty. Add titles first to see /stats.")
        return

    movies_count = sum(1 for w in watched if w.get("type") != "series")
    series_count = sum(1 for w in watched if w.get("type") == "series")

    rated_items = [w for w in watched if isinstance(w.get("rating"), (int, float)) and w["rating"] > 0]
    unrated_count = len(watched) - len(rated_items)
    avg_rating = (
        sum(w["rating"] for w in rated_items) / len(rated_items)
        if rated_items
        else 0.0
    )

    tens = sum(1 for w in rated_items if w["rating"] == 10)
    nines = sum(1 for w in rated_items if w["rating"] == 9)
    eights = sum(1 for w in rated_items if w["rating"] == 8)
    seven_or_less = sum(1 for w in rated_items if w["rating"] <= 7)

    genre_scores: dict[str, list[int]] = defaultdict(list)
    for w in rated_items:
        for g in w.get("genres", []):
            if g:
                genre_scores[str(g)].append(int(w["rating"]))

    top_genres = sorted(
        [(g, sum(scores) / len(scores), len(scores)) for g, scores in genre_scores.items() if len(scores) >= 2],
        key=lambda x: (x[1], x[2]),
        reverse=True,
    )[:5]

    lines = [
        "<b>📊 Your Personal Watch Stats:</b>\n",
        f"• <b>Total Watched:</b> {len(watched)} ({movies_count} Movies, {series_count} Series)",
        f"• <b>Watchlist:</b> {len(watchlist)} • <b>Favorites:</b> {len(favorites)}",
        f"• <b>Average Rating:</b> ⭐ <b>{avg_rating:.2f}/10</b> ({len(rated_items)} rated, {unrated_count} unrated)\n",
        "<b>Rating Breakdown:</b>",
        f"• 10/10: <b>{tens}</b>  |  9/10: <b>{nines}</b>  |  8/10: <b>{eights}</b>  |  ≤7/10: <b>{seven_or_less}</b>",
    ]

    if top_genres:
        lines.append("\n<b>Top 5 Highest-Rated Genres:</b>")
        for g_name, g_avg, g_cnt in top_genres:
            lines.append(f"• {html.escape(g_name)}: <b>{g_avg:.2f}/10</b> ({g_cnt} titles)")

    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🏆 10/10 Hall of Fame ({tens})", callback_data="halloffame:0")]
    ])
    await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=markup)


def fetch_trailer_and_providers(media_type: str, tmdb_id: int, region: str = WATCH_REGION) -> str:
    """Fetch official YouTube trailer URL and streaming providers from TMDb."""
    if not TMDB_KEY:
        return "Set TMDB_API_KEY to check trailers and streaming options."

    endpoint_type = "tv" if media_type == "series" else "movie"

    videos = requests.get(
        f"https://api.themoviedb.org/3/{endpoint_type}/{tmdb_id}/videos",
        params={"api_key": TMDB_KEY, "language": "en-US"},
        timeout=8,
    ).json().get("results", [])

    trailer_url = ""
    for v in videos:
        if v.get("site") == "YouTube" and v.get("type") == "Trailer" and v.get("key"):
            trailer_url = f"https://www.youtube.com/watch?v={v['key']}"
            break
    if not trailer_url:
        for v in videos:
            if v.get("site") == "YouTube" and v.get("key"):
                trailer_url = f"https://www.youtube.com/watch?v={v['key']}"
                break

    providers_data = requests.get(
        f"https://api.themoviedb.org/3/{endpoint_type}/{tmdb_id}/watch/providers",
        params={"api_key": TMDB_KEY},
        timeout=8,
    ).json().get("results", {})

    region_info = providers_data.get(region) or providers_data.get("US") or {}
    flatrate = [p.get("provider_name") for p in region_info.get("flatrate", []) if p.get("provider_name")]
    rent = [p.get("provider_name") for p in region_info.get("rent", []) if p.get("provider_name")]

    lines = [f"<b>🎬 Trailer &amp; Streaming ({region}):</b>\n"]
    if trailer_url:
        lines.append(f"🎞 <b>Trailer:</b> <a href=\"{html.escape(trailer_url)}\">Watch on YouTube</a>")
    else:
        lines.append("🎞 <b>Trailer:</b> No official YouTube trailer found.")

    if flatrate:
        lines.append(f"📺 <b>Stream:</b> {html.escape(', '.join(flatrate[:6]))}")
    elif rent:
        lines.append(f"💳 <b>Rent/Buy:</b> {html.escape(', '.join(rent[:5]))}")
    else:
        lines.append(f"📺 <b>Stream:</b> No streaming providers listed for {region}.")

    return "\n".join(lines)


async def import_backup_doc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Restore taste_profile.json when sent as a document in Telegram."""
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

    save_data(parsed, push_remote=True)
    await update.message.reply_text(
        f"✅ Restored backup: <b>{len(parsed.get('watched', []))}</b> watched, "
        f"<b>{len(parsed.get('watchlist', []))}</b> watchlist, "
        f"<b>{len(parsed.get('favorite_actors', []))}</b> favorite actors.",
        parse_mode="HTML",
    )


def _item_dedup_key(item: dict | str, cache: dict | None = None) -> str:
    if isinstance(item, str):
        cache = cache or {}
        resolved = cache.get(item)
        if isinstance(resolved, dict):
            item = resolved
        else:
            return f"id:{item.strip().lower()}"

    imdb_id = str(item.get("imdb_id") or "").strip().lower()
    if imdb_id:
        return f"imdb:{imdb_id}"
    tmdb_id = str(item.get("tmdb_id") or "").strip()
    if tmdb_id:
        return f"tmdb:{tmdb_id}:{item.get('type', 'movie')}"
    title = str(item.get("title") or "").strip().lower()
    return f"title:{title}:{item.get('type', 'movie')}"


async def dedupe_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Find and remove duplicate entries in watched and watchlist."""
    if not update.message:
        return

    data = load_data()
    watched = data.get("watched", [])
    watchlist = data.get("watchlist", [])
    cache = data.get("catalog_cache", {})

    seen_watched: dict[str, dict] = {}
    removed_watched: list[str] = []
    for item in watched:
        if not isinstance(item, dict):
            continue
        key = _item_dedup_key(item, cache)
        if key not in seen_watched:
            seen_watched[key] = item
        else:
            existing = seen_watched[key]
            if existing.get("rating") is None and item.get("rating") is not None:
                seen_watched[key] = item
            removed_watched.append(str(item.get("title") or "Unknown"))

    seen_wl_keys: set[str] = set()
    kept_wl: list[str] = []
    removed_wl: list[str] = []
    for wid in watchlist:
        wid_str = str(wid)
        info = cache.get(wid_str, {"title": wid_str})
        key = _item_dedup_key(info if isinstance(info, dict) else wid_str, cache)
        display_name = str(info.get("title") if isinstance(info, dict) else wid_str)
        if key in seen_watched or key in seen_wl_keys:
            removed_wl.append(display_name)
        else:
            seen_wl_keys.add(key)
            kept_wl.append(wid_str)

    if not removed_watched and not removed_wl:
        await update.message.reply_text("✨ No duplicates found in your Watched or Watchlist.")
        return

    data["watched"] = list(seen_watched.values())
    data["watchlist"] = kept_wl
    save_data(data)

    lines = ["🧹 <b>Duplicates Cleaned:</b>\n"]
    if removed_watched:
        sample_w = ", ".join(html.escape(t) for t in removed_watched[:10])
        lines.append(f"• Removed <b>{len(removed_watched)}</b> from Watched ({sample_w})")
    if removed_wl:
        sample_wl = ", ".join(html.escape(t) for t in removed_wl[:10])
        lines.append(f"• Removed <b>{len(removed_wl)}</b> from Watchlist ({sample_wl})")

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


def main() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN environment variable first.")

    data = load_data()
    import_imdb_csvs(data)
    sync_personal_growth_json(data, push_remote=True)
    print(
        f"Loaded {len(data['watched'])} watched/rated, "
        f"{len(data['watchlist'])} watchlist, "
        f"{len(data['favorite_actors'])} favorite people."
    )

    app = ApplicationBuilder().token(token).post_init(post_init).build()

    find_conv = ConversationHandler(
        entry_points=[CommandHandler("find", find_entry)],
        states={
            WAITING_FIND_QUERY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, find_receive_title)
            ],
        },
        fallbacks=[CommandHandler("cancel", find_cancel)],
        allow_reentry=True,
    )
    addactor_conv = ConversationHandler(
        entry_points=[CommandHandler("addactor", addactor_entry)],
        states={
            WAITING_ADDACTOR_NAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, addactor_receive_name)
            ],
        },
        fallbacks=[CommandHandler("cancel", find_cancel)],
        allow_reentry=True,
    )
    search_conv = ConversationHandler(
        entry_points=[CommandHandler("search", search_entry)],
        states={
            WAITING_SEARCH_QUERY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, search_receive_query)
            ],
        },
        fallbacks=[CommandHandler("cancel", find_cancel)],
        allow_reentry=True,
    )

    app.add_handler(search_conv)
    app.add_handler(find_conv)
    app.add_handler(addactor_conv)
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
    app.add_handler(
        CallbackQueryHandler(
            handle_card_button,
            pattern="^(wl|ign|seen|done|rate|pickrate|setrate|delwatched|findadd|actorfilms|actorbyname|favback|halloffame|mediaextra|picksearch|pickactor|page):",
        )
    )
    app.add_handler(MessageHandler(filters.Document.FileExtension("json"), import_backup_doc))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, log_any_message))
    app.add_error_handler(error_handler)

    print("Bot is connected and listening for Telegram commands... (Press Ctrl+C to stop)")
    app.run_polling()


if __name__ == "__main__":
    main()
