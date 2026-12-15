import re
import logging
import asyncio
from io import BytesIO
from datetime import datetime
import aiohttp
from PIL import Image, ImageOps
from collections import defaultdict
from plugins.Dreamxfutures.Imdbposter import get_movie_detailsx, fetch_image, get_movie_details
from database.users_chats_db import db
from pyrogram import Client, filters, enums
from info import CHANNELS, MOVIE_UPDATE_CHANNEL, LINK_PREVIEW, ABOVE_PREVIEW, BAD_WORDS, LANDSCAPE_POSTER, TMDB_POSTER
from Script import script
from database.ia_filterdb import save_file
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, LinkPreviewOptions, InputMediaPhoto
from utils import temp, format_runtime
from pymongo.errors import PyMongoError, DuplicateKeyError
from pyrogram.errors import MessageIdInvalid, MessageNotModified, FloodWait
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

# Precomputed sets for faster lookups
IGNORE_WORDS = {
    "rarbg", "dub", "sub", "sample", "mkv", "aac", "combined",
    "action", "adventure", "animation", "biography", "comedy", "crime", 
    "documentary", "drama", "fantasy", "film-noir", "history", 
    "horror", "music", "musical", "mystery", "romance", "sci-fi", "sport", 
    "thriller", "war", "western", "hdcam", "hdtc", "camrip", "ts", "tc", 
    "telesync", "dvdscr", "dvdrip", "predvd", "webrip", "web-dl", "tvrip", 
    "hdtv", "web dl", "webdl", "bluray", "brrip", "bdrip", "360p", "480p", 
    "720p", "1080p", "2160p", "4k", "1440p", "540p", "240p", "140p", "hevc", 
    "hdrip", "hin", "hindi", "tam", "tamil", "kan", "kannada", "tel", "telugu", 
    "mal", "malayalam", "eng", "english", "pun", "punjabi", "ben", "bengali", 
    "mar", "marathi", "guj", "gujarati", "urd", "urdu", "kor", "korean", "jpn", 
    "japanese", "nf", "netflix", "sonyliv", "sony", "sliv", "amzn", "prime", 
    "primevideo", "hotstar", "zee5", "jio", "jhs", "aha", "hbo", "paramount", 
    "apple", "hoichoi", "sunnxt", "viki"
}|BAD_WORDS

# Constants
CAPTION_LANGUAGES = {
    "hin": "Hindi", "hindi": "Hindi",
    "tam": "Tamil", "tamil": "Tamil",
    "kan": "Kannada", "kannada": "Kannada",
    "tel": "Telugu", "telugu": "Telugu",
    "mal": "Malayalam", "malayalam": "Malayalam",
    "eng": "English", "english": "English",
    "pun": "Punjabi", "punjabi": "Punjabi",
    "ben": "Bengali", "bengali": "Bengali",
    "mar": "Marathi", "marathi": "Marathi",
    "guj": "Gujarati", "gujarati": "Gujarati",
    "urd": "Urdu", "urdu": "Urdu",
    "kor": "Korean", "korean": "Korean",
    "jpn": "Japanese", "japanese": "Japanese",
}

OTT_PLATFORMS = {
    "nf": "Netflix", "netflix": "Netflix",
    "sonyliv": "SonyLiv", "sony": "SonyLiv", "sliv": "SonyLiv",
    "amzn": "Amazon Prime Video", "prime": "Amazon Prime Video", "primevideo": "Amazon Prime Video",
    "hotstar": "Disney+ Hotstar", "zee5": "Zee5",
    "jio": "JioHotstar", "jhs": "JioHotstar",
    "aha": "Aha", "hbo": "HBO Max", "paramount": "Paramount+",
    "apple": "Apple TV+", "hoichoi": "Hoichoi", "sunnxt": "Sun NXT", "viki": "Viki"
}

STANDARD_GENRES = {
    'Action', 'Adventure', 'Animation', 'Biography', 'Comedy', 'Crime', 'Documentary',
    'Drama', 'Family', 'Fantasy', 'Film-Noir', 'History', 'Horror', 'Music',
    'Musical', 'Mystery', 'Romance', 'Sci-Fi', 'Sport', 'Thriller', 'War', 'Western'
}
GENRE_LOOKUP = {genre.casefold(): genre for genre in STANDARD_GENRES}
GENRE_ALIASES = {
    "science fiction": "Sci-Fi",
    "sci fi": "Sci-Fi",
    "scifi": "Sci-Fi",
    "film noir": "Film-Noir",
    "sports": "Sport",
    "biographical": "Biography",
}


