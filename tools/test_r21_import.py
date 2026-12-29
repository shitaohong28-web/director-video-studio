"""No outbound requests or real video. Exercise the operator boundary with inert bytes."""
from contextlib import nullcontext
import hashlib
import io
import json
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock

import studio_agent as bridge
import studio_desktop as desktop
import studio_media_import as media

SAMPLE = b"\x00\x00\x00\x18ftypisom" + b"dummy payload" * 4
URL = "https://files.example.test/p/clip.MP4?temporary=keep-private"
BASE = dict(action="acquire", rights=True, download=True, url=URL)


class Body:
    def __init__(self, data=SAMPLE, *, status=200, limit=None, **headers):
        self.src = io.BytesIO(data)
        self.status = status
        self.limit = limit
        self.headers = {"Content-Type": "video/mp4", "Content-Length": str(len(data)), **headers}

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def read1(self, n):
        return self.src.read(min(self.limit or n, n))


class ImportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.disk = patch.object(media.shutil, "disk_usage", return_value=SimpleNamespace(free=2**34))
        self.disk.start()
        self.addCleanup(self.disk.stop)

    def receive(self, body, **kw):
        with patch.object(media, "_response", return_value=nullcontext(body)):
            return desktop.project(self.root, {**BASE, **kw})

    def reject(self, code, body, **kw):
        with self.assertRaisesRegex(bridge.Refused, code) as caught:
            self.receive(body, **kw)
        self.assertNotIn("keep-private", json.dumps(caught.exception.result))
        self.assertFalse(list(self.root.rglob("*.partial")))

    def test_explicit_two_part_consent_before_network(self):
        with patch.object(media, "_response", side_effect=AssertionError):
            for field in ("rights", "download"):
                for bad in (1, "true", False, None):
                    with self.subTest(field=field, bad=bad), self.assertRaisesRegex(bridge.Refused, "CONSENT_REQUIRED"):
                        desktop.project(self.root, {**BASE, field: bad})
            with self.assertRaisesRegex(bridge.Refused, "INVALID_ARGUMENTS"):
                desktop.project(self.root, {**BASE, "headers": {}})
            with self.assertRaisesRegex(bridge.Refused, "BAD_SOURCE_HASH"):
                desktop.project(self.root, {**BASE, "sha256": "?"})
            self.assertNotIn("acquire", json.dumps(bridge.CATALOG))

    def test_web_pages_and_embeds_require_browser_handoff(self):
        for url in ("https://youtu.be/clip", "https://www.youtube.com/watch?v=abc",
                    "https://youtube.com/sample.mp4", "https://media.example.test/watch.html",
                    "https://cdn.example.test/demo.m3u8"):
            with self.subTest(url=url), self.assertRaisesRegex(bridge.Refused, "BROWSER_HANDOFF_REQUIRED"):
                media.parse_url(url)

    def test_bad_urls_fail_before_resolution(self):
        with patch.object(media.socket, "getaddrinfo", side_effect=AssertionError):
            for url in ("file:///tmp/clip.mp4", "http://files.example.test/a.mp4", None,
                        "https://a:b" + "@files.example.test/a.mp4", "https://127.0.0.1/file.mp4",
                        "https://files.example.test:9001/a.mp4", URL+"#frag", URL+"\n", URL+"\\"):
                with self.subTest(url=url), self.assertRaisesRegex(bridge.Refused, "BAD_VIDEO_URL"):
                    desktop.project(self.root, {**BASE, "url": url})

    def test_dns_must_return_public_addresses_only(self):
        def address(ip):
            return (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip,443))
        good = address("93.184.216.34")
        with patch.object(socket, "getaddrinfo", return_value=[good]):
            self.assertEqual(media._addresses("files.example.test")[0][-1], good[-1])
        for ip in ("10.0.0.1", "127.0.0.1", "169.254.1.1", "224.0.0.2", "::1", "::ffff:127.0.0.1", "fc00::42"):
            with self.subTest(ip=ip), patch.object(socket, "getaddrinfo", return_value=[good, address(ip)]):
                with self.assertRaisesRegex(bridge.Refused, "PUBLIC_ADDRESS_REQUIRED"):
                    media._addresses("files.example.test")

    def test_transport_uses_one_resolution_and_validated_host(self):
        host, target, _ = media.parse_url(URL)
        address = ("93.184.216.34", 443)
        connection, context, raw = MagicMock(), MagicMock(), MagicMock()
        with patch.object(media.ssl, "create_default_context", return_value=context), \
             patch.object(media.http.client, "HTTPSConnection", return_value=connection), \
             patch.object(media.socket, "getaddrinfo", return_value=[(socket.AF_INET,1,6,"",address)]) as dns, \
             patch.object(media.socket, "socket", return_value=nullcontext(raw)):
            with media._response(host, target):
                self.assertIs(connection.sock, context.wrap_socket.return_value)
            dns.assert_called_once()
            raw.connect.assert_called_once_with(address)
            context.wrap_socket.assert_called_once_with(raw, server_hostname=host)
            self.assertFalse(connection.auto_open)
            connection.request.assert_called_once_with("GET", target, headers={"Accept-Encoding":"identity", "Connection":"close"})
            connection.close.assert_called_once()

    def test_no_redirect_or_html_response(self):
        self.reject("BROWSER_HANDOFF_REQUIRED", Body(status=302))
        self.reject("SOURCE_UNAVAILABLE", Body(status=403))
        for mime in ("text/html", "video/mp4, text/html", "application/json"):
            self.reject("BROWSER_HANDOFF_REQUIRED", Body(**{"Content-Type": mime}))

    def test_refuse_unbounded_or_encoded_transfers(self):
        bad = [{"Content-Length": v} for v in ("", "0", "-1", "12", str(media.LIMIT+1), "42, 42")]
        for header in bad + [{"Transfer-Encoding": "chunked"}, {"Content-Encoding": "gzip"}]:
            self.reject("SOURCE_SIZE_REQUIRED", Body(**header))

    def test_container_check_and_truncated_body(self):
        self.reject("SOURCE_TRUNCATED", Body(**{"Content-Length": str(len(SAMPLE)+1)}))
        self.reject("NOT_VIDEO_CONTAINER", Body(data=b"<html>not a file</html>"))
        self.reject("NOT_VIDEO_CONTAINER", Body(data=SAMPLE.replace(b"isom", b"avif")))
        self.reject("NOT_VIDEO_CONTAINER", Body(), url="https://files.example.test/film.webm")
        self.assertFalse(list(self.root.rglob("*.mp4")))

    def test_low_disk_and_timeout_keep_workspace_clean(self):
        with patch.object(media.shutil, "disk_usage", return_value=SimpleNamespace(free=media.RESERVE)):
            self.reject("DISK_SPACE", Body())
        with patch.object(media, "TIME_LIMIT", -1):
            self.reject("TRANSFER_FAILED", Body())
        self.assertFalse(list(self.root.rglob("*.mp4")))

    def test_slow_stream_stops_between_partial_reads(self):
        body = Body(limit=1)
        with patch.object(media.time, "monotonic", side_effect=[0, 1, media.TIME_LIMIT+1]):
            self.reject("TRANSFER_FAILED", body)
        self.assertEqual(body.src.tell(), 1)
        self.assertFalse(list(self.root.rglob("*.mp4")))

    def test_partial_header_reads_reuse_and_no_url_in_receipts(self):
        key = hashlib.sha256(SAMPLE).hexdigest()
        first = self.receive(Body(limit=3), sha256=key)
        self.assertFalse(first["reused"] or first["decoded"] or first["final"] or first["human_approval"])
        self.assertEqual(first["file"], "sources/" + key + ".mp4")
        self.assertEqual((self.root / first["file"]).read_bytes(), SAMPLE)
        self.assertTrue(self.receive(Body())["reused"])
        self.assertNotIn("keep-private", json.dumps(first))
        self.assertEqual(len(list((self.root/"sources").iterdir())), 1)

    def test_changed_source_is_never_overwritten(self):
        self.reject("SOURCE_HASH_MISMATCH", Body(), sha256="0"*64)
        path = self.root / self.receive(Body())["file"]
        path.write_bytes(b"user edit")
        self.reject("SOURCE_CHANGED", Body())
        self.assertEqual(path.read_bytes(), b"user edit")

    def test_existing_staging_file_is_never_removed(self):
        folder = self.root/"sources"
        folder.mkdir()
        temp = folder/"reserved.partial"
        temp.write_bytes(b"prior")
        with patch.object(media.secrets, "token_hex", return_value="reserved"):
            with self.assertRaisesRegex(bridge.Refused, "TRANSFER_FAILED"):
                self.receive(Body())
        self.assertEqual(temp.read_bytes(), b"prior")

    def test_webm_and_matroska_signatures(self):
        data = b"\x1aE\xdf\xa3" + b"fixture" * 4
        for ext in ("webm", "mkv"):
            r = self.receive(Body(data, **{"Content-Type": "application/octet-stream"}),
                             url="https://files.example.test/file."+ext)
            self.assertTrue(r["file"].endswith("."+ext))
            self.assertFalse(r["decoded"])
