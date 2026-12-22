import asyncio
import mimetypes
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlparse

import aiohttp
import discord
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
# Discord file upload limit (default: 20 MB)
MAX_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "20")) * 1024 * 1024
# Request timeout in seconds
DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "120"))
# Max source size for conversion inputs (bytes). Defaults to 100 MB.
MAX_SOURCE_BYTES = int(os.environ.get("MAX_SOURCE_MB", "100")) * 1024 * 1024
# EZGIF's own upload limit is 200 MB.
EZGIF_MAX_BYTES = 200 * 1024 * 1024
EZGIF_UPLOAD_URL = "https://ezgif.com/video-to-gif"

intents = discord.Intents.default()
intents.message_content = True  # Must also be enabled in the Discord Developer Portal

client = discord.Client(intents=intents)

# Twitter/X and common embed-fix domains that we can resolve to direct media.
TWITTER_HOSTS = {
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
    "m.twitter.com",
    "x.com",
    "www.x.com",
    "mobile.x.com",
    "m.x.com",
    "fxtwitter.com",
    "www.fxtwitter.com",
    "vxtwitter.com",
    "www.vxtwitter.com",
    "fixupx.com",
    "www.fixupx.com",
    "fixvx.com",
    "www.fixvx.com",
    "g.fxtwitter.com",
    "api.fxtwitter.com",
    "twix.fixupx.com",
    "niggerfaggotx.com",
    "www.niggerfaggotx.com",
}

# Hosts that serve direct Twitter media (no special resolving needed).
TWITTER_MEDIA_HOSTS = {
    "pbs.twimg.com",
    "video.twimg.com",
    "pbs-0.twimg.com",
}


def filename_from_url(url: str, content_type: str | None = None) -> str:
    """Derive a safe filename from the URL, falling back to content type."""
    parsed = urlparse(url)
    path = unquote(parsed.path)
    name = Path(path).name.strip()
    # Strip any leftover junk
    name = name.split("?")[0].split("#")[0].strip()

    if not name or name in {".", ".."}:
        name = "download"

    # If there's no extension, try to guess one from the content type or URL params
    if "." not in name:
        ext = ""
        # Twitter image URLs often use ?format=jpg&name=large
        qs = parsed.query
        fmt_match = re.search(r"(?:^|[?&])format=([a-zA-Z0-9]+)", url)
        if fmt_match:
            fmt = fmt_match.group(1).lower()
            if fmt == "jpeg":
                fmt = "jpg"
            ext = f".{fmt}"
        if not ext and content_type:
            mime = content_type.split(";")[0].strip().lower()
            guessed = mimetypes.guess_extension(mime) or ""
            # Prefer common extensions
            if mime == "image/jpeg":
                guessed = ".jpg"
            elif mime == "audio/mpeg":
                guessed = ".mp3"
            ext = guessed
        name = name + ext

    # Keep filenames reasonable
    if len(name) > 100:
        stem = Path(name).stem[:80]
        suffix = Path(name).suffix[:20]
        name = (stem + suffix) or "download"

    # Sanitize characters that are problematic in filenames
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip("._ ") or "download"
    # Re-attach extension if sanitization stripped it oddly
    if "." not in name and content_type:
        mime = content_type.split(";")[0].strip().lower()
        ext = ".jpg" if mime == "image/jpeg" else (mimetypes.guess_extension(mime) or "")
        if ext:
            name = name + ext
    return name


def is_twitter_embed_host(host: str) -> bool:
    host = (host or "").lower()
    if host in TWITTER_HOSTS:
        return True
    # Support common fx/vx/fixup-style mirrors (including custom forks) that keep the
    # same /<user>/status/<id> path format.
    return (
        host.endswith("fxtwitter.com")
        or host.endswith("vxtwitter.com")
        or host.endswith("fixupx.com")
        or host.endswith("fixvx.com")
        or host.endswith("twixter.net")
        or host.endswith("niggerfaggotx.com")
    )