def normalize_genres(raw_genres, limit=4):
    """Normalize genre values from TMDB/IMDb without dropping valid provider genres."""
    if not raw_genres:
        return "N/A"

    if isinstance(raw_genres, dict):
        raw_genres = [raw_genres]
    elif isinstance(raw_genres, str):
        raw_genres = raw_genres.split(",")
    elif not isinstance(raw_genres, (list, tuple, set)):
        return "N/A"

    normalized = []
    seen = set()
    for item in raw_genres:
        if isinstance(item, dict):
            item = item.get("name") or item.get("title")
        if not isinstance(item, str):
            continue

        # Some providers return several genres inside one list item.
        for value in item.split(","):
            value = " ".join(value.strip().split())
            if not value or value.casefold() in {"n/a", "na", "none", "unknown"}:
                continue

            key = value.casefold()
            genre = GENRE_LOOKUP.get(key) or GENRE_ALIASES.get(key)
            if not genre:
                # Keep legitimate provider genres (e.g. Reality, Talk, Kids)
                # instead of incorrectly replacing the entire genre field with N/A.
                genre = value.title()

            if genre.casefold() not in seen:
                normalized.append(genre)
                seen.add(genre.casefold())
            if len(normalized) >= limit:
                return ", ".join(normalized)

    return ", ".join(normalized) if normalized else "N/A"

# Precompiled regex patterns
CLEAN_PATTERN = re.compile(r'@[^ \n\r\t\.,:;!?()\[\]{}<>\\/"\'=_%]+|\bwww\.[^\s\]\)]+|\([\@^]+\)|\[[\@^]+\]')
NORMALIZE_PATTERN = re.compile(r"[._]+|[()\[\]{}:;'–!,.?_]")
QUALITY_PATTERN = re.compile(
    r"\b(?:HDCam|HDTC|CamRip|TS|TC|TeleSync|DVDScr|DVDRip|PreDVD|"
    r"WEBRip|WEB-DL|TVRip|HDTV|WEB DL|WebDl|BluRay|BRRip|BDRip|"
    r"360p|480p|720p|1080p|2160p|4K|1440p|540p|240p|140p|HEVC|HDRip)\b", 
    re.IGNORECASE
)
YEAR_PATTERN = re.compile(r"(?<![A-Za-z0-9])(?:19|20)\d{2}(?![A-Za-z0-9])")
RANGE_REGEX = re.compile(r'\bS(\d{1,2})[^\w\n\r]*E(?:p(?:isode)?)?0*(\d{1,2})\s*(?:to|-)\s*(?:E(?:p(?:isode)?)?)?0*(\d{1,2})',re.IGNORECASE)
SINGLE_REGEX = re.compile(r'\bS(\d{1,2})[^\w\n\r]*E(?:p(?:isode)?)?0*(\d{1,3})', re.IGNORECASE)
NAMED_REGEX = re.compile(r'Season\s*0*(\d{1,2})[\s\-,:]*Ep(?:isode)?\s*0*(\d{1,3})', re.IGNORECASE)
EP_ONLY_RANGE = re.compile(r'\b(?:EP|Episode)0*(\d{1,3})\s*-\s*0*(\d{1,3})\b',re.IGNORECASE)
SEASON_EPISODE_TOKEN_REGEX = re.compile(
    r'\b(?:S\d{1,2}(?:E\d{1,2})?|E\d{1,2}|\d{1,2}x\d{1,2}|Season\s*\d{1,2}|Ep(?:isode)?\.?\s*\d{1,3}|Episode\s*\d{1,3}|Part\s*\d{1,2})\b',
    re.IGNORECASE
)
TRAILING_YEAR_REGEX = re.compile(r'\(?\b(19|20)\d{2}\b\)?\s*$')
YEAR_EXTRACT_REGEX = re.compile(r'(19|20)\d{2}')
SEPARATORS_REGEX = re.compile(r'[_\.\-]+')


MEDIA_FILTER = filters.document | filters.video | filters.audio
locks = defaultdict(asyncio.Lock)
pending_updates = {}
error_tmdb = False

def clean_mentions_links(text: str) -> str:
    return CLEAN_PATTERN.sub("", text or "").strip()

def normalize(s: str) -> str:
    s = NORMALIZE_PATTERN.sub(" ", s)
    return " ".join(s.split())

IGNORE_WORDS_LOWER = {w.lower() for w in IGNORE_WORDS}

def remove_ignored_words(text: str) -> str:
    return " ".join(word for word in text.split() if word.lower() not in IGNORE_WORDS_LOWER)

def get_qualities(text: str) -> str:
    qualities = QUALITY_PATTERN.findall(text)
    # Display all quality labels in uppercase in channel announcements.
    qualities = [q.strip().upper() for q in qualities]
    return ", ".join(qualities) if qualities else "N/A"

def extract_ott_platform(text: str) -> str:
    text = text.lower()
    platforms = {plat for key, plat in OTT_PLATFORMS.items() if key in text}
    return " | ".join(platforms) if platforms else "N/A"

