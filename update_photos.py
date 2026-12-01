"""Build the Windows works feed from one explicitly selected public VK album.

No live request is made unless a positive request budget is supplied.  Offline
samples never read credentials and are suitable for CI and integration checks.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


ROOT = Path(__file__).resolve().parent
OWNER_ID = -54267287
ALBUM_ID = 311340645
ALBUM_URL = "https://vk.ru/album-54267287_311340645"
API_HOST = "vk-scraper-v2.p.rapidapi.com"
API_URL = f"https://{API_HOST}/api/photos/album"
PAGE_SIZE = 100
MAX_REQUEST_BUDGET = 5
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MAX_SAFE_INTEGER = 9007199254740991
EARLIEST_LIVE_DATE = date(2026, 12, 7)
DEFAULT_OUTPUT = ROOT / "feeds" / "windows-works.json"
DEFAULT_ASSET_DIRECTORY = ROOT / "photos" / "windows-works"
ASSET_BASE_URL = "https://raw.githubusercontent.com/newromale-bit/vk-clips-tilda/main/photos/windows-works/"
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_ALBUM_BYTES = 128 * 1024 * 1024
MANAGED_ASSET_NAME = re.compile(r"[1-9][0-9]*-[0-9a-f]{64}\.(?:jpg|png|webp)\Z")


class InvalidResponse(ValueError):
    """The provider response cannot safely replace the existing feed."""


class IncompleteAlbum(InvalidResponse):
    """The complete album was not obtained within the allowed request budget."""


class ConfigurationError(ValueError):
    """Live fetching is not explicitly enabled or is incorrectly configured."""


class InvalidImage(InvalidResponse):
    """An image could not be cached safely; keep the previous gallery."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward the RapidAPI secret to a redirect destination.
        return None


def positive_integer(value):
    return type(value) is int and 0 < value <= MAX_SAFE_INTEGER


def media_url(value):
    """Accept only the VK image CDN already observed in this integration."""
    if not isinstance(value, str) or not value or len(value) > 8192:
        raise InvalidResponse("Invalid image URL")
    if any(character.isspace() or ord(character) < 32 for character in value):
        raise InvalidResponse("Invalid image URL")
    parsed = urlsplit(value)
    hostname = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
        or parsed.fragment
        or parsed.path in {"", "/"}
        or not (hostname == "userapi.com" or hostname.endswith(".userapi.com"))
    ):
        raise InvalidResponse("Unapproved image URL")
    return value


def image_size(item):
    if not isinstance(item, dict):
        raise InvalidResponse("Invalid image size")
    width, height = item.get("width"), item.get("height")
    if not positive_integer(width) or not positive_integer(height):
        raise InvalidResponse("Missing image dimensions")
    if width > 100000 or height > 100000:
        raise InvalidResponse("Invalid image dimensions")
    return {"url": media_url(item.get("url")), "width": width, "height": height}


def normalize_photo(item):
    if not isinstance(item, dict):
        raise InvalidResponse("Invalid photo")
    if (
        type(item.get("owner_id")) is not int
        or item["owner_id"] != OWNER_ID
        or type(item.get("album_id")) is not int
        or item["album_id"] != ALBUM_ID
        or not positive_integer(item.get("id"))
    ):
        raise InvalidResponse("Photo is not from the selected album")

    sizes = item.get("sizes")
    if sizes is None:
        sizes = item.get("images")
    if not isinstance(sizes, list) or not sizes or len(sizes) > 100:
        raise InvalidResponse("Photo has no usable sizes")
    sizes = [image_size(size) for size in sizes]
    full = max(sizes, key=lambda size: size["width"] * size["height"])
    thumbnail_candidates = [size for size in sizes if max(size["width"], size["height"]) >= 480]
    thumbnail = min(
        thumbnail_candidates, key=lambda size: size["width"] * size["height"]
    ) if thumbnail_candidates else full

    caption = item.get("text", "")
    if not isinstance(caption, str):
        raise InvalidResponse("Invalid photo caption")
    # Text remains text. The consumer must insert it via textContent, not HTML.
    caption = "".join(character for character in caption if ord(character) >= 32 or character in "\n\t")[:1000]
    return {
        "id": item["id"],
        "owner_id": OWNER_ID,
        "album_id": ALBUM_ID,
        "thumbnail_url": thumbnail["url"],
        "url": full["url"],
        "width": full["width"],
        "height": full["height"],
        "text": caption,
        "vk_url": f"https://vk.ru/photo{OWNER_ID}_{item['id']}",
    }