def extract_tweet_info(url: str) -> tuple[str, str] | None:
    """
    Extract (screen_name, status_id) from a Twitter/X/fixup status URL.
    Returns None if the URL is not a supported tweet URL.
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not is_twitter_embed_host(host):
        return None

    # Match /<user>/status/<id> (with optional trailing segments like /photo/1)
    m = re.search(r"/([^/]+)/status/(\d+)", parsed.path)
    if m:
        return m.group(1), m.group(2)

    # Match /i/status/<id> or /status/<id>
    m = re.search(r"(?:^|/)(?:i/)?status/(\d+)", parsed.path)
    if m:
        return "i", m.group(1)

    return None


def _collect_media_urls_from_fxtweet_payload(data: dict) -> list[str]:
    tweet = data.get("tweet") or {}
    media = tweet.get("media") or {}

    video_urls: list[str] = []
    photo_urls: list[str] = []
    seen: set[str] = set()

    def add(u: str | None, bucket: list[str]):
        if not u or not isinstance(u, str):
            return
        u = u.strip()
        if not u or u in seen:
            return
        seen.add(u)
        bucket.append(u)

    # Videos/GIFs (usually one). Prefer direct video URLs.
    for v in (media.get("videos") or []):
        if isinstance(v, dict):
            add(v.get("url"), video_urls)

    # Photos
    for p in (media.get("photos") or []):
        if isinstance(p, dict):
            add(p.get("url"), photo_urls)

    # Fallback: use 'all' if we didn't find anything above
    if not video_urls and not photo_urls:
        for item in (media.get("all") or []):
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type in {"video", "gif"}:
                add(item.get("url"), video_urls)
            elif item_type == "photo":
                add(item.get("url"), photo_urls)
            else:
                # Unknown type: guess by URL
                u = item.get("url")
                if isinstance(u, str) and ("video.twimg.com" in u or ".mp4" in u.lower()):
                    add(u, video_urls)
                else:
                    add(u, photo_urls)

    # Some shapes nest media differently
    if not video_urls and isinstance(tweet.get("video"), dict):
        add(tweet["video"].get("url"), video_urls)

    # If there are videos, return only videos (avoids duplicate thumbnail+video posts)
    if video_urls:
        return _dedupe_video_urls(video_urls)

    # Another fallback: mosaic / combined image
    if not photo_urls and isinstance(media.get("mosaic"), dict):
        mosaic = media["mosaic"].get("formats", {}) if isinstance(media["mosaic"], dict) else {}
        if isinstance(mosaic, dict):
            add(mosaic.get("jpeg"), photo_urls)

    return photo_urls


async def _fetch_fxtweet_payload(screen_name: str, status_id: str, session: aiohttp.ClientSession) -> dict | None:
    api_url = f"https://api.fxtwitter.com/{screen_name}/status/{status_id}"
    async with session.get(api_url, allow_redirects=True) as resp:
        if resp.status != 200:
            return None
        return await resp.json(content_type=None)


def _video_quality_score(url: str) -> int:
    """Higher is better. Extract resolution from common twimg video URL patterns."""
    # Examples: /vid/avc1/1280x720/..., /vid/720x1280/..., /vid/480x270/...
    m = re.search(r"/(\d{2,4})x(\d{2,4})/", url)
    if m:
        try:
            return int(m.group(1)) * int(m.group(2))
        except ValueError:
            pass
    # HLS playlists are less directly downloadable as a single file; rank lower
    if ".m3u8" in url.lower():
        return -1
    return 0


def _dedupe_video_urls(urls: list[str]) -> list[str]:
    """
    Deduplicate video URLs. If multiple variants of the same twimg video exist,
    keep only the highest-quality MP4 variant.
    """
    if not urls:
        return []

    mp4_groups: dict[str, list[str]] = {}
    others: list[str] = []
    seen_other: set[str] = set()

    for u in urls:
        if not u:
            continue
        # Group twimg video variants by the path before the resolution segment
        m = re.match(r"^(https?://video\.twimg\.com/.+?/vid/)(?:avc1/)?\d{2,4}x\d{2,4}/([^/?#]+\.mp4)(?:[?#].*)?$", u, flags=re.I)
        if m:
            key = (m.group(1) + m.group(2)).lower()
            mp4_groups.setdefault(key, []).append(u)
            continue

        # Also group by basename for other mp4-looking twimg URLs
        m2 = re.match(r"^(https?://video\.twimg\.com/.+?/)([^/?#]+\.mp4)(?:[?#].*)?$", u, flags=re.I)
        if m2:
            key = (m2.group(1) + m2.group(2)).lower()
            mp4_groups.setdefault(key, []).append(u)
            continue

        if u not in seen_other:
            seen_other.add(u)
            others.append(u)

    chosen: list[str] = []
    for _, variants in mp4_groups.items():
        best = max(variants, key=_video_quality_score)
        if best not in chosen:
            chosen.append(best)

    # If we found MP4s, prefer them and ignore m3u8 playlists (not directly uploadable as a normal video file)
    mp4s = [u for u in chosen if ".mp4" in u.lower()]
    if mp4s:
        return mp4s

    # Otherwise return non-m3u8 others first, then m3u8 as last resort
    non_m3u8 = [u for u in (chosen + others) if ".m3u8" not in u.lower()]
    if non_m3u8:
        # exact dedupe preserving order
        out = []
        seen = set()
        for u in non_m3u8:
            if u in seen:
                continue
            seen.add(u)
            out.append(u)
        return out

    out = []
    seen = set()
    for u in (chosen + others):
        if u in seen:
            continue
        seen.add(u)
        out.append(u)
    return out


async def _extract_media_from_twitter_page(url: str, session: aiohttp.ClientSession) -> list[str]:
    """Fallback: fetch the page HTML and scrape direct twitter media URLs (works for many public tweets/mirrors)."""
    async with session.get(url, allow_redirects=True) as resp:
        if resp.status != 200:
            return []
        html = await resp.text(errors="ignore")

    # Unescape common HTML entities
    html_unescaped = html.replace("&amp;", "&")

    candidates: list[str] = []

    # og/twitter meta tags (direct media links on many embed-fix mirrors)
    meta_patterns = [
        r'<meta[^>]+property=["\']og:video(?::url|:secure_url)?["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+name=["\']twitter:player:stream["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+name=["\']twitter:image(?::src)?["\'][^>]+content=["\']([^"\']+)["\']',
    ]
    for pat in meta_patterns:
        for m in re.finditer(pat, html_unescaped, flags=re.I):
            candidates.append(m.group(1))

    # Direct pbs/video.twimg.com links present in page source
    for m in re.finditer(r'https?://(?:pbs|video)\.twimg\.com/[^\s"\'<>]+', html_unescaped, flags=re.I):
        candidates.append(m.group(0))

    # Decode escaped slashes/entities in JSON blobs
    decoded = html.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
    for m in re.finditer(r'https?://(?:pbs|video)\.twimg\.com/[^\s"\'<>]+', decoded, flags=re.I):
        candidates.append(m.group(0))

    # Clean and prioritize
    cleaned: list[str] = []
    seen: set[str] = set()
    for u in candidates:
        if not u:
            continue
        u = u.strip().strip("\"'")
        u = u.replace("\\/", "/")
        if not (u.startswith("http://") or u.startswith("https://")):
            continue
        # Prefer original/large image variants when possible
        if "pbs.twimg.com/media/" in u and "name=" in u and "name=orig" not in u:
            u = re.sub(r"([?&]name=)[^&]+", r"\1orig", u)
        if u in seen:
            continue
        seen.add(u)
        cleaned.append(u)

    # Split into videos/photos
    videos_raw = [u for u in cleaned if "video.twimg.com" in u.lower() or ".mp4" in u.lower() or ".m3u8" in u.lower()]
    photos = [u for u in cleaned if "pbs.twimg.com" in u and u not in videos_raw]

    def looks_like_profile_or_thumb(u: str) -> bool:
        ul = u.lower()
        return any(x in ul for x in [
            "/profile_images/", "/profile_banners/", "/semantic_core_img/",
            "ext_tw_video_thumb", "_thumb", "/tweet_video_thumb/", "/amplify_video_thumb/",
        ])

    media_photos = [u for u in photos if not looks_like_profile_or_thumb(u)]
    videos = _dedupe_video_urls(videos_raw)

    # If we have actual video files, return only videos (avoid posting thumbnail image as a "duplicate")
    if videos:
        return videos

    # Otherwise return photos (deduped)
    out = []
    seen2 = set()
    for u in media_photos:
        if u in seen2:
            continue
        seen2.add(u)
        out.append(u)
    return out


async def resolve_twitter_media_urls(url: str, session: aiohttp.ClientSession) -> list[str]:
    """
    Resolve a Twitter/X/fxtwitter/vxtwitter/fixupx-style status URL to direct media URLs.
    Returns a list of direct media URLs. Raises ValueError on user-facing failures.
    """
    info = extract_tweet_info(url)
    if not info:
        # Not a tweet status URL (maybe a profile or something else) - fall back to direct download
        return [url]

    screen_name, status_id = info

    # 1) Try FixTweet API first (best for twitter.com/x.com/fxtwitter-style links)
    data = await _fetch_fxtweet_payload(screen_name, status_id, session)
    if not data and screen_name.lower() != "i":
        # Try generic "i" form which sometimes resolves
        data = await _fetch_fxtweet_payload("i", status_id, session)

    if data:
        urls = _collect_media_urls_from_fxtweet_payload(data)
        if urls:
            return urls

    # 2) Fallback: scrape the page itself (useful for forks/mirrors whose API path differs)
    scraped = await _extract_media_from_twitter_page(url, session)
    if scraped:
        return scraped

    # 3) Final fallback: try scraping canonical fxtwitter URL for the same status
    if screen_name.lower() != "i":
        canonical = f"https://fxtwitter.com/{screen_name}/status/{status_id}"
    else:
        canonical = f"https://fxtwitter.com/i/status/{status_id}"
    if canonical != url:
        scraped = await _extract_media_from_twitter_page(canonical, session)
        if scraped:
            return scraped

    raise ValueError(
        "Could not resolve media from that tweet link. "
        "Make sure it's a public tweet with media (and not a deleted/private post)."
    )


async def resolve_media_urls(url: str, session: aiohttp.ClientSession) -> list[str]:
    """
    Resolve a URL into one or more direct downloadable media URLs.
    - Twitter/X/fxtwitter/vxtwitter/fixupx status links -> extract media via API
    - Everything else -> return as-is
    """
    if extract_tweet_info(url):
        return await resolve_twitter_media_urls(url, session)
    return [url]


async def download_to_temp(url: str, session: aiohttp.ClientSession, max_bytes: int | None = None) -> tuple[str, str]:
    """
    Download a URL to a temporary file using the provided session.

    Returns (temp_path, filename).
    Raises ValueError for user-facing errors, aiohttp/IO errors otherwise.
    """
    async with session.get(url, allow_redirects=True) as resp:
        if resp.status != 200:
            raise ValueError(f"Download failed (HTTP {resp.status}) for: {url}")

        content_length = resp.headers.get("Content-Length")
        if content_length:
            try:
                size = int(content_length)
                limit = MAX_BYTES if max_bytes is None else max_bytes
                if size > limit:
                    size_mb = size / (1024 * 1024)
                    limit_mb = limit / (1024 * 1024)
                    raise ValueError(
                        f"File is too large ({size_mb:.1f} MB). "
                        f"Limit is {limit_mb:.0f} MB."
                    )
            except ValueError as e:
                if "too large" in str(e).lower():
                    raise
                # If Content-Length is malformed, fall through to streaming check

        content_type = resp.headers.get("Content-Type")
        mime = (content_type or "").split(";")[0].strip().lower()

        # Guard against accidentally downloading HTML pages (common when a link is a webpage, not direct media).
        # Allow HTML only if it somehow looks like a file download with an explicit filename extension.
        parsed_final = urlparse(str(resp.url))
        final_name = Path(unquote(parsed_final.path)).name
        has_ext = "." in final_name and not final_name.endswith(".")
        if mime == "text/html" and not has_ext:
            raise ValueError(
                "That link points to a web page (HTML), not a direct media file. "
                "Send a direct image/video URL, or a supported Twitter/X status link."
            )

        name = filename_from_url(str(resp.url), content_type)

        fd, tmp_path = tempfile.mkstemp(prefix="discord_dl_")
        os.close(fd)

        total = 0
        try:
            with open(tmp_path, "wb") as f:
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    total += len(chunk)
                    limit = MAX_BYTES if max_bytes is None else max_bytes
                    if total > limit:
                        raise ValueError(
                            f"File is too large to download (over {limit / (1024 * 1024):.0f} MB limit)."
                        )
                    f.write(chunk)
        except Exception:
            # Clean up partial file on error
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise

        if total == 0:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise ValueError(f"Downloaded file was empty: {url}")

        return tmp_path, name


def _extract_url_from_text(text: str) -> str | None:
    # Discord sometimes wraps URLs in angle brackets to suppress embeds: <https://...>
    for part in text.replace("\n", " ").split():
        part = part.strip().strip("<>[]")
        if part.startswith("http://") or part.startswith("https://"):
            return part
    return None


def _pick_message_attachment_url(message: discord.Message) -> str | None:
    # Prefer video/image attachments
    for att in message.attachments:
        ct = (att.content_type or "").lower()
        name = (att.filename or "").lower()
        if ct.startswith("image/") or ct.startswith("video/") or name.endswith((".gif", ".mp4", ".mov", ".webm", ".mkv", ".png", ".jpg", ".jpeg", ".webp")):
            return att.url
    if message.attachments:
        return message.attachments[0].url
    return None


def _is_tenor_gif_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return "tenor.com" in host


def _prefer_video_url(media_urls: list[str]) -> str:
    """Pick the best URL for EZGIF's video-to-gif tool (prefer a video file)."""
    video_exts = (".mp4", ".webm", ".mov", ".mkv", ".m4v", ".gif", ".avi", ".mpeg", ".mpg")
    for u in media_urls:
        low = u.lower().split("?")[0].split("#")[0]
        if "video.twimg.com" in low or low.endswith(video_exts):
            return u
    return media_urls[0]