def extract_season_episode(filename: str) -> Tuple[Optional[int], Optional[str]]:
    if m := EP_ONLY_RANGE.search(filename):
        return 1, f"{int(m.group(1))}-{int(m.group(2))}"
    for pattern in (RANGE_REGEX, SINGLE_REGEX, NAMED_REGEX):
        if m := pattern.search(filename):
            season = int(m.group(1))
            if pattern == RANGE_REGEX:
                ep = f"{m.group(2)}-{m.group(3)}"
            else:
                ep = m.group(2)
            return season, ep
    return None, None

def schedule_update(client, base_name, delay=5):
    if handle := pending_updates.get(base_name):
        if not handle.cancelled():
            handle.cancel()
    
    loop = asyncio.get_event_loop()
    pending_updates[base_name] = loop.call_later(
        delay,
        lambda: asyncio.create_task(update_movie_message(client, base_name))
    )
def extract_media_info(filename: str, caption: str):
    filename = normalize(clean_mentions_links(filename).title())
    caption_clean = clean_mentions_links(caption).lower() if caption else ""
    unified = f"{caption_clean} {filename.lower()}".strip()

    season = episode = year = None
    tag = "#MOVIE"
    processed_raw = base_raw = filename
    quality = get_qualities(caption_clean) or get_qualities(filename.lower()) or "N/A"
    ott_platform = extract_ott_platform(f"{filename} {caption_clean}")

    lang_keys = {k for k in CAPTION_LANGUAGES if k in caption_clean or k in filename.lower()}
    language = ", ".join(sorted({CAPTION_LANGUAGES[k] for k in lang_keys})) if lang_keys else "N/A"

    season, episode = extract_season_episode(filename)
    if season is not None:
        tag = "#SERIES"
        if m := (RANGE_REGEX.search(filename) or SINGLE_REGEX.search(filename) or NAMED_REGEX.search(filename) or EP_ONLY_RANGE.search(filename)):
            match_str = m.group(0)
            start_idx = filename.lower().find(match_str.lower())
            end_idx = start_idx + len(match_str)
            processed_raw = filename[:end_idx]
            base_raw = filename[:start_idx]
            if year_match := YEAR_PATTERN.search(filename.lower()[end_idx:]):
                y = year_match.group(0)
                yi = filename.lower().find(y, end_idx)
                if yi != -1:
                    processed_raw = filename[:yi+4]
                    base_raw += f" {y}"
    else:
        if year_match := YEAR_PATTERN.search(unified):
            year = year_match.group(0)
            year_idx = filename.lower().find(year.lower())
            if year_idx != -1:
                processed_raw = filename[:year_idx + 4]
                base_raw = processed_raw
        else:
            if qual_match := QUALITY_PATTERN.search(unified):
                qual_str = qual_match.group(0)
                qual_idx = filename.lower().find(qual_str.lower())
                if qual_idx != -1:
                    processed_raw = filename[:qual_idx]
                    base_raw = processed_raw

    base_name = normalize(remove_ignored_words(normalize(base_raw)))
    if year and year not in base_name:
        base_name += f" {year}"

    if base_name.endswith(")"):
        base_name = re.sub(r"\s+\(\d{4}\)$", "", base_name)
        if year:
            base_name += f" {year}"

    # -------------------------
    # NEW: strip season/episode tokens from final base_name
    # -------------------------
    def _strip_season_episode_tokens(name: str) -> str:
        """
        Remove common season/episode markers from a title while preserving a trailing year.
        Examples removed: S01, s01e02, 1x02, season 1, ep 02, episode 2, part 1
        """
        if not name:
            return name

        # Preserve trailing year (e.g. "Title (2020)" or "Title 2020")
        year_match = TRAILING_YEAR_REGEX.search(name)
        year_part = ""
        if year_match:
            year_part = year_match.group(0)
            name = name[:year_match.start()].strip()

        # Remove season/episode patterns and leftover separators
        name = SEASON_EPISODE_TOKEN_REGEX.sub(' ', name)
        name = SEPARATORS_REGEX.sub(' ', name)
        name = " ".join(name.split())

        # Reattach year in canonical form if we removed it earlier
        if year_part:
            y = YEAR_EXTRACT_REGEX.search(year_part)
            if y:
                name = f"{name} {y.group(0)}"

        return name.strip()

    base_name = _strip_season_episode_tokens(base_name)
    # If stripping accidentally removed everything, fall back to a safer value
    if not base_name:
        base_name = normalize(remove_ignored_words(normalize(processed_raw))) or filename

    return {
        "processed": normalize(processed_raw),
        "base_name": base_name,
        "tag": tag,
        "season": season,
        "episode": episode,
        "year": year,
        "quality": quality,
        "ott_platform": ott_platform,
        "language": language
    }


