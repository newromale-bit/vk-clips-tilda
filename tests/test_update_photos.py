"""Offline integration safeguards. All image URLs below are synthetic fixtures."""

import io
import json
import os
import struct
import subprocess
import tempfile
import unittest
import zlib
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import update_photos as subject


def photo(identifier=457239409):
    return {
        "id": identifier,
        "owner_id": subject.OWNER_ID,
        "album_id": subject.ALBUM_ID,
        "text": "Работа из выбранного альбома",
        "sizes": [
            {"url": f"https://sun9-1.userapi.com/test/{identifier}-small.jpg", "width": 130, "height": 97},
            {"url": f"https://sun9-1.userapi.com/test/{identifier}-medium.jpg", "width": 604, "height": 453},
            {"url": f"https://sun9-1.userapi.com/test/{identifier}-large.jpg", "width": 1600, "height": 1200},
        ],
    }


def response(items, count=None):
    data = {"items": items}
    if count is not None:
        data["count"] = count
    return {"status": "success", "code": 200, "data": data}


def png_image(red=0, green=0, blue=0):
    """Produce a real 1×1 RGB PNG fixture without external dependencies."""
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(bytes([0, red, green, blue]))) + chunk(b"IEND", b"")


class AlbumResponseTests(unittest.TestCase):
    def test_complete_40_photos_uses_one_request_and_selects_sizes(self):
        fetch = Mock(return_value=response([photo(457239409 + i) for i in range(40)], 40))
        result = subject.collect_photos(fetch, 1)
        self.assertEqual(len(result), 40)
        fetch.assert_called_once_with(0, 100)
        self.assertTrue(result[0]["url"].endswith("-large.jpg"))
        self.assertTrue(result[0]["thumbnail_url"].endswith("-medium.jpg"))
        self.assertEqual(result[0]["vk_url"], "https://vk.ru/photo-54267287_457239409")
        self.assertEqual((result[0]["width"], result[0]["height"]), (1600, 1200))

    def test_only_success_envelopes_are_accepted(self):
        malformed = [
            [], {}, {"status": "error", "data": {"items": [], "count": 0}},
            {"status": "success", "error": {"code": 403}, "data": {"items": []}},
            {"status": "success", "code": 403, "data": {"items": []}},
            {"status": "success", "code": "200", "data": {"items": []}},
            {"status": "success", "data": {}},
            {"status": "success", "data": {"items": [], "count": True}},
            {"status": "success", "data": {"items": [], "error": "access denied"}},
        ]
        for payload in malformed:
            with self.subTest(payload=payload):
                with self.assertRaises(subject.InvalidResponse):
                    subject.collect_photos(lambda *_: payload, 1)

    def test_optional_code_is_accepted(self):
        payload = response([photo()], 1)
        del payload["code"]
        self.assertEqual(len(subject.collect_photos(lambda *_: payload, 1)), 1)

    def test_wrong_owner_or_album_rejects_entire_snapshot(self):
        for field, value in [("owner_id", -1), ("album_id", 311340646), ("owner_id", True), ("album_id", "311340645")]:
            invalid = photo()
            invalid[field] = value
            with self.subTest(field=field, value=value):
                with self.assertRaises(subject.InvalidResponse):
                    subject.collect_photos(lambda *_: response([invalid], 1), 1)

    def test_missing_album_id_is_not_inferred_from_the_request(self):
        invalid = photo()
        del invalid["album_id"]
        with self.assertRaises(subject.InvalidResponse):
            subject.collect_photos(lambda *_: response([invalid], 1), 1)

    def test_unapproved_or_unsafe_image_urls_are_rejected(self):
        urls = [
            "http://sun9-1.userapi.com/image.jpg",
            "https://userapi.com.evil.test/image.jpg",
            "https://userapi.com@evil.test/image.jpg",
            "https://user:password@sun9-1.userapi.com/image.jpg",
            "https://sun9-1.userapi.com:443/image.jpg",
            "https://sun9-1.userapi.com/image.jpg#fragment",
            "https://sun9-1.userapi.com/image.jpg\nheader:value",
            "data:image/png;base64,abc",
            "javascript:alert(1)",
            "https://example.test/image.jpg",
        ]
        for url in urls:
            invalid = photo()
            invalid["sizes"][0]["url"] = url
            with self.subTest(url=url):
                with self.assertRaises(subject.InvalidResponse):
                    subject.normalize_photo(invalid)

    def test_real_cdn_signed_query_is_preserved(self):
        url = "https://sun9-1.userapi.com/impg/example/picture.jpg?size=1600x1200&quality=95&sign=example"
        self.assertEqual(subject.media_url(url), url)

    def test_duplicate_photo_ids_are_not_silently_discarded(self):
        with self.assertRaises(subject.IncompleteAlbum):
            subject.collect_photos(lambda *_: response([photo(), photo()], 2), 1)

    def test_repeated_page_is_rejected(self):
        full_page = [photo(1000 + i) for i in range(100)]
        fetch = Mock(side_effect=[response(full_page, 200), response(full_page, 200)])
        with self.assertRaises(subject.IncompleteAlbum):
            subject.collect_photos(fetch, 2)
        self.assertEqual(fetch.call_count, 2)

    def test_genuinely_empty_successful_album_can_clear_the_feed(self):
        self.assertEqual(subject.collect_photos(lambda *_: response([], 0), 1), [])
        self.assertEqual(subject.collect_photos(lambda *_: response([]), 1), [])

    def test_empty_page_cannot_hide_a_nonzero_declared_total(self):
        with self.assertRaises(subject.IncompleteAlbum):
            subject.collect_photos(lambda *_: response([], 40), 1)

    def test_short_page_must_match_declared_total(self):
        with self.assertRaises(subject.IncompleteAlbum):
            subject.collect_photos(lambda *_: response([photo()], 40), 1)

    def test_without_declared_total_an_empty_page_confirms_completion(self):
        fetch = Mock(side_effect=[response([photo()]), response([])])
        self.assertEqual(len(subject.collect_photos(fetch, 2)), 1)
        self.assertEqual(fetch.call_args_list[1].args, (100, 100))

    def test_full_page_does_not_count_as_complete_even_when_total_matches(self):
        full_page = [photo(1000 + i) for i in range(100)]
        fetch = Mock(return_value=response(full_page, 100))
        with self.assertRaises(subject.IncompleteAlbum):
            subject.collect_photos(fetch, 1)
        fetch.assert_called_once()
        fetch = Mock(side_effect=[response(full_page, 100), response([], 100)])
        self.assertEqual(len(subject.collect_photos(fetch, 2)), 100)

    def test_complete_two_page_album_preserves_all_photos(self):
        first = [photo(1000 + i) for i in range(100)]
        second = [photo(1100 + i) for i in range(40)]
        fetch = Mock(side_effect=[response(first, 140), response(second, 140)])
        result = subject.collect_photos(fetch, 2)
        self.assertEqual(len(result), 140)
        self.assertEqual(fetch.call_args_list[1].args, (100, 100))

    def test_changing_album_total_rejects_snapshot(self):
        first = [photo(1000 + i) for i in range(100)]
        fetch = Mock(side_effect=[response(first, 140), response([photo(1100)], 141)])
        with self.assertRaises(subject.IncompleteAlbum):
            subject.collect_photos(fetch, 2)

    def test_request_budget_is_checked_before_network(self):
        for budget in [0, -1, 6, True, 1.5]:
            fetch = Mock()
            with self.subTest(budget=budget):
                with self.assertRaises(subject.ConfigurationError):
                    subject.collect_photos(fetch, budget)
                fetch.assert_not_called()

    def test_network_failure_is_not_retried(self):
        fetch = Mock(side_effect=URLError("fixture failure"))
        with self.assertRaises(URLError):
            subject.collect_photos(fetch, 5)
        fetch.assert_called_once()

    def test_optional_caption_and_images_field(self):
        item = photo()
        del item["text"]
        item["images"] = item.pop("sizes")
        self.assertEqual(subject.normalize_photo(item)["text"], "")


class StorageAndLiveGuardTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.destination = Path(self.directory.name) / "works.json"

    def test_invalid_or_partial_feed_never_overwrites_previous_file(self):
        previous = b'{"previous":"keep this byte for byte"}\n'
        self.destination.write_bytes(previous)
        full_page = [photo(1000 + i) for i in range(100)]
        cases = [
            response([dict(photo(), album_id=1)], 1),
            response(full_page, 140),
            {"status": "error", "data": {"items": [], "count": 0}},
        ]
        for payload in cases:
            with self.subTest(status=payload.get("status")):
                with self.assertRaises(subject.InvalidResponse):
                    subject.update_feed(lambda *_: payload, 1, self.destination)
                self.assertEqual(self.destination.read_bytes(), previous)
                self.assertEqual(list(self.destination.parent.glob("*.tmp")), [])

    def test_successful_empty_album_replaces_previous_feed(self):
        self.destination.write_text('{"photos":["old"]}')
        subject.update_feed(lambda *_: response([], 0), 1, self.destination)
        saved = json.loads(self.destination.read_text())
        self.assertEqual(saved["photos"], [])
        self.assertEqual(saved["owner_id"], subject.OWNER_ID)
        self.assertEqual(saved["album_id"], subject.ALBUM_ID)
        self.assertEqual(saved["album_url"], subject.ALBUM_URL)
        self.assertTrue(saved["updated_at"].endswith("Z"))

    def test_offline_sample_never_reads_network_or_secret(self):
        sample = Path(self.directory.name) / "sample.json"
        sample.write_text(json.dumps(response([photo()], 1)))
        with patch.object(subject, "request_payload") as network, patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()):
            self.assertEqual(subject.main(["--sample", str(sample), "--output", str(self.destination)]), 0)
            network.assert_not_called()
        self.assertEqual(len(json.loads(self.destination.read_text())["photos"]), 1)

    def test_live_requires_explicit_positive_budget(self):
        with patch.object(subject, "request_payload") as network:
            with self.assertRaises(subject.ConfigurationError):
                subject.main(["--output", str(self.destination)])
            network.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_positive_budget_alone_cannot_bypass_the_monthly_receipt(self):
        with patch.object(subject, "request_payload") as network:
            with self.assertRaises(subject.ConfigurationError):
                subject.main(["--request-budget", "1", "--output", str(self.destination)])
            network.assert_not_called()

    def test_atomic_save_failure_keeps_original_and_cleans_temporary_file(self):
        self.destination.write_text("old")
        with patch.object(Path, "replace", side_effect=OSError("fixture failure")):
            with self.assertRaises(OSError):
                subject.save_feed(self.destination, subject.make_feed([]))
        self.assertEqual(self.destination.read_text(), "old")
        self.assertEqual(list(self.destination.parent.glob("*.tmp")), [])


class MonthlyReservationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.request = self.root / "requests" / "windows-works-bootstrap-2026-12.json"
        self.receipts = self.root / "receipts" / "windows-works"
        self.destination = self.root / "feeds" / "windows-works.json"
        self.assets = self.root / "photos" / "windows-works"
        self.archive = self.root / "artifacts" / "windows-works-response.json"
        self.request.parent.mkdir()
        self.request_data = {
            "version": 1, "id": subject.BOOTSTRAP_ID,
            "owner_id": subject.OWNER_ID, "album_id": subject.ALBUM_ID,
            "period": "2026-12", "request_budget": 1, "enabled": True,
        }
        self.request.write_text(json.dumps(self.request_data))
        self.enterContext(patch.object(subject, "ROOT", self.root))
        self.today = self.enterContext(patch.object(subject, "today_local", return_value=date(2026, 12, 1)))
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": subject.REPOSITORY,
            "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "push",
            "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "123456789",
            "PHOTOS_START_DATE": "2026-12-07",
        }, clear=True))
        self.enterContext(redirect_stdout(io.StringIO()))

    def reserve(self, trigger="push"):
        return subject.reserve_attempt(trigger, self.request, self.receipts)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def prepare_committed_receipt(self):
        path = self.reserve()
        self.git("init", "-q")
        self.git("config", "user.name", "Offline Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("add", str(path.relative_to(self.root)))
        self.git("commit", "-q", "-m", "Reserve one offline fixture attempt")
        return path, self.git("rev-parse", "HEAD")

    def live_args(self, path, commit):
        return [
            "--request-budget", "1", "--receipt", str(path), "--receipt-commit", commit,
            "--output", str(self.destination), "--mirror-dir", str(self.assets),
            "--response-archive", str(self.archive),
        ]

    def test_december_bootstrap_reserves_before_old_start_without_network(self):
        with patch.object(subject, "request_payload") as network:
            path = self.reserve()
            network.assert_not_called()
        receipt = json.loads(path.read_text())
        self.assertEqual(path.name, "2026-12.json")
        self.assertEqual(receipt["state"], "reserved")
        self.assertEqual(receipt["trigger"], "bootstrap")
        self.assertEqual(receipt["request_budget"], 1)
        self.assertEqual(receipt["request_id"], subject.BOOTSTRAP_ID)
        self.assertIsNone(self.reserve())

    def test_bootstrap_requires_exact_request_and_expires_after_december(self):
        for field, value in [("owner_id", -1), ("album_id", 1), ("period", "2027-01"), ("request_budget", 2), ("request_budget", True), ("enabled", False), ("id", "unexpected")]:
            with self.subTest(field=field, value=value):
                self.request.write_text(json.dumps(dict(self.request_data, **{field: value})))
                with self.assertRaises(subject.ConfigurationError):
                    self.reserve()
                self.assertFalse(self.receipts.exists())
        self.request.write_text(json.dumps(self.request_data))
        self.today.return_value = date(2027, 1, 7)
        with self.assertRaises(subject.ConfigurationError):
            self.reserve()
        self.assertFalse(self.receipts.exists())

    def test_ordinary_push_without_request_does_not_reserve_or_fetch(self):
        self.request.unlink()
        with patch.object(subject, "request_payload") as network:
            self.assertIsNone(self.reserve())
            network.assert_not_called()
        self.assertFalse(self.receipts.exists())

    def test_any_december_receipt_blocks_december_7_and_january_gets_new_slot(self):
        path = self.reserve()
        original = json.loads(path.read_text())
        self.today.return_value = date(2026, 12, 7)
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        os.environ["GITHUB_RUN_ID"] = "123456790"
        for state in ["reserved", "attempted", "succeeded", "failed", "malformed"]:
            path.write_text("{broken" if state == "malformed" else json.dumps(dict(original, state=state)))
            with self.subTest(state=state):
                self.assertIsNone(self.reserve("schedule"))
        self.today.return_value = date(2027, 1, 7)
        january = self.reserve("schedule")
        self.assertEqual(january.name, "2027-01.json")
        self.assertEqual(json.loads(january.read_text())["trigger"], "schedule")
        self.assertIsNone(self.reserve("schedule"))

    def test_scheduled_start_date_still_applies_without_bootstrap(self):
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        os.environ["PHOTOS_START_DATE"] = "2026-01-01"
        self.assertIsNone(self.reserve("schedule"))
        self.today.return_value = date(2026, 12, 7)
        os.environ["PHOTOS_START_DATE"] = "2027-01-01"
        self.assertIsNone(self.reserve("schedule"))
        self.assertFalse(self.receipts.exists())

    def test_wrong_workflow_context_never_reserves_or_fetches(self):
        cases = [
            ("GITHUB_REF", "refs/heads/feature"), ("GITHUB_RUN_ATTEMPT", "2"),
            ("GITHUB_RUN_ID", ""), ("GITHUB_EVENT_NAME", "pull_request"),
            ("GITHUB_REPOSITORY", "example/fork"), ("GITHUB_ACTIONS", "false"),
        ]
        for field, value in cases:
            with self.subTest(field=field), patch.dict(os.environ, {field: value}), patch.object(subject, "request_payload") as network:
                with self.assertRaises(subject.ConfigurationError):
                    self.reserve()
                network.assert_not_called()
        self.assertFalse(self.receipts.exists())

    def test_uncommitted_receipt_and_rerun_cannot_call_api(self):
        path, commit = self.prepare_committed_receipt()
        for changes in [{"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_RUN_ID": "123456790"}]:
            with patch.dict(os.environ, changes), patch.object(subject, "request_payload") as network:
                with self.assertRaises(subject.ConfigurationError):
                    subject.main(self.live_args(path, commit))
                network.assert_not_called()
        # A local edit cannot impersonate the receipt already committed/pushed.
        path.write_text(path.read_text() + "\n")
        with patch.object(subject, "request_payload") as network:
            with self.assertRaises(subject.ConfigurationError):
                subject.main(self.live_args(path, commit))
            network.assert_not_called()

    def test_one_committed_bootstrap_fetches_once_then_rejects_reuse(self):
        path, commit = self.prepare_committed_receipt()
        with patch.object(subject, "request_payload", return_value=response([photo()], 1)) as network, patch.object(subject, "download_image", return_value=png_image()):
            self.assertEqual(subject.main(self.live_args(path, commit)), 0)
            network.assert_called_once_with(0, 100, response_archive=self.archive)
            with self.assertRaises(subject.ConfigurationError):
                subject.main(self.live_args(path, commit))
            self.assertEqual(network.call_count, 1)
        self.assertEqual(json.loads(path.read_text())["state"], "succeeded")
        self.assertTrue(json.loads(self.destination.read_text())["photos"][0]["url"].startswith(subject.ASSET_BASE_URL))

    def test_bad_schema_preserves_response_and_previous_feed_without_second_call(self):
        path, commit = self.prepare_committed_receipt()
        self.destination.parent.mkdir()
        self.destination.write_text("previous gallery")
        fake = Mock(status=200, headers={"Content-Type": "application/json"})
        fake.read.return_value = b'{"status":"success","unexpected":"synthetic-test-secret"}'
        fake.__enter__ = Mock(return_value=fake)
        fake.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = fake
        with patch.object(subject, "build_opener", return_value=opener), patch.dict(os.environ, {"RAPIDAPI_KEY": "synthetic-test-secret"}):
            with self.assertRaises(subject.InvalidResponse):
                subject.main(self.live_args(path, commit))
            with self.assertRaises(subject.ConfigurationError):
                subject.main(self.live_args(path, commit))
        opener.open.assert_called_once()
        self.assertEqual(json.loads(path.read_text())["state"], "failed")
        self.assertEqual(self.destination.read_text(), "previous gallery")
        self.assertNotIn("synthetic-test-secret", self.archive.read_text())
        self.assertEqual(json.loads(self.archive.read_text())["body"]["unexpected"], "[redacted]")
        self.assertIsNone(self.reserve())


class SavedResponseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = self.root / "response.json"

    def test_redaction_covers_nested_values_keys_and_response_metadata(self):
        secret = "synthetic-test-secret"
        body = json.dumps({secret: [f"prefix-{secret}-suffix"], "headers": {"X-RapidAPI-Key": "anything", "Authorization": "anything"}}).encode()
        body = body.replace(b'"synthetic-test-secret":', b'"\\u0073ynthetic-test-secret":')
        subject.archive_response(self.archive, body, 200, secret, secret)
        saved = self.archive.read_text()
        self.assertNotIn(secret, saved)
        parsed = json.loads(saved)
        self.assertEqual(parsed["body"]["[redacted]"], ["prefix-[redacted]-suffix"])
        self.assertEqual(parsed["body"]["headers"]["X-RapidAPI-Key"], "[redacted]")
        self.assertNotIn("request", parsed)

    def test_invalid_json_and_http_error_are_archived_without_credentials(self):
        for status, body in [(200, b"invalid-json synthetic-test-secret"), (429, b'{"error":"synthetic-test-secret"}')]:
            fake = Mock(status=status, headers={"Content-Type": "application/json"})
            fake.read.return_value = body
            fake.__enter__ = Mock(return_value=fake)
            fake.__exit__ = Mock(return_value=False)
            opener = Mock()
            if status == 200:
                opener.open.return_value = fake
            else:
                opener.open.side_effect = HTTPError(subject.API_URL, status, "fixture", fake.headers, io.BytesIO(body))
            with self.subTest(status=status), patch.object(subject, "build_opener", return_value=opener), patch.dict(os.environ, {"RAPIDAPI_KEY": "synthetic-test-secret"}):
                with self.assertRaises((ValueError, HTTPError)):
                    subject.request_payload(0, 100, self.archive)
            opener.open.assert_called_once()
            self.assertEqual(json.loads(self.archive.read_text())["http_status"], status)
            self.assertNotIn("synthetic-test-secret", self.archive.read_text())
            with self.assertRaises(subject.InvalidResponse):
                subject.load_saved_response(self.archive)

    def test_truncated_response_cannot_be_replayed(self):
        with patch.object(subject, "MAX_RESPONSE_BYTES", 32):
            subject.archive_response(self.archive, json.dumps(response([photo()], 1)).encode(), 200, "application/json", "")
        self.assertTrue(json.loads(self.archive.read_text())["truncated"])
        with self.assertRaises(subject.InvalidResponse):
            subject.load_saved_response(self.archive)

    def test_saved_response_replay_mirrors_images_without_api_or_credentials(self):
        subject.archive_response(self.archive, json.dumps(response([photo()], 1)).encode(), 200, "application/json", "")
        destination = self.root / "feed.json"
        assets = self.root / "photos"
        with patch.object(subject, "request_payload") as network, patch.object(subject, "download_image", return_value=png_image()) as images, patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()):
            self.assertEqual(subject.main(["--replay-response", str(self.archive), "--output", str(destination), "--mirror-dir", str(assets)]), 0)
            network.assert_not_called()
            self.assertEqual(images.call_count, 2)
        self.assertEqual(len(json.loads(destination.read_text())["photos"]), 1)