def _ezgif_loaded_url(location: str) -> str | None:
    """Return the EZGIF preloaded conversion URL from a redirect, or None on error."""
    if not location or "err=" in location:
        return None
    loc = location.strip()
    if loc.startswith("/"):
        loc = "https://ezgif.com" + loc
    if re.search(r"ezgif\.com/(video-to-gif|maker)/ezgif-[^/?#]+\.html", loc, flags=re.I):
        return loc
    return None


async def create_ezgif_link(
    media_url: str,
    session: aiohttp.ClientSession,
    tmp_paths: list[str],
) -> str:
    """
    Load media onto EZGIF's Video to GIF page and return the direct link.

    First asks EZGIF to fetch the URL directly ("load file from URL"). If that
    fails (e.g. Discord CDN or a host blocking EZGIF), download the media here
    and upload it to EZGIF as a file instead.
    """
    err_hint = ""
    try:
        async with session.post(
            EZGIF_UPLOAD_URL,
            data={"new-image-url": media_url, "upload": "Upload file!"},
            allow_redirects=False,
        ) as resp:
            loc = resp.headers.get("Location", "")
            loaded = _ezgif_loaded_url(loc)
            if loaded:
                return loaded
            err_hint = loc or f"HTTP {resp.status}"
    except aiohttp.ClientError:
        pass

    # Fallback: upload the file itself so attachments / restricted URLs still work.
    src_path, src_name = await download_to_temp(media_url, session, max_bytes=EZGIF_MAX_BYTES)
    tmp_paths.append(src_path)

    content_type = mimetypes.guess_type(src_name)[0] or "application/octet-stream"
    with open(src_path, "rb") as f:
        form = aiohttp.FormData()
        form.add_field("new-image", f, filename=src_name, content_type=content_type)
        form.add_field("upload", "Upload file!")
        async with session.post(
            EZGIF_UPLOAD_URL,
            data=form,
            allow_redirects=False,
        ) as resp:
            loc = resp.headers.get("Location", "")
            loaded = _ezgif_loaded_url(loc)
            if loaded:
                return loaded
            err_hint = loc or f"HTTP {resp.status}"

    raise ValueError(f"EZGIF could not load that media ({err_hint}).")