@Client.on_message(filters.chat(CHANNELS) & MEDIA_FILTER)
async def media_handler(client, message):
    media = next(
        (getattr(message, ft) for ft in ("document", "video", "audio")
         if getattr(message, ft, None)),
        None
    )
    if not media:
        return

    media.file_type = next(ft for ft in ("document", "video", "audio") if getattr(message, ft, None))
    media.caption = message.caption or ""
    success, info = await save_file(media)
    if not success:
        return

    try:
        if await db.movie_update_status(temp.ME):
            duration = getattr(media, "duration", None)
            duration_minutes = round(duration / 60) if duration else None
            await process_and_send_update(
                client, media.file_name, media.caption,
                file_size=getattr(media, "file_size", 0),
                duration_minutes=duration_minutes
            )
    except Exception:
        logger.exception("Error processing media")

async def process_and_send_update(client, filename, caption, file_size=0, duration_minutes=None):
    try:
        media_info = extract_media_info(filename, caption)
        media_info["file_size"] = int(file_size or 0)
        media_info["media_runtime"] = duration_minutes
        base_name = media_info["base_name"]
        processed = media_info["processed"]

        lock = locks[base_name]
        async with lock:
            await _process_with_lock(client, filename, caption, media_info, base_name, processed)
    except PyMongoError as e:
        logger.error(f"Database error in process_and_send_update: {e}")
    except Exception as e:
        logger.exception(f"Processing failed in process_and_send_update: {e}")

async def _process_with_lock(client, filename, caption, media_info, base_name, processed):
    if not hasattr(db, 'movie_updates'):
        db.movie_updates = db.db.movie_updates

    movie_doc = await db.movie_updates.find_one({"_id": base_name})
    error_tmdb=False
    file_data = {
        "filename": filename,
        "processed": processed,
        "quality": media_info["quality"],
        "language": media_info["language"],
        "ott_platform": media_info["ott_platform"],
        "timestamp": datetime.now(),
        "file_size": media_info.get("file_size", 0),
        "media_runtime": media_info.get("media_runtime"),
        "tag": media_info["tag"],
        "season": media_info["season"],
        "episode": media_info["episode"]
    }

    if not movie_doc:
        # Keep TMDB as the metadata source when enabled, but always prefer
        # the actual IMDb cover image for the channel thumbnail.
        # Metadata providers are external and can return malformed data.
        # Never let an IMDb parser/Pydantic error prevent saving or announcing a file.
        details = {}
        if TMDB_POSTER:
            try:
                details = await get_movie_detailsx(base_name) or {}
            except Exception as metadata_error:
                error_tmdb = True
                logger.warning("TMDB/IMDb metadata lookup failed for %s: %s", base_name, metadata_error)

        if not details or details.get("error") or (not details.get("poster_url") and not details.get("backdrop_url")):
            error_tmdb = True
            logger.info("TMDB metadata unavailable; trying IMDb details safely")
            try:
                details = await get_movie_details(base_name) or details or {}
            except Exception as metadata_error:
                logger.warning("IMDb metadata lookup failed for %s; continuing without IMDb metadata: %s", base_name, metadata_error)
                details = details or {}

        try:
            imdb_details = await get_movie_details(base_name) or {}
        except Exception as metadata_error:
            logger.warning("IMDb details unavailable for %s; channel post will continue: %s", base_name, metadata_error)
            imdb_details = {}
        imdb_poster_url = imdb_details.get("poster_url") or imdb_details.get("poster")
        if imdb_poster_url:
            details["poster_url"] = imdb_poster_url
            logger.info("Using IMDb poster artwork for %s", base_name)
        else:
            logger.info("IMDb poster unavailable for %s; trying TMDB artwork", base_name)
            tmdb_details = await get_movie_detailsx(base_name) or {}
            tmdb_poster_url = (
                tmdb_details.get("poster_url")
                or tmdb_details.get("backdrop_url")
                or tmdb_details.get("poster")
            )
            if tmdb_poster_url:
                details["poster_url"] = tmdb_poster_url
                logger.info("Using TMDB poster artwork for %s", base_name)
            else:
                details["poster_url"] = None
                logger.info("No IMDb or TMDB artwork for %s; generated 16:9 fallback will be used", base_name)

        # Channel announcements require official landscape artwork. The metadata
        # lookup may return an IMDb poster (portrait), so resolve the TMDB backdrop
        # separately when the primary details do not contain one.
        backdrop_url = details.get("backdrop_url")
        if not backdrop_url:
            try:
                tmdb_artwork = await get_movie_detailsx(base_name) or {}
                backdrop_url = tmdb_artwork.get("backdrop_url")
            except Exception as artwork_error:
                logger.warning("Could not fetch landscape backdrop for %s: %s", base_name, artwork_error)
        if backdrop_url:
            logger.info("Using official landscape backdrop for %s", base_name)
        else:
            logger.info("No official landscape backdrop found for %s; branded fallback will be used", base_name)

        # Channel post genres must always come from IMDb, not TMDB.
        genres = normalize_genres(imdb_details.get("genres"))
        movie_doc = {
            "_id": base_name,
            "display_title": base_name,  # Clean title/year derived from the Database filename
            "files": [file_data],
            "poster_url": details.get("poster_url"),
            "genres": genres,
            "rating": (imdb_details.get("rating") if imdb_details.get("rating") not in (None, "", "N/A") else None),
            "imdb_url": imdb_details.get("url") or (f"https://www.imdb.com/title/{imdb_details.get('imdb_id')}/" if imdb_details.get("imdb_id") else ""),
            "year": details.get("year") or media_info["year"],
            "runtime": (
                format_runtime(media_info.get("media_runtime"))
                if media_info.get("media_runtime")
                else format_runtime(details.get("runtime") or imdb_details.get("runtime"))
            ),
            "tag": media_info["tag"],
            "ott_platform": media_info["ott_platform"],
            "message_id": None,
            "is_photo": False,
            "error_tmdb": error_tmdb,
            "backdrop_url": backdrop_url,
            "is_backdrop": backdrop_url
        }
        try:
            await db.movie_updates.insert_one(movie_doc)
            await send_movie_update(client, base_name)
            movie_doc = await db.movie_updates.find_one({"_id": base_name})
        except DuplicateKeyError:
            movie_doc = await db.movie_updates.find_one({"_id": base_name})
            if movie_doc:
                if any(f["filename"] == filename for f in movie_doc["files"]):
                    return
                await db.movie_updates.update_one(
                    {"_id": base_name},
                    {"$push": {"files": file_data}}
                )
                movie_doc["files"].append(file_data)
                await _update_runtime_from_largest_file(movie_doc, base_name)
                schedule_update(client, base_name)
    else:
        # Preserve the title parsed from the original Database filename for the channel post.
        if not movie_doc.get("display_title"):
            await db.movie_updates.update_one(
                {"_id": base_name},
                {"$set": {"display_title": base_name}}
            )
            movie_doc["display_title"] = base_name
        if any(f["filename"] == filename for f in movie_doc["files"]):
            return
        await db.movie_updates.update_one(
            {"_id": base_name},
            {"$push": {"files": file_data}}
        )
        movie_doc["files"].append(file_data)
        await _update_runtime_from_largest_file(movie_doc, base_name)
        schedule_update(client, base_name)