class RequestConstructionTests(unittest.TestCase):
    def test_fixed_endpoint_album_and_secret_headers(self):
        payload = response([], 0)
        fake_response = Mock(status=200)
        fake_response.read.return_value = json.dumps(payload).encode()
        fake_response.__enter__ = Mock(return_value=fake_response)
        fake_response.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = fake_response
        with patch.object(subject, "build_opener", return_value=opener), patch.dict(os.environ, {"RAPIDAPI_KEY": "synthetic-test-secret"}):
            self.assertEqual(subject.request_payload(100, 100), payload)
        request = opener.open.call_args.args[0]
        parsed = urlsplit(request.full_url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.hostname, subject.API_HOST)
        self.assertEqual(parsed.path, "/api/photos/album")
        self.assertEqual(parse_qs(parsed.query), {"owner_id": ["-54267287"], "album_id": ["311340645"], "count": ["100"], "offset": ["100"]})
        self.assertNotIn("synthetic-test-secret", request.full_url)

    def test_redirect_is_never_followed(self):
        self.assertIsNone(subject.NoRedirect().redirect_request(None, None, 302, "redirect", {}, "https://example.test/"))

    def test_missing_secret_causes_no_http_attempt(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(subject, "build_opener") as opener:
            with self.assertRaises(subject.ConfigurationError):
                subject.request_payload(0, 100)
            opener.assert_not_called()


class ImageCacheTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.destination = Path(self.directory.name) / "feeds" / "works.json"
        self.assets = Path(self.directory.name) / "photos" / "windows-works"

    def test_complete_40_album_uses_one_api_request_and_stable_image_files(self):
        api = Mock(return_value=response([photo(457239409 + i) for i in range(40)], 40))
        images = Mock(return_value=png_image(10, 20, 30))
        count = subject.update_feed(api, 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=images)
        self.assertEqual(count, 40)
        api.assert_called_once_with(0, 100)
        self.assertEqual(images.call_count, 80)
        feed = json.loads(self.destination.read_text())
        self.assertEqual(len(feed["photos"]), 40)
        for item in feed["photos"]:
            self.assertTrue(item["url"].startswith(subject.ASSET_BASE_URL))
            self.assertEqual((self.assets / item["url"].split("/")[-1]).read_bytes(), png_image(10, 20, 30))
        self.assertEqual(len(list(self.assets.glob("*.png"))), 40)

    def test_download_failure_keeps_previous_json_and_images_unchanged(self):
        original = response([photo()], 1)
        subject.update_feed(lambda *_: original, 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=lambda _: png_image(1, 2, 3))
        previous_json = self.destination.read_bytes()
        previous_files = {path.name: path.read_bytes() for path in self.assets.iterdir()}
        images = Mock(side_effect=[png_image(4, 5, 6), URLError("fixture failure")])
        with self.assertRaises(URLError):
            subject.update_feed(lambda *_: response([photo(457239410)], 1), 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=images)
        self.assertEqual(self.destination.read_bytes(), previous_json)
        self.assertEqual({path.name: path.read_bytes() for path in self.assets.iterdir()}, previous_files)

    def test_feed_write_failure_rolls_back_new_files_without_removing_old_ones(self):
        subject.update_feed(lambda *_: response([photo()], 1), 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=lambda _: png_image(1, 2, 3))
        previous_json = self.destination.read_bytes()
        previous_files = {path.name: path.read_bytes() for path in self.assets.iterdir()}
        with patch.object(subject, "save_feed", side_effect=OSError("fixture failure")):
            with self.assertRaises(OSError):
                subject.update_feed(lambda *_: response([photo(457239410)], 1), 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=lambda _: png_image(4, 5, 6))
        self.assertEqual(self.destination.read_bytes(), previous_json)
        self.assertEqual({path.name: path.read_bytes() for path in self.assets.iterdir()}, previous_files)

    def test_successful_empty_album_clears_feed_and_retains_previous_images_for_cached_json(self):
        subject.update_feed(lambda *_: response([photo()], 1), 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=lambda _: png_image())
        (self.assets / "operator-note.txt").write_text("leave unrelated files alone")
        images = Mock()
        subject.update_feed(lambda *_: response([], 0), 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=images)
        self.assertEqual(json.loads(self.destination.read_text())["photos"], [])
        images.assert_not_called()
        self.assertTrue((self.assets / ".gitkeep").exists())
        self.assertEqual(len(list(self.assets.glob("*.png"))), 1)
        self.assertEqual((self.assets / "operator-note.txt").read_text(), "leave unrelated files alone")
        subject.update_feed(lambda *_: response([], 0), 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=images)
        self.assertEqual(list(self.assets.glob("*.png")), [])

    def test_first_successful_empty_album_creates_trackable_directory(self):
        subject.update_feed(lambda *_: response([], 0), 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=Mock())
        self.assertTrue((self.assets / ".gitkeep").exists())

    def test_content_hashes_reuse_files_and_retain_only_one_previous_generation(self):
        for color, expected_count in [((1, 2, 3), 1), ((1, 2, 3), 1), ((4, 5, 6), 2), ((7, 8, 9), 2)]:
            subject.update_feed(lambda *_: response([photo()], 1), 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=lambda _, color=color: png_image(*color))
            self.assertEqual(len(list(self.assets.glob("*.png"))), expected_count)
        feed = json.loads(self.destination.read_text())
        self.assertEqual((self.assets / feed["photos"][0]["url"].split("/")[-1]).read_bytes(), png_image(7, 8, 9))

    def test_same_full_and_thumbnail_url_is_downloaded_only_once(self):
        item = photo()
        item["sizes"] = item["sizes"][-1:]
        images = Mock(return_value=png_image())
        subject.update_feed(lambda *_: response([item], 1), 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=images)
        images.assert_called_once()

    def test_html_svg_and_oversized_images_are_rejected(self):
        bad_contents = [b"<html>not an image</html>", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", b"\x89PNG\r\n\x1a\n", png_image() + b"bad trailer"]
        for content in bad_contents:
            with self.subTest(content=content[:12]):
                with self.assertRaises(subject.InvalidImage):
                    subject.image_extension(content)
        with patch.object(subject, "MAX_IMAGE_BYTES", 20):
            with self.assertRaises(subject.InvalidImage):
                subject.image_extension(png_image())

    def test_batch_size_limit_does_not_publish_partial_cache(self):
        with patch.object(subject, "MAX_ALBUM_BYTES", len(png_image()) + 1):
            with self.assertRaises(subject.InvalidImage):
                subject.update_feed(lambda *_: response([photo()], 1), 1, self.destination, cache_images=True, asset_directory=self.assets, fetch_image=lambda _: png_image())
        self.assertFalse(self.destination.exists())
        self.assertFalse(self.assets.exists())

    def test_cdn_download_has_no_rapidapi_credentials(self):
        fake_response = Mock(status=200, headers={"Content-Type": "image/png"})
        fake_response.read.return_value = png_image()
        fake_response.__enter__ = Mock(return_value=fake_response)
        fake_response.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = fake_response
        with patch.object(subject, "build_opener", return_value=opener), patch.dict(os.environ, {"RAPIDAPI_KEY": "synthetic-test-secret"}):
            self.assertEqual(subject.download_image("https://sun9-1.userapi.com/test/picture.png"), png_image())
        request = opener.open.call_args.args[0]
        self.assertFalse(any("rapidapi" in name.lower() or "cookie" in name.lower() or "authorization" in name.lower() for name, _ in request.header_items()))
        self.assertNotIn("synthetic-test-secret", request.full_url)

    def test_cdn_wrong_content_type_is_rejected(self):
        fake_response = Mock(status=200, headers={"Content-Type": "text/html"})
        fake_response.read.return_value = png_image()
        fake_response.__enter__ = Mock(return_value=fake_response)
        fake_response.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = fake_response
        with patch.object(subject, "build_opener", return_value=opener):
            with self.assertRaises(subject.InvalidImage):
                subject.download_image("https://sun9-1.userapi.com/test/picture.png")


if __name__ == "__main__":
    unittest.main()
