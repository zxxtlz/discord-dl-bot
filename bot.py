import mimetypes
import os
import re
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


async def download_to_temp(url: str, session: aiohttp.ClientSession) -> tuple[str, str]:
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
                if size > MAX_BYTES:
                    size_mb = size / (1024 * 1024)
                    limit_mb = MAX_BYTES / (1024 * 1024)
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
                    if total > MAX_BYTES:
                        raise ValueError(
                            f"File is too large (over {MAX_BYTES / (1024 * 1024):.0f} MB limit)."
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


@client.event
async def on_ready():
    print(f"Logged in as {client.user} (id: {client.user.id})")
    print(f"Max upload size: {MAX_BYTES / (1024 * 1024):.0f} MB per file")
    print("Ready. Use: .dl <url>")


@client.event
async def on_message(message: discord.Message):
    # Ignore own messages and other bots
    if message.author.bot:
        return

    content = message.content.strip()

    # Support ".dl <url>" (and also just ".dl" for help)
    if content.lower() == ".dl":
        await message.reply(
            "Usage: `.dl <url>`\n"
            "Examples:\n"
            "- `.dl https://example.com/image.png` (direct media link)\n"
            "- `.dl https://x.com/user/status/1234567890` (Twitter/X post)\n"
            "- `.dl https://fxtwitter.com/user/status/1234567890` (fx/vx/fixup link)"
        )
        return

    if not content.lower().startswith(".dl "):
        return

    url = content[4:].strip()
    # Discord sometimes wraps URLs in angle brackets to suppress embeds: <https://...>
    if url.startswith("<") and url.endswith(">"):
        url = url[1:-1].strip()

    # If the message contains extra text, try to pick the first URL-like token
    if " " in url:
        for part in url.split():
            if part.startswith("http://") or part.startswith("https://"):
                url = part.strip("<>")
                break

    if not (url.startswith("http://") or url.startswith("https://")):
        await message.reply("Please provide a valid http/https URL.\nUsage: `.dl <url>`")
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
                    # Re-raise user-facing errors as-is
                    raise
                except Exception as e:
                    raise ValueError(f"Failed to resolve media from that link: {e}")

                # Download each media URL (dedupe just in case)
                files: list[discord.File] = []
                seen_urls: set[str] = set()
                for media_url in media_urls:
                    if media_url in seen_urls:
                        continue
                    seen_urls.add(media_url)
                    tmp_path, filename = await download_to_temp(media_url, session)
                    tmp_paths.append(tmp_path)
                    files.append(discord.File(tmp_path, filename=filename))

                if not files:
                    await message.reply("No media found to upload.")
                    return

                # Discord allows multiple attachments in one message (within size limits).
                await message.reply(files=files)

    except ValueError as e:
        # User-facing errors (bad URL, too large, etc.)
        await message.reply(str(e))
    except aiohttp.ClientError as e:
        await message.reply(f"Failed to download: {e}")
    except discord.HTTPException as e:
        # Common case: total payload too large or other upload issue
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