async def _update_runtime_from_largest_file(movie_doc, base_name):
    """Use the Telegram duration from the largest uploaded file when available."""
    files = movie_doc.get("files") or []
    if not files:
        return
    largest_file = max(files, key=lambda item: int(item.get("file_size") or 0))
    duration_minutes = largest_file.get("media_runtime")
    if not duration_minutes:
        return
    runtime = format_runtime(duration_minutes)
    if runtime == "N/A":
        return
    movie_doc["runtime"] = runtime
    try:
        await db.movie_updates.update_one(
            {"_id": base_name},
            {"$set": {"runtime": runtime}}
        )
        logger.info(
            "Runtime for %s selected from largest file (%s bytes): %s",
            base_name, largest_file.get("file_size", 0), runtime
        )
    except Exception as runtime_error:
        logger.warning("Could not save largest-file runtime for %s: %s", base_name, runtime_error)


async def _refresh_imdb_rating(movie_doc, base_name):
    """Use IMDb's own rating and canonical title URL; never substitute TMDB score."""
    try:
        details = await get_movie_details(base_name) or {}
        imdb_rating = details.get("rating")
        imdb_url = details.get("url")
        imdb_id = details.get("imdb_id")
        if imdb_id and not imdb_url:
            imdb_url = f"https://www.imdb.com/title/{imdb_id}/"
        update_fields = {}
        if imdb_rating not in (None, "", "N/A", "0", 0, "0.0"):
            try:
                numeric_rating = float(imdb_rating)
                if 0 < numeric_rating <= 10:
                    update_fields["rating"] = numeric_rating
                    movie_doc["rating"] = numeric_rating
            except (TypeError, ValueError):
                pass
        if imdb_url:
            update_fields["imdb_url"] = imdb_url
            movie_doc["imdb_url"] = imdb_url
        if update_fields:
            await db.movie_updates.update_one(
                {"_id": base_name},
                {"$set": update_fields}
            )
    except Exception as rating_error:
        logger.warning("Could not refresh IMDb rating for %s: %s", base_name, rating_error)


async def _get_movie_artwork(movie_doc, base_name):
    """Prefer an English/neutral landscape backdrop; the thumbnail builder creates a fallback if absent."""
    backdrop_url = movie_doc.get("backdrop_url")
    if backdrop_url:
        logger.info("Using saved landscape backdrop for %s", base_name)
        return backdrop_url

    try:
        # get_movie_detailsx searches the title and returns English backdrops first.
        artwork_details = await get_movie_detailsx(base_name) or {}
        backdrop_url = artwork_details.get("backdrop_url")
        if backdrop_url:
            await db.movie_updates.update_one(
                {"_id": base_name},
                {"$set": {"backdrop_url": backdrop_url, "is_backdrop": backdrop_url}}
            )
            movie_doc["backdrop_url"] = backdrop_url
            movie_doc["is_backdrop"] = backdrop_url
            logger.info("Using English/neutral landscape backdrop for %s", base_name)
            return backdrop_url
    except Exception as artwork_error:
        logger.warning("Backdrop lookup failed for %s: %s", base_name, artwork_error)

    logger.warning("No landscape backdrop found for %s; a branded 16:9 fallback will be generated", base_name)
    return None