def normalize_page(payload):
    if not isinstance(payload, dict) or payload.get("status") != "success" or payload.get("error"):
        raise InvalidResponse("Provider reported an unsuccessful response")
    if "code" in payload and (type(payload["code"]) is not int or payload["code"] != 200):
        raise InvalidResponse("Provider reported an unsuccessful code")
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("items"), list):
        raise InvalidResponse("Missing album items")
    if len(data["items"]) > PAGE_SIZE:
        raise InvalidResponse("Page exceeds the requested size")
    total = data.get("count")
    if total is not None and (type(total) is not int or total < 0 or total > MAX_SAFE_INTEGER):
        raise InvalidResponse("Invalid album count")
    photos = [normalize_photo(item) for item in data["items"]]
    return photos, total


def collect_photos(fetch_page, request_budget):
    """Fetch only complete snapshots; a failed/partial snapshot is never written.

    A short page with a matching declared total completes a snapshot. A full
    page always needs the next page, even if count equals 100: this avoids
    mistaking a page count for an album total. Without a declared total, an
    empty subsequent page confirms the end. Every attempted call consumes one
    unit, and there are no retries.
    """
    if type(request_budget) is not int or not 1 <= request_budget <= MAX_REQUEST_BUDGET:
        raise ConfigurationError("A request budget between 1 and 5 is required")
    photos = []
    identifiers = set()
    declared_total = None
    for request_index in range(request_budget):
        page, total = normalize_page(fetch_page(request_index * PAGE_SIZE, PAGE_SIZE))
        if total is not None:
            if declared_total is not None and total != declared_total:
                raise IncompleteAlbum("Album count changed during pagination")
            declared_total = total
        for photo in page:
            if photo["id"] in identifiers:
                raise IncompleteAlbum("Duplicate photo ID during pagination")
            identifiers.add(photo["id"])
            photos.append(photo)
        if declared_total is not None and len(photos) > declared_total:
            raise IncompleteAlbum("More photos than the declared album total")
        if not page:
            if declared_total is not None and len(photos) != declared_total:
                raise IncompleteAlbum("Album ended before its declared total")
            return photos
        if len(page) < PAGE_SIZE and declared_total is not None:
            if len(photos) != declared_total:
                raise IncompleteAlbum("Short page does not match the album total")
            return photos
    raise IncompleteAlbum("Request budget reached before the album was complete")


def request_payload(offset, count):
    # The host, album and owner cannot be redirected by arguments or responses.
    key = os.environ.get("RAPIDAPI_KEY", "")
    if not key:
        raise ConfigurationError("RAPIDAPI_KEY is missing")
    url = API_URL + "?" + urlencode({
        "owner_id": OWNER_ID,
        "album_id": ALBUM_ID,
        "count": count,
        "offset": offset,
    })
    request = Request(url, headers={
        "X-RapidAPI-Host": API_HOST,
        "X-RapidAPI-Key": key,
        "Accept": "application/json",
    })
    with build_opener(NoRedirect).open(request, timeout=45) as response:
        if response.status != 200:
            raise InvalidResponse("Unexpected HTTP status")
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise InvalidResponse("API response exceeds size limit")
        return json.loads(body)


def image_extension(content):
    """Check a bounded raster-file signature; HTML and SVG are never stored."""
    if not isinstance(content, bytes) or not 12 <= len(content) <= MAX_IMAGE_BYTES:
        raise InvalidImage("Invalid image size")
    if content.startswith(b"\xff\xd8\xff") and b"\xff\xd9" in content[-64:]:
        return "jpg"
    if content.startswith(b"\x89PNG\r\n\x1a\n") and content[-12:-8] == b"\x00\x00\x00\x00" and content[-8:-4] == b"IEND":
        return "png"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP" and int.from_bytes(content[4:8], "little") + 8 == len(content):
        return "webp"
    raise InvalidImage("Unsupported or truncated raster image")


