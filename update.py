import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

GROUPS = {"windows": 54267287, "zaga": 211032276}
ROOT = Path(__file__).resolve().parent


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_payload(group):
    endpoint = urlsplit(os.environ["RAPIDAPI_CLIPS_URL"])
    if (
        endpoint.scheme != "https"
        or not re.fullmatch(r"[a-z0-9-]+\.p\.rapidapi\.com", endpoint.netloc)
        or endpoint.path in {"", "/"}
        or endpoint.fragment
    ):
        raise ValueError("Expected the HTTPS RapidAPI endpoint for Get Community Clips")

    known_ids = {str(value) for value in GROUPS.values()}
    segments = endpoint.path.split("/")
    matches = [i for i, segment in enumerate(segments) if segment == "{group_id}" or segment in known_ids]
    if len(matches) != 1:
        raise ValueError("Expected a known group ID or {group_id} in the endpoint path")
    segments[matches[0]] = str(group)
    url = urlunsplit(endpoint._replace(path="/".join(segments)))
    request = Request(url, headers={
        "X-RapidAPI-Host": endpoint.netloc,
        "X-RapidAPI-Key": os.environ["RAPIDAPI_KEY"],
        "Accept": "application/json",
    })
    with build_opener(NoRedirect).open(request, timeout=45) as response:
        return json.load(response)


def normalize(payload, group):
    if payload.get("status") != "success" or payload.get("code") != 200:
        raise ValueError("Provider returned an unsuccessful response")

    def published_at(item):
        value = item.get("date")
        return value if isinstance(value, int) else 0

    clips = {}
    for item in sorted(payload["data"]["items"], key=published_at, reverse=True):
        if item.get("type") != "short_video" or item.get("owner_id") != -group:
            continue
        clip_id = item.get("id")
        if type(clip_id) is not int or clip_id <= 0 or clip_id in clips:
            continue
        player = urlsplit(item.get("player") or "")
        query = parse_qs(player.query)
        embed_hash = query.get("hash", [""])[0]
        if (
            player.scheme != "https"
            or player.netloc not in {"vk.com", "vk.ru"}
            or player.path != "/video_ext.php"
            or query.get("oid") != [f"-{group}"]
            or query.get("id") != [str(clip_id)]
            or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", embed_hash)
        ):
            continue
        clips[clip_id] = {"id": clip_id, "hash": embed_hash}
        if len(clips) == 3:
            break
    if not clips:
        raise ValueError("No embeddable clips for this community")
    return {"group": group, "clips": list(clips.values())}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("site", choices=GROUPS)
    parser.add_argument("--sample", type=Path, help="Read a saved API response without any network call")
    args = parser.parse_args()
    if args.sample is None:
        first_day = date.fromisoformat(os.environ["CLIPS_START_DATE"])
        if datetime.now(timezone.utc).date() < first_day:
            print("Schedule starts after the configured date.")
            return

    group = GROUPS[args.site]
    payload = json.loads(args.sample.read_text(encoding="utf-8-sig")) if args.sample else request_payload(group)
    feed = normalize(payload, group)
    destination = ROOT / "feeds" / f"{args.site}.json"
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(json.dumps(feed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(destination)
    print(f"{args.site}: {len(feed['clips'])} clips")


if __name__ == "__main__":
    try:
        main()
    except HTTPError as exc:
        sys.exit(f"RapidAPI HTTP {exc.code}. Previous feed kept.")
    except (URLError, TimeoutError):
        sys.exit("RapidAPI could not be reached. Previous feed kept.")
    except (KeyError, ValueError, TypeError, AttributeError):
        sys.exit("Incomplete configuration or invalid API response. Previous feed kept.")