@client.event
async def on_ready():
    print(f"Logged in as {client.user} (id: {client.user.id})")
    print(f"Max upload size: {MAX_BYTES / (1024 * 1024):.0f} MB per file")
    print("Ready. Use: .dl <url> | .gif <url or attachment> | .ezgif <url or attachment>")


@client.event
async def on_message(message: discord.Message):
    # Ignore own messages and other bots
    if message.author.bot:
        return

    content = (message.content or "").strip()
    lower = content.lower()

    # Help
    if lower == ".dl":
        await message.reply(
            "Usage: `.dl <url>`\n"
            "Examples:\n"
            "- `.dl https://example.com/image.png` (direct media link)\n"
            "- `.dl https://x.com/user/status/1234567890` (Twitter/X post)\n"
            "- `.dl https://fxtwitter.com/user/status/1234567890` (fx/vx/fixup link)"
        )
        return

    if lower in {".gif", ".togif"}:
        # If there's an attachment or a replied-to media message, process it; otherwise show help.
        has_attachment = bool(message.attachments)
        has_ref = bool(message.reference and getattr(message.reference, "resolved", None))
        if not (has_attachment or has_ref):
            await message.reply(
                "Usage: `.gif <url>` or attach an image/video with `.gif`\n"
                "Examples:\n"
                "- `.gif https://example.com/video.mp4`\n"
                "- `.gif https://x.com/user/status/1234567890`\n"
                "- (upload an image/video and put `.gif` in the message)\n"
                "- (reply to a message containing media with `.gif`)"
            )
            return
        # fall through to processing

    if lower == ".ezgif":
        has_attachment = bool(message.attachments)
        has_ref = bool(message.reference and getattr(message.reference, "resolved", None))
        if not (has_attachment or has_ref):
            await message.reply(
                "Usage: `.ezgif <url>` or attach media with `.ezgif`\n"
                "Loads the media onto EZGIF so you can pick the size, FPS, quality, "
                "and optimize options there.\n"
                "Examples:\n"
                "- `.ezgif https://example.com/video.mp4`\n"
                "- `.ezgif https://x.com/user/status/1234567890`\n"
                "- (upload a video/image and put `.ezgif` in the message)\n"
                "- (reply to a message containing media with `.ezgif`)"
            )
            return

    is_dl = lower.startswith(".dl ")
    is_gif = lower.startswith(".gif ") or lower.startswith(".togif ") or lower == ".gif" or lower == ".togif"
    is_ezgif = lower == ".ezgif" or lower.startswith(".ezgif ")
    # Also support ".gif" with attachment but no args handled above; handle attachment case here
    if lower.startswith(".gif") and not (lower == ".gif" or lower.startswith(".gif ")):
        # could be ".giffoo" - ignore
        is_gif = False
    if lower.startswith(".togif") and not (lower == ".togif" or lower.startswith(".togif ")):
        is_gif = False
    if lower.startswith(".ezgif") and not is_ezgif:
        is_ezgif = False

    if not (is_dl or is_gif or is_ezgif):
        return

    # Determine source URL (from message text, attachment, or replied-to message)
    url = _extract_url_from_text(content)
    if not url:
        url = _pick_message_attachment_url(message)

    # If user replied to a message containing media/link, allow using that
    if not url and message.reference and message.reference.resolved and isinstance(message.reference.resolved, discord.Message):
        ref = message.reference.resolved
        url = _extract_url_from_text(ref.content or "") or _pick_message_attachment_url(ref)

    if not url:
        if is_dl:
            await message.reply("Please provide a valid http/https URL.\nUsage: `.dl <url>`")
        else:
            await message.reply("Send a link or attach an image/video.\nUsage: `.gif <url>` (or attach media with `.gif`)")
        return

    tmp_paths: list[str] = []
    try:
        async with message.channel.typing():
            timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
            headers = {
                # Some hosts block requests without a user agent
                "User-Agent": "Mozilla/5.0 (compatible; DiscordDLBot/1.0; +https://discord.com)"
            }

            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                # Resolve the input URL to one or more direct media URLs
                try:
                    media_urls = await resolve_media_urls(url, session)
                except ValueError:
                    raise
                except Exception as e:
                    raise ValueError(f"Failed to resolve media from that link: {e}")

                if not media_urls:
                    await message.reply("No media found to process.")
                    return

                if is_ezgif:
                    ezgif_url = await create_ezgif_link(
                        _prefer_video_url(media_urls), session, tmp_paths
                    )
                    await message.reply(
                        "Your media is loaded on EZGIF — pick your size/FPS/quality, "
                        "then convert and optimize there:\n" + ezgif_url
                    )
                    return

                if is_dl:
                    # Download each media URL (dedupe just in case)
                    files: list[discord.File] = []
                    seen_urls: set[str] = set()
                    for media_url in media_urls:
                        if media_url in seen_urls:
                            continue
                        seen_urls.add(media_url)
                        tmp_path, filename = await download_to_temp(media_url, session, max_bytes=MAX_BYTES)
                        tmp_paths.append(tmp_path)
                        files.append(discord.File(tmp_path, filename=filename))

                    if not files:
                        await message.reply("No media found to upload.")
                        return

                    await message.reply(files=files)
                    return

                # .gif / .togif: use the first resolved media item
                media_url = media_urls[0]
                # Some Tenor pages resolve weirdly; if it's a page URL, try to scrape media from it
                if _is_tenor_gif_url(media_url) and not re.search(r"\.(gif|mp4|webm|mov)(?:\?|$)", media_url, re.I):
                    # Try to extract direct media from the page
                    scraped = await _extract_media_from_twitter_page(media_url, session)  # harmless; returns [] for non-twitter
                    # Fallback: simple direct-link scrape
                    if not scraped:
                        async with session.get(media_url, allow_redirects=True) as resp:
                            if resp.status == 200:
                                html = await resp.text(errors="ignore")
                                m = re.search(r'https?://[^"\']+\.(?:mp4|gif)[^"\']*', html, re.I)
                                if m:
                                    media_url = m.group(0).replace("&amp;", "&")
                    else:
                        media_url = scraped[0]

                src_path, src_name = await download_to_temp(media_url, session, max_bytes=MAX_SOURCE_BYTES)
                tmp_paths.append(src_path)

                # If it's already a GIF and small enough, just send it back.
                try:
                    src_size = os.path.getsize(src_path)
                except OSError:
                    src_size = 0
                if src_name.lower().endswith(".gif") and 0 < src_size <= MAX_BYTES:
                    await message.reply(file=discord.File(src_path, filename=src_name))
                    return

                # Convert to GIF (compressed to fit Discord limit)
                gif_path = await convert_to_gif(src_path, MAX_BYTES)
                tmp_paths.append(gif_path)

                out_name = Path(src_name).stem or "converted"
                out_name = re.sub(r"[^A-Za-z0-9._ -]+", "_", out_name).strip("._ ") or "converted"
                out_name = out_name[:80] + ".gif"

                # Final size guard
                gif_size = os.path.getsize(gif_path)
                if gif_size > MAX_BYTES:
                    raise ValueError(f"Converted GIF is still too large ({gif_size / (1024 * 1024):.1f} MB).")

                await message.reply(file=discord.File(gif_path, filename=out_name))

    except ValueError as e:
        await message.reply(str(e))
    except aiohttp.ClientError as e:
        await message.reply(f"Failed to download: {e}")
    except discord.HTTPException as e:
        await message.reply(f"Failed to upload to Discord: {e}")
    except Exception as e:
        await message.reply(f"Something went wrong: {e}")
    finally:
        for tmp_path in tmp_paths:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass


async def run_cmd(cmd: list[str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate()
    stdout = (stdout_b or b"").decode(errors="ignore")
    stderr = (stderr_b or b"").decode(errors="ignore")
    return proc.returncode, stdout, stderr


async def probe_media(path: str) -> dict:
    """Return ffprobe info (or empty dict on failure)."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration,size:stream=codec_type,width,height,avg_frame_rate,nb_frames",
        "-of", "json",
        path,
    ]
    code, out, _ = await run_cmd(cmd)
    if code != 0:
        return {}
    try:
        import json
        return json.loads(out)
    except Exception:
        return {}


def _media_kind(probe: dict, fallback_name: str = "") -> str:
    streams = probe.get("streams") or []
    has_video = any(s.get("codec_type") == "video" for s in streams)
    has_audio_only = bool(streams) and all(s.get("codec_type") == "audio" for s in streams)
    if has_audio_only:
        return "audio"
    if has_video:
        return "video"
    ext = Path(fallback_name).suffix.lower()
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}:
        return "image"
    if ext in {".gif", ".mp4", ".mov", ".webm", ".mkv", ".m4v"}:
        return "video"
    return "unknown"


def _probe_dimensions(probe: dict) -> tuple[int | None, int | None]:
    for s in probe.get("streams") or []:
        if s.get("codec_type") == "video":
            w = s.get("width")
            h = s.get("height")
            try:
                return (int(w) if w else None, int(h) if h else None)
            except ValueError:
                return (None, None)
    return (None, None)


def _probe_duration(probe: dict) -> float | None:
    fmt = probe.get("format") or {}
    dur = fmt.get("duration")
    try:
        if dur is None:
            return None
        d = float(dur)
        if d <= 0:
            return None
        return d
    except (TypeError, ValueError):
        return None


def _probe_frame_rate(probe: dict) -> float | None:
    for s in probe.get("streams") or []:
        if s.get("codec_type") == "video":
            fps = _parse_fps(s.get("avg_frame_rate")) or _parse_fps(s.get("r_frame_rate"))
            if fps and fps > 0:
                return fps
    return None


def _probe_nb_frames(probe: dict) -> int | None:
    for s in probe.get("streams") or []:
        if s.get("codec_type") == "video":
            n = s.get("nb_frames")
            try:
                if n is None:
                    continue
                v = int(float(n))
                if v > 0:
                    return v
            except (TypeError, ValueError):
                continue
    return None


def _parse_fps(value: str | None) -> float | None:
    if not value or value in {"0/0", "N/A"}:
        return None
    if "/" in value:
        num_s, den_s = value.split("/", 1)
        try:
            num = float(num_s)
            den = float(den_s)
            if den == 0:
                return None
            return num / den
        except ValueError:
            return None
    try:
        return float(value)
    except ValueError:
        return None


async def convert_to_gif(src_path: str, max_bytes: int) -> str:
    """Convert an image/video to a GIF under max_bytes. Returns output path."""
    if not shutil.which("ffmpeg"):
        raise ValueError("ffmpeg is not installed on the server, so .gif conversion is unavailable.")

    probe = await probe_media(src_path)
    kind = _media_kind(probe, src_path)
    if kind == "audio":
        raise ValueError("That file looks like audio-only. Send an image or video to convert to GIF.")

    src_w, src_h = _probe_dimensions(probe)
    duration = _probe_duration(probe)
    src_fps = _probe_frame_rate(probe)
    nb_frames = _probe_nb_frames(probe)

    # Estimate frame count to decide how aggressive to be with resolution/fps.
    est_frames = None
    if nb_frames:
        est_frames = float(nb_frames)
    elif duration and src_fps:
        est_frames = duration * min(src_fps, 60.0)
    elif duration:
        est_frames = duration * 15.0  # conservative guess

    max_dim = max([v for v in [src_w, src_h] if v] or [0])

    # Base quality candidates (higher = better looking, larger file)
    width_candidates = [720, 640, 560, 480, 400, 320, 256, 224, 192, 160, 128]
    if max_dim:
        width_candidates = [w for w in width_candidates if w <= max_dim] + [160, 128]

    # For long/high-frame-count clips, prefer lowering resolution first so motion stays smoother.
    # (Lower res reduces size a lot; keeping reasonable FPS avoids choppy playback.)
    if (duration and duration > 10) or (est_frames and est_frames > 180):
        width_candidates = [w for w in width_candidates if w <= 560]
    if (duration and duration > 20) or (est_frames and est_frames > 360):
        width_candidates = [w for w in width_candidates if w <= 480]
    if (duration and duration > 35) or (est_frames and est_frames > 700):
        width_candidates = [w for w in width_candidates if w <= 400]
    if (duration and duration > 60) or (est_frames and est_frames > 1200):
        width_candidates = [w for w in width_candidates if w <= 320]

    # Dedupe widths preserving order
    seen = set()
    widths = []
    for w in width_candidates:
        if w in seen or w <= 0:
            continue
        seen.add(w)
        widths.append(w)
    if not widths:
        widths = [480, 320, 256, 192, 160]

    # FPS candidates: keep motion smooth when possible, but cap for very long clips.
    fps_candidates = [15, 12, 10, 8]
    if duration and duration > 20:
        fps_candidates = [12, 10, 8, 6]
    if duration and duration > 45:
        fps_candidates = [10, 8, 6, 5]
    if duration and duration > 90:
        fps_candidates = [8, 6, 5, 4]

    # Build attempts. For high frame counts, try lower widths before dropping FPS too far.
    attempts: list[tuple[int, int, int]] = []  # (width, fps, colors)
    color_candidates = [256, 128, 96, 64]

    def add_attempt(width: int, fps: int, colors: int = 256):
        attempts.append((width, fps, colors))

    if est_frames and est_frames > 500:
        # Smoothness-first pass: keep fps, shrink resolution.
        for fps in fps_candidates[:3]:
            for w in widths:
                add_attempt(w, fps, 256)
        # Then reduce colors/fps more aggressively.
        for fps in fps_candidates[1:]:
            for w in widths:
                add_attempt(w, fps, 128)
        for fps in fps_candidates[2:]:
            for w in widths[2:]:
                add_attempt(w, fps, 64)
    else:
        # Balanced pass: try decent sizes first, then step down.
        for w in widths:
            for fps in fps_candidates:
                add_attempt(w, fps, 256)
        for w in widths[2:]:
            for fps in fps_candidates[1:]:
                add_attempt(w, fps, 128)

    # Dedupe attempts preserving order
    deduped: list[tuple[int, int, int]] = []
    seen = set()
    for item in attempts:
        if item in seen:
            continue
        seen.add(item)
        deduped.append(item)
    attempts = deduped[:28]  # cap attempts to limit CPU time

    for i, (width, fps, colors) in enumerate(attempts, start=1):
        fd, out_path = tempfile.mkstemp(prefix="discord_gif_", suffix=".gif")
        os.close(fd)

        palette = f"palettegen=stats_mode=diff:max_colors={colors}"
        vf = (
            f"fps={fps},scale={width}:-1:flags=lanczos,"
            f"split[s0][s1];[s0]{palette}[p];[s1][p]paletteuse=dither=bayer:bayer_scale=5"
        )
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-y",
            "-i", src_path,
            "-vf", vf,
            "-loop", "0",
            out_path,
        ]
        code, _, err = await run_cmd(cmd)
        if code != 0:
            try:
                os.remove(out_path)
            except OSError:
                pass
            if i == len(attempts):
                raise ValueError(f"Failed to convert media to GIF: {err.strip() or 'ffmpeg error'}")
            continue

        size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
        if 0 < size <= max_bytes:
            return out_path

        try:
            os.remove(out_path)
        except OSError:
            pass

    # Last-resort tiny encode
    fd, out_path = tempfile.mkstemp(prefix="discord_gif_", suffix=".gif")
    os.close(fd)
    vf = "fps=5,scale=128:-1:flags=lanczos,split[s0][s1];[s0]palettegen=max_colors=64[p];[s1][p]paletteuse=dither=bayer:bayer_scale=5"
    code, _, err = await run_cmd(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", src_path, "-vf", vf, "-loop", "0", out_path])
    if code == 0 and os.path.exists(out_path) and 0 < os.path.getsize(out_path) <= max_bytes:
        return out_path
    try:
        if os.path.exists(out_path):
            os.remove(out_path)
    except OSError:
        pass
    raise ValueError(f"Could not make a GIF under {max_bytes / (1024 * 1024):.0f} MB. Try a shorter/smaller clip.")


def main():
    if not TOKEN:
        raise SystemExit(
            "Missing DISCORD_TOKEN.\n"
            "1. Copy .env.example to .env\n"
            "2. Put your bot token in .env\n"
            "3. Run the bot again"
        )
    client.run(TOKEN)


if __name__ == "__main__":
    main()