def download_image(url):
    """Download a public CDN image without the RapidAPI secret or retries.

    These are image-CDN requests, not extra RapidAPI requests. No cookies or
    authentication are carried from the API request to the image host.
    """
    request = Request(media_url(url), headers={
        "Accept": "image/jpeg,image/png,image/webp",
    })
    with build_opener(NoRedirect).open(request, timeout=30) as response:
        if response.status != 200:
            raise InvalidImage("Unexpected image HTTP status")
        content = response.read(MAX_IMAGE_BYTES + 1)
        extension = image_extension(content)
        declared_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        expected_types = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
        if declared_type and declared_type != expected_types[extension]:
            raise InvalidImage("Image content type does not match the file")
        return content


def make_feed(photos):
    return {
        "version": 1,
        "owner_id": OWNER_ID,
        "album_id": ALBUM_ID,
        "album_url": ALBUM_URL,
        "title": "Наши работы",
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "photos": photos,
    }


def save_feed(destination, feed):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent,
            prefix=destination.name + ".", suffix=".tmp", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            json.dump(feed, temporary, ensure_ascii=False, indent=2)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        temporary_path.replace(destination)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def previous_asset_names(destination):
    """Keep one previous generation for cached JSON still served to visitors."""
    try:
        destination = Path(destination)
        if destination.stat().st_size > MAX_RESPONSE_BYTES:
            return set()
        previous = json.loads(destination.read_text(encoding="utf-8"))
        if not isinstance(previous, dict) or previous.get("owner_id") != OWNER_ID or previous.get("album_id") != ALBUM_ID:
            return set()
        photos = previous.get("photos")
        if not isinstance(photos, list) or len(photos) > MAX_REQUEST_BUDGET * PAGE_SIZE:
            return set()
        names = set()
        for item in photos:
            if not isinstance(item, dict):
                continue
            for field in ("url", "thumbnail_url"):
                url = item.get(field)
                if isinstance(url, str) and url.startswith(ASSET_BASE_URL):
                    name = url[len(ASSET_BASE_URL):]
                    if MANAGED_ASSET_NAME.fullmatch(name):
                        names.add(name)
        return names
    except (OSError, UnicodeError, ValueError):
        return set()


def cache_and_save_feed(destination, feed, asset_directory, fetch_image=download_image):
    """Prepare every image before publishing the new JSON snapshot.

    Image names include the complete content hash, so replacing a gallery
    cannot overwrite an unrelated previous image. One previous generation is
    retained for cached JSON; older files are removed only after the new feed
    was written successfully. The workflow must commit the JSON and this asset
    directory together in one commit.
    """
    destination = Path(destination)
    asset_directory = Path(asset_directory)
    asset_directory.parent.mkdir(parents=True, exist_ok=True)
    cached_feed = dict(feed)
    cached_feed["photos"] = [dict(photo) for photo in feed["photos"]]
    previous_names = previous_asset_names(destination)
    kept_names = set()
    downloaded = {}
    total_bytes = 0
    stored_bytes = 0
    created_paths = []

    with tempfile.TemporaryDirectory(prefix=".windows-works-", dir=asset_directory.parent) as staging_name:
        staging = Path(staging_name)
        for photo in cached_feed["photos"]:
            for field in ("url", "thumbnail_url"):
                source_url = media_url(photo[field])
                if source_url not in downloaded:
                    content = fetch_image(source_url)
                    extension = image_extension(content)
                    total_bytes += len(content)
                    if total_bytes > MAX_ALBUM_BYTES:
                        raise InvalidImage("Album image download exceeds the batch limit")
                    downloaded[source_url] = (content, extension, hashlib.sha256(content).hexdigest())
                content, extension, digest = downloaded[source_url]
                filename = f"{photo['id']}-{digest}.{extension}"
                if filename not in kept_names:
                    stored_bytes += len(content)
                    if stored_bytes > MAX_ALBUM_BYTES:
                        raise InvalidImage("Album cache exceeds the batch limit")
                kept_names.add(filename)
                staged_path = staging / filename
                if not staged_path.exists():
                    staged_path.write_bytes(content)
                photo[field] = ASSET_BASE_URL + filename

        asset_directory.mkdir(parents=True, exist_ok=True)
        # Git cannot track an empty directory; keep the path stageable even
        # when a successful empty album removes its last managed image.
        (asset_directory / ".gitkeep").touch(exist_ok=True)
        try:
            for staged_path in staging.iterdir():
                target = asset_directory / staged_path.name
                if target.is_file() and target.read_bytes() == staged_path.read_bytes():
                    continue
                existed = target.exists()
                staged_path.replace(target)
                if not existed:
                    created_paths.append(target)
            save_feed(destination, cached_feed)
        except BaseException:
            # Previous referenced files have not been removed. Discard only
            # this attempt's new unreferenced files if publication failed.
            for path in created_paths:
                path.unlink(missing_ok=True)
            raise

    cleanup_failed = False
    retained_names = kept_names | previous_names
    for path in asset_directory.iterdir():
        if path.name not in retained_names and MANAGED_ASSET_NAME.fullmatch(path.name) and path.is_file():
            try:
                path.unlink()
            except OSError:
                cleanup_failed = True
    if cleanup_failed:
        print("Photo feed saved; some unreferenced cache files could not be removed.", file=sys.stderr)


