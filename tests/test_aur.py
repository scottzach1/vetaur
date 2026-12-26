import contextlib
import json
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from vetaur import aur

# As the AUR really sends it, without the fields we ignore.
ORPHAN: dict[str, object] = {"Name": "demo", "PackageBase": "demo", "Maintainer": None}
SHARED: dict[str, object] = {**ORPHAN, "Maintainer": "zoe", "CoMaintainers": ["adam", "zoe"]}


def reply(*results: object) -> bytes:
    return json.dumps({"resultcount": len(results), "results": results}).encode()


class Maintainers(unittest.TestCase):
    status = 200
    body = b""
    delay = 0.0
    asked = ""

    def setUp(self) -> None:
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                test.asked = self.path
                time.sleep(test.delay)
                self.send_response(test.status)
                self.end_headers()
                with contextlib.suppress(BrokenPipeError):  # The time-out test hangs up.
                    self.wfile.write(test.body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        patch = mock.patch.object(aur, "RPC", f"http://127.0.0.1:{server.server_port}/info")
        patch.start()
        self.addCleanup(patch.stop)

    def ask(self, body: bytes, *names: str) -> tuple[str, ...] | None:
        self.body = body
        info = aur.lookup("demo", list(names))
        return info.maintainers if info else None

    def test_reads_everyone_who_can_change_the_package(self) -> None:
        self.assertEqual(self.ask(reply(SHARED)), ("adam", "zoe"))
        self.assertEqual(self.ask(reply({**ORPHAN, "Maintainer": "zoe"})), ("zoe",))
        self.assertEqual(self.ask(reply(ORPHAN)), ())

    def test_other_details_are_optional(self) -> None:
        self.body = reply({**ORPHAN, "NumVotes": 3, "FirstSubmitted": 1, "LastModified": 2})
        self.assertEqual(aur.lookup("demo", []), aur.Info((), 3, 1, 2))
        self.body = reply({**ORPHAN, "NumVotes": -1, "FirstSubmitted": 1e9, "LastModified": 10**20})
        self.assertEqual(aur.lookup("demo", []), aur.Info((), None, None, None))

    def test_ignores_other_packages(self) -> None:
        other = {**SHARED, "PackageBase": "other"}
        self.assertIsNone(self.ask(reply(other)))
        self.assertEqual(self.ask(reply(other, ORPHAN)), ())

    def test_only_asks_about_valid_names(self) -> None:
        self.ask(reply(), "demo", "demo-docs", "x&by=name", "../x", "", "A")
        query = urllib.parse.parse_qsl(urllib.parse.urlsplit(self.asked).query)
        self.assertEqual(query, [("arg[]", "demo"), ("arg[]", "demo-docs")])
        self.ask(reply(), *(f"demo{number}" for number in range(5000)))
        self.assertEqual(self.asked.count("arg"), aur.MAX_NAMES)

    def test_null_co_maintainers(self) -> None:
        self.assertEqual(self.ask(reply({**ORPHAN, "CoMaintainers": None})), ())

    def test_anything_unexpected_is_unknown(self) -> None:
        for body in (
            b"",
            b"[]",
            b"{}",
            b'{"results": {}}',
            b'{"results": [1]}',
            b"\xff",
            reply(),
            reply({"PackageBase": "demo"}),
            reply({**ORPHAN, "Maintainer": 1}),
            reply({**ORPHAN, "Maintainer": "a\x1b[2K"}),
            reply({**SHARED, "CoMaintainers": "adam"}),
            reply({**SHARED, "CoMaintainers": ""}),
            reply({**SHARED, "CoMaintainers": 0}),
            reply(SHARED) + b" " * aur.MAX_REPLY,
        ):
            with self.subTest(body=body[:60]):
                self.assertIsNone(self.ask(body))

    def test_failures_are_unknown(self) -> None:
        self.status = 503
        self.assertIsNone(self.ask(reply(SHARED)))
        self.status, self.delay = 200, 0.3
        with mock.patch.object(aur, "TIMEOUT", 0.05):
            self.assertIsNone(self.ask(reply(SHARED)))
        with mock.patch.object(aur, "RPC", "http://127.0.0.1:1/"):
            self.assertIsNone(self.ask(reply(SHARED)))