def _create_fallback_thumbnail(title=None, year=None, genres=""):
    """Create a branded 1280x720 MovieLover6081 graphic when no official backdrop exists."""
    from PIL import ImageDraw, ImageFont

    width, height = 1280, 720
    image = Image.new("RGB", (width, height), (10, 14, 28))
    draw = ImageDraw.Draw(image)

    # Subtle dark gradient and restrained decorative geometry.
    for y in range(height):
        shade = int(10 + (y / height) * 17)
        draw.line((0, y, width, y), fill=(shade, shade + 3, shade + 15))
    draw.rectangle((64, 64, width - 64, height - 64), outline=(190, 35, 55), width=4)
    draw.rectangle((64, 64, 82, height - 64), fill=(220, 35, 55))

    try:
        font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        title_font = ImageFont.truetype(font_path, 66)
        label_font = ImageFont.truetype(font_path, 30)
        small_font = ImageFont.truetype(font_path, 25)
    except OSError:
        title_font = ImageFont.load_default()
        label_font = ImageFont.load_default()
        small_font = ImageFont.load_default()

    clean_title = re.sub(r"\s+", " ", str(title or "MOVIE")).strip().upper()
    # Wrap title into centered lines that fit the 16:9 canvas.
    words = clean_title.split()
    wrapped, current = [], ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if draw.textbbox((0, 0), candidate, font=title_font)[2] <= width - 220:
            current = candidate
        else:
            if current:
                wrapped.append(current)
            current = word
    if current:
        wrapped.append(current)
    wrapped = wrapped[:3] or ["MOVIE"]

    line_heights = [draw.textbbox((0, 0), line, font=title_font)[3] for line in wrapped]
    title_height = sum(line_heights) + (len(wrapped) - 1) * 18
    start_y = (height - title_height) // 2 - 25
    for line, line_height in zip(wrapped, line_heights):
        box = draw.textbbox((0, 0), line, font=title_font)
        draw.text(((width - (box[2] - box[0])) // 2, start_y), line, font=title_font, fill=(255, 255, 255))
        start_y += line_height + 18

    details = " • ".join(str(value).strip() for value in (year, genres) if value and str(value).strip() and str(value).strip().upper() != "N/A")
    if details:
        box = draw.textbbox((0, 0), details, font=small_font)
        draw.text(((width - (box[2] - box[0])) // 2, 555), details, font=small_font, fill=(190, 198, 215))
    brand = "MOVIELOVER6081"
    box = draw.textbbox((0, 0), brand, font=label_font)
    draw.text(((width - (box[2] - box[0])) // 2, 620), brand, font=label_font, fill=(245, 65, 80))

    output = BytesIO()
    image.save(output, format="JPEG", quality=92, optimize=True)
    output.name = "movielover6081_fallback_16x9.jpg"
    output.seek(0)
    return output


async def _make_channel_thumbnail(image_url, title=None, year=None, genres=""):
    """Use official landscape artwork, or generate a branded 16:9 fallback without cropping."""
    if not image_url:
        try:
            logger.info("Generating branded fallback thumbnail for %s", title)
            return _create_fallback_thumbnail(title, year, genres)
        except Exception as fallback_error:
            logger.warning("Could not generate fallback thumbnail for %s: %s", title, fallback_error)
            return None
    try:
        timeout = aiohttp.ClientTimeout(total=25)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(image_url) as response:
                response.raise_for_status()
                raw = await response.read()

        with Image.open(BytesIO(raw)) as original:
            artwork = original.convert("RGB")
            width, height = artwork.size

            # If the artwork is already 16:9, do not resize or crop it.
            if width * 9 == height * 16:
                output = artwork
            else:
                # Preserve every original pixel and extend only the shorter
                # canvas dimension to achieve 16:9. No crop and no resampling.
                if width / height > 16 / 9:
                    canvas_height = (width * 9 + 15) // 16
                    output = Image.new("RGB", (width, canvas_height), (0, 0, 0))
                    output.paste(artwork, (0, (canvas_height - height) // 2))
                else:
                    canvas_width = (height * 16 + 8) // 9
                    output = Image.new("RGB", (canvas_width, height), (0, 0, 0))
                    output.paste(artwork, ((canvas_width - width) // 2, 0))

            image_file = BytesIO()
            output.save(image_file, format="JPEG", quality=95, optimize=True)
        image_file.name = "official_movie_artwork_16x9.jpg"
        image_file.seek(0)
        return image_file
    except Exception as e:
        logger.warning("Could not prepare official 16:9 artwork for %s: %s; generating fallback", title, e)
        try:
            return _create_fallback_thumbnail(title, year, genres)
        except Exception as fallback_error:
            logger.warning("Could not generate fallback thumbnail for %s: %s", title, fallback_error)
            return None

async def _ensure_movie_runtime(movie_doc, base_name):
    """Fill missing runtime and normalize stored values for channel announcements."""
    runtime = movie_doc.get("runtime")
    if not runtime or str(runtime).strip().upper() in ("N/A", "NONE"):
        try:
            details = await get_movie_detailsx(base_name) or {}
            runtime = details.get("runtime")
            if not runtime:
                imdb_details = await get_movie_details(base_name) or {}
                runtime = imdb_details.get("runtime")
        except Exception as runtime_error:
            logger.warning("Could not fetch runtime for %s: %s", base_name, runtime_error)
    formatted_runtime = format_runtime(runtime)
    movie_doc["runtime"] = formatted_runtime
    try:
        await db.movie_updates.update_one(
            {"_id": base_name},
            {"$set": {"runtime": formatted_runtime}}
        )
    except Exception as save_error:
        logger.warning("Could not save formatted runtime for %s: %s", base_name, save_error)
    return formatted_runtime


async def send_movie_update(client, base_name):
    max_retries = 3
    for attempt in range(max_retries):
        try:
            movie_doc = await db.movie_updates.find_one({"_id": base_name})
            if not movie_doc:
                return None

            await _ensure_movie_runtime(movie_doc, base_name)
            await _refresh_imdb_rating(movie_doc, base_name)
            text = generate_movie_message(movie_doc, base_name)
            buttons = InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    'ɢᴇᴛ ғɪʟᴇs',
                    url=f"https://t.me/{temp.U_NAME}?start=getfile-{base_name.replace(' ', '-')}",
                    style=enums.ButtonStyle.DANGER
                )
            ]])
            artwork_url = await _get_movie_artwork(movie_doc, base_name)
            thumbnail = await _make_channel_thumbnail(
                artwork_url,
                base_name,
                movie_doc.get("year"),
                movie_doc.get("genres", "")
            )
            if thumbnail:
                msg = await client.send_photo(
                    chat_id=MOVIE_UPDATE_CHANNEL,
                    photo=thumbnail,
                    caption=text,
                    reply_markup=buttons,
                    parse_mode=enums.ParseMode.HTML
                )
                is_photo = True
            else:
                msg = await client.send_message(
                    chat_id=MOVIE_UPDATE_CHANNEL,
                    text=text,
                    reply_markup=buttons,
                    parse_mode=enums.ParseMode.HTML,
                    disable_web_page_preview=True
                )
                is_photo = False

            await db.movie_updates.update_one(
                {"_id": base_name},
                {"$set": {"message_id": msg.id, "is_photo": is_photo}}
            )
            return msg
        except FloodWait as e:
            await asyncio.sleep(e.value + 2)
        except Exception as e:
            logger.error(f"Failed to send movie update for {base_name}: {e}", exc_info=True)
            break
    return None


async def update_movie_message(client, base_name):
    try:
        movie_doc = await db.movie_updates.find_one({"_id": base_name})
        if not movie_doc:
            return

        await _ensure_movie_runtime(movie_doc, base_name)
        await _refresh_imdb_rating(movie_doc, base_name)
        text = generate_movie_message(movie_doc, base_name)
        buttons = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                'ɢᴇᴛ ғɪʟᴇs',
                url=f"https://t.me/{temp.U_NAME}?start=getfile-{base_name.replace(' ', '-')}",
                style=enums.ButtonStyle.DANGER
            )
        ]])

        message_id = movie_doc.get("message_id")
        is_photo = movie_doc.get("is_photo", False)

        if not message_id:
            await send_movie_update(client, base_name)
            return

        try:
            if is_photo:
                artwork_url = await _get_movie_artwork(movie_doc, base_name)
                thumbnail = await _make_channel_thumbnail(
                    artwork_url,
                    base_name,
                    movie_doc.get("year"),
                    movie_doc.get("genres", "")
                )
                if thumbnail:
                    await client.edit_message_media(
                        chat_id=MOVIE_UPDATE_CHANNEL,
                        message_id=message_id,
                        media=InputMediaPhoto(
                            media=thumbnail,
                            caption=text,
                            parse_mode=enums.ParseMode.HTML
                        ),
                        reply_markup=buttons
                    )
                else:
                    await client.delete_messages(MOVIE_UPDATE_CHANNEL, message_id)
                    msg = await client.send_message(
                        chat_id=MOVIE_UPDATE_CHANNEL,
                        text=text,
                        reply_markup=buttons,
                        parse_mode=enums.ParseMode.HTML,
                        disable_web_page_preview=True
                    )
                    await db.movie_updates.update_one(
                        {"_id": base_name},
                        {"$set": {"message_id": msg.id, "is_photo": False}}
                    )
            else:
                # Older announcements were text-only. Replace the old one with
                # the new thumbnail post so the channel still has one active post.
                await client.delete_messages(MOVIE_UPDATE_CHANNEL, message_id)
                await db.movie_updates.update_one(
                    {"_id": base_name},
                    {"$set": {"message_id": None, "is_photo": False}}
                )
                await send_movie_update(client, base_name)
            return
        except MessageNotModified:
            return
        except MessageIdInvalid as e:
            logger.info("Old movie announcement %s is missing; creating a fresh post: %s", message_id, e)
            await db.movie_updates.update_one(
                {"_id": base_name},
                {"$set": {"message_id": None, "is_photo": False}}
            )
            await send_movie_update(client, base_name)
            return
        except Exception as e:
            logger.error("Could not edit movie announcement %s for %s: %s", message_id, base_name, e)
            return
    except Exception as e:
        logger.error(f"Failed to update movie message for {base_name}: {e}", exc_info=True)

def generate_movie_message(movie_doc, base_name):
    all_qualities = set()
    all_languages = set()
    all_ott_platforms = set()
    all_tags = set()
    episodes_by_season = defaultdict(set)

    for file in movie_doc["files"]:
        if file["quality"] != "N/A":
            all_qualities.update(q.strip() for q in file["quality"].split(",") if q.strip())
        if file["language"] != "N/A":
            all_languages.update(lang.strip() for lang in file["language"].split(",") if lang.strip())
        if file["ott_platform"] != "N/A":
            platforms = [p.strip() for p in file["ott_platform"].split("|") if p.strip()]
            all_ott_platforms.update(platforms)
        if file["tag"]:
            all_tags.add(file["tag"])
        if file.get("season") and file.get("episode"):
            season = file["season"]
            episode = file["episode"]
            episodes_by_season[season].add(episode)

    primary_tag = "#SERIES" if "#SERIES" in all_tags else "#MOVIE"
    epi_block = ""
    if episodes_by_season:
        episode_lines = []
        for season, episodes in sorted(episodes_by_season.items(), key=lambda x: int(x[0])):
            singles = []
            ranges = []

            for ep in episodes:
                if "-" in ep:
                    ranges.append(ep)
                else:
                    try:
                        singles.append(int(ep))
                    except ValueError:
                        ranges.append(ep)

            singles.sort()
            collapsed = []
            start = end = None
            for num in singles:
                if start is None:
                    start = end = num
                elif num == end + 1:
                    end = num
                else:
                    collapsed.append(str(start) if start == end else f"{start}-{end}")
                    start = end = num
            if start is not None:
                collapsed.append(str(start) if start == end else f"{start}-{end}")

            all_ep_parts = collapsed + sorted(ranges, key=lambda s: int(s.split("-")[0]))
            episode_lines.append(f"S{int(season)}: {', '.join(all_ep_parts)}")

        # Keep the episode label and all season ranges on one single line.
        epi_str = " | ".join(episode_lines)
        if epi_str:
            epi_block = f"📺 ᴇᴘɪsᴏᴅᴇs : <b>{epi_str}</b>"

    genres = movie_doc.get("genres", "N/A")
    # Normalize existing database records too: quality labels are uppercase.
    all_qualities = {q.strip().upper() for q in all_qualities if q.strip()}
    quality_str = ", ".join(sorted(all_qualities)) if all_qualities else "N/A"
    language_str = ", ".join(sorted(all_languages)) if all_languages else "N/A"
    ott_str = ", ".join(sorted(all_ott_platforms)) if all_ott_platforms else "N/A"
    runtime = format_runtime(movie_doc.get("runtime"))
    rating = movie_doc.get("rating")
    try:
        r = float(rating)
        rating_text = f'<a href="{movie_doc.get("imdb_url")}"><b>{r:.1f}/10</b></a>' if 0 < r <= 10 and movie_doc.get("imdb_url") else "<b>N/A</b>"
    except (TypeError, ValueError):
        rating_text = "<b>N/A</b>"
    # Use the clean title/year parsed from the Database upload filename.
    # The title already contains the year, so don't append IMDb/TMDB year again.
    filename_display = movie_doc.get("display_title") or base_name
    year_val = "" if movie_doc.get("display_title") else str(movie_doc.get("year") or "")
    return script.MOVIE_UPDATE_NOTIFY_TXT.format(
        poster_url=movie_doc.get("poster_url", ""),
        imdb_url=movie_doc.get("imdb_url", ""),
        filename=filename_display,
        tag=primary_tag,
        year=year_val,
        genres=genres,
        ott=ott_str,
        runtime=runtime,
        quality=quality_str,
        language=language_str,
        episodes=epi_block,
        rating=rating_text,
        search_link=temp.B_LINK
)
