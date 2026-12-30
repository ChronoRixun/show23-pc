"""The card import when the site drops the connection during the pictures. A local stand-in cuts it; the real site
is never asked."""
import contextlib
import http.server
import io
import json
import struct
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import card_import

CARDS, PER_PAGE = 20, 10


def tiny_png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0\0\0\0")) + chunk(b"IEND", b""))


class StandIn(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        if self.path.startswith("/apis/"):
            page = int(self.path.rpartition("=")[2])
            server.pages.append(page)
            first = (page - 1) * PER_PAGE
            body = json.dumps({"page": page, "total_pages": CARDS // PER_PAGE, "items": [
                {"uuid": f"{n:032x}", "name": f"Card {n}", "series": "Awards", "img": f"{card_import.SITE}/img/{n}"}
                for n in range(first, first + PER_PAGE)]}).encode()
        elif server.cut_after is not None and len(server.pictures) >= server.cut_after:
            self.connection.shutdown(2)
            self.close_connection = True
            return
        else:
            number = int(self.path.rpartition("/")[2])
            server.pictures.append(number)
            body = b"x" * (2 * 1024 * 1024 + 1) if number == server.too_large else tiny_png()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(ConnectionError):
            self.wfile.write(body)


class ImportCutoffTest(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StandIn)
        self.server.pages, self.server.pictures = [], []
        self.server.cut_after = self.server.too_large = None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "import-cache"
        self.base = Path(folder.name) / "disc"
        site = f"http://127.0.0.1:{self.server.server_port}"
        self.pauses = []
        for patcher in (patch.object(card_import, "SITE", site),
                        patch.object(card_import, "allowed_image_url", lambda url: url.startswith(site + "/img/")),
                        patch.object(card_import.time, "sleep", self.pauses.append)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_import(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = card_import.cli_import(self.root, self.base, None, True)
        return code, out.getvalue(), err.getvalue()

    def manifest(self):
        folder, cards = card_import.complete_catalogue(self.root)
        self.assertEqual(len(cards), CARDS)
        return folder, card_import.read_json(folder / "manifest.json")["pictures"]

    def test_cards_count_although_the_pictures_were_cut_off(self):
        self.server.cut_after = 7
        code, out, err = self.run_import()
        self.assertEqual(code, 2)                             # the launcher's "try again, finished ones are kept"
        self.assertIn("import: network error: 13 pictures still missing", err)
        self.assertIn("import: pictures incomplete 13\n", out)
        self.assertIn("All cards are here. 13 pictures are still missing", out)
        self.assertNotIn("import: done", out)
        self.assertEqual(self.manifest()[1], {"state": "partial", "done": 7, "wanted": 20, "missing": 13})
        self.assertEqual([p for p in self.pauses if p >= 10], [10, 30, 90])

    def test_a_later_day_fetches_only_the_missing_pictures(self):
        self.server.cut_after = 7
        self.run_import()
        folder = self.manifest()[0]
        earlier = folder.with_name("2026-01-02")              # the unfinished import is from an earlier day
        folder.rename(earlier)
        text = (earlier / "manifest.json").read_text(encoding="utf-8")
        (earlier / "manifest.json").write_text(text.replace(folder.name, earlier.name), encoding="utf-8")
        self.server.cut_after = None
        self.server.pages.clear()
        code, out, _ = self.run_import()
        self.assertEqual((code, self.server.pages, len(self.server.pictures)), (0, [], CARDS))
        self.assertEqual(len(set(self.server.pictures)), CARDS)       # none twice
        self.assertIn(f"import: done {CARDS} cards", out)
        self.assertEqual(self.manifest(), (earlier, {"state": "complete", "done": 13, "wanted": 13}))

    def test_a_finished_import_is_not_continued(self):
        self.run_import()
        folder = self.manifest()[0]
        old = folder.with_name("2026-01-02")
        folder.rename(old)
        self.assertNotEqual(card_import.import_day(self.root), old.name)

    def test_an_import_that_was_ended_during_the_pictures_is_continued(self):
        with patch.object(card_import, "atomic_write", side_effect=self.end_at_first_picture(card_import.atomic_write)):
            with self.assertRaises(KeyboardInterrupt):
                self.run_import()
        folder, pictures = self.manifest()
        self.assertEqual(pictures, {"state": "pending"})
        self.assertEqual(card_import.import_day(self.root), folder.name)

    @staticmethod
    def end_at_first_picture(write):
        def ended(path, data):
            if path.suffix == ".png":
                raise KeyboardInterrupt
            write(path, data)
        return ended

    def test_one_bad_picture_does_not_hold_up_the_others(self):
        self.server.too_large = 3
        code, _, _ = self.run_import()
        self.assertEqual((code, self.manifest()[1]["state"]), (0, "complete"))
        names = {path.stem for path in (self.manifest()[0] / "art" / "img").iterdir()}
        self.assertEqual(len(names), CARDS - 1)

    def test_slower_after_the_first_two_hundred_pictures(self):
        fetch = card_import.Fetch()
        fetch.pictures = card_import.PICTURE_SLOWDOWN_AFTER
        fetch.last = card_import.time.monotonic()
        fetch(f"{card_import.SITE}/img/1", picture=True)
        self.assertGreater(self.pauses[0], 1.4)


if __name__ == "__main__":
    unittest.main()