def update_feed(fetch_page, request_budget, destination, *, cache_images=False, asset_directory=DEFAULT_ASSET_DIRECTORY, fetch_image=None):
    photos = collect_photos(fetch_page, request_budget)
    feed = make_feed(photos)
    if cache_images:
        cache_and_save_feed(destination, feed, asset_directory, fetch_image or download_image)
    else:
        save_feed(destination, feed)
    return len(photos)


def today_utc():
    return datetime.now(timezone.utc).date()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", type=Path, action="append", help="Saved API response; repeat for subsequent pages. No network or credentials.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--mirror-dir", "--asset-dir", dest="asset_directory", type=Path, default=DEFAULT_ASSET_DIRECTORY, help="Directory for stable cached images. Used only for live updates.")
    parser.add_argument("--request-budget", type=int, default=0, help="Explicit maximum live API calls, 1–5. Default 0 disables live fetching.")
    args = parser.parse_args(argv)

    if args.sample:
        if len(args.sample) > MAX_REQUEST_BUDGET:
            raise ConfigurationError("Too many sample pages")
        samples = [json.loads(path.read_text(encoding="utf-8-sig")) for path in args.sample]
        count = update_feed(lambda offset, size: samples[offset // size], len(samples), args.output)
        print(f"Offline sample: {count} photos. No API request was made.")
        return 0

    if not 1 <= args.request_budget <= MAX_REQUEST_BUDGET:
        raise ConfigurationError("Live fetching is disabled without an explicit request budget")
    start_date = max(EARLIEST_LIVE_DATE, date.fromisoformat(os.environ.get("PHOTOS_START_DATE", EARLIEST_LIVE_DATE.isoformat())))
    if today_utc() < start_date:
        print(f"Photo updates start on {start_date.isoformat()}. No API request was made.")
        return 0
    count = update_feed(request_payload, args.request_budget, args.output, cache_images=True, asset_directory=args.asset_directory)
    print(f"Selected works album: {count} photos saved.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except HTTPError as exc:
        sys.exit(f"Source HTTP {exc.code}. Previous photo feed kept; no retry made.")
    except (URLError, TimeoutError):
        sys.exit("A required data or image source could not be reached. Previous photo feed kept; no retry made.")
    except ConfigurationError:
        sys.exit("Photo update is disabled or misconfigured. No replacement was written.")
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, UnicodeError):
        sys.exit("Invalid or incomplete album response. Previous photo feed kept.")
    except OSError:
        sys.exit("Photo feed could not be saved. Existing destination was not intentionally changed.")
