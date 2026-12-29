import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import unittest.mock
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import epub2audiobook as e

CONTAINER = '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/book.opf"/></rootfiles></container>'
OPF = """<package xmlns="http://www.idpf.org/2007/opf"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Test Book</dc:title></metadata>
<manifest><item id="nav" href="nav.xhtml" properties="nav"/><item id="a" href="one%20a.xhtml"/><item id="b" href="two.xhtml"/><item id="c" href="notes.xhtml"/></manifest>
<spine><itemref idref="nav"/><itemref idref="a"/><itemref idref="b"/><itemref idref="c" linear="no"/></spine></package>"""
ONE = """<html><head><title>Hidden</title><style>p{}</style></head><body><h1>The <em>First</em> Day</h1>
<p>It rained&nbsp;&amp; rained.<a epub:type="noteref" href="#n1"><sup>1</sup></a> Then it<br/>stopped.</p></body></html>"""
TWO = "<html><body><p>No heading here.</p></body></html>"


def make_book(folder, extra=None, drop=()):
    path = Path(folder) / "book.epub"
    files = {"META-INF/container.xml": CONTAINER, "OEBPS/book.opf": OPF, "OEBPS/nav.xhtml": "<nav>Contents</nav>",
             "OEBPS/one a.xhtml": ONE, "OEBPS/two.xhtml": TWO, "OEBPS/notes.xhtml": "<p>Skipped note</p>", **(extra or {})}
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            if name not in drop:
                z.writestr(name, text)
    return path


class Api(BaseHTTPRequestHandler):
    calls, script, cut = [], [], 0
    codes = {402: "paid_plan_required", 404: "voice_not_found"}

    def do_GET(self):
        type(self).calls.append((self.path, self.headers["xi-api-key"], {}))
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).calls.append((self.path, self.headers["xi-api-key"], body))
        status = self.script.pop(0) if self.script else 200
        data = f"<{len(self.calls)}>".encode() if status == 200 else json.dumps({"detail": {"code": self.codes.get(status, "some_code")}}).encode()
        self.send_response(status)
        if status in (301, 302, 303, 307, 308):
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
        self.send_header("request-id", f"req{len(self.calls)}")
        self.send_header("character-cost", str(len(body["text"])))
        self.send_header("Content-Length", str(len(data) + self.cut))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        Api.calls, Api.script, Api.cut = [], [], 0
        server = HTTPServer(("127.0.0.1", 0), Api)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(ELEVENLABS_BASE_URL=f"http://127.0.0.1:{server.server_port}", ELEVENLABS_API_KEY="k", EPUB2AUDIOBOOK_WAIT="0")

    def go(self, *args, book=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = e.main([str(book or make_book(self.dir)), "--out", str(self.dir / "out"), *args])
        return code, out.getvalue(), err.getvalue()


class ReadTests(Base):
    def test_text_titles_and_order(self):
        title, chapters = e.read_epub(make_book(self.dir))
        self.assertEqual(title, "Test Book")
        self.assertEqual(chapters, [("The First Day", ["The First Day", "It rained & rained. Then it", "stopped."]),
                                    ("Part 2", ["No heading here."])])

    def test_many_chapters_in_one_file(self):
        long = "Long text. " * 40
        two = f"<p>{long}</p><h2>CHAPTER II<br/>The Sea</h2><h3>Part</h3><p>Body two.</p><div><h2>CHAPTER III</h2></div><p>Body three.</p>"
        chapters = e.read_epub(make_book(self.dir, {"OEBPS/two.xhtml": two}))[1]
        self.assertEqual([c[0] for c in chapters], ["The First Day", "CHAPTER II The Sea", "CHAPTER III"])
        self.assertEqual(chapters[0][1][-1], long.strip())
        self.assertEqual(chapters[1][1], ["CHAPTER II The Sea", "Part", "Body two."])

    def test_short_text_stays_with_the_next_heading(self):
        two = "<p>PART TWO</p><h1>Home</h1><p>Body.</p>"
        chapters = e.read_epub(make_book(self.dir, {"OEBPS/two.xhtml": two}))[1]
        self.assertEqual(chapters[1], ("Home", ["PART TWO", "Home", "Body."]))

    def test_protected_book_is_refused(self):
        xml = '<encryption><EncryptedData><EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/></EncryptedData></encryption>'
        code, _, err = self.go(book=make_book(self.dir, {"META-INF/encryption.xml": xml}))
        self.assertEqual(code, 2)
        self.assertIn("copy-protected", err)

    def test_font_obfuscation_is_allowed(self):
        xml = '<encryption><EncryptedData><EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/></EncryptedData></encryption>'
        self.assertEqual(self.go(book=make_book(self.dir, {"META-INF/encryption.xml": xml}))[0], 0)

    def read(self, page):
        return e.read_epub(make_book(self.dir, {"OEBPS/two.xhtml": page}))[1][1][1]

    def test_no_text_lost_after_odd_tags(self):
        for page, want in {
            '<p>Before.<a epub:type="noteref" href="#n"/> After.</p><p>Rest.</p>': ["Before. After.", "Rest."],
            '<p>Before.<img epub:type="noteref" alt="1"> After.</p><p>Rest.</p>': ["Before. After.", "Rest."],
            '<p>Before.<a epub:type="noteref"><a/>1</a> After.</p><p>Rest.</p>': ["Before. After.", "Rest."],
            '<p>Before.<a epub:type="noteref">1</p><p>Rest.</p>': ["Before.", "Rest."],
            "<p><ruby>AB<rt>x</ruby> is read.</p><p>Rest.</p>": ["AB is read.", "Rest."],
            "<p><ruby>A<rt>x<rb>B<rt>y</ruby> ok.</p>": ["AB ok."],
            "<html><head><title>T</title><body><p>All.</p></body></html>": ["All."],
            "<script/><p>All.</p>": ["All."],
            "<table><tr><td>One</td><td>Two</td></tr></table><dl><dt>A</dt><dd>B</dd></dl>": ["One Two", "A", "B"],
            "<h1>Top<p>First.</p><p>Second.</p>": ["Top", "First.", "Second."],
            "<h1>Top<div>One.</div><div>Two.</div><div>Three.</div>": ["Top", "One.", "Two.", "Three."],
            "<h1>Top<ul><li>One</li><li>Two</li><li>Three</li></ul>": ["Top", "One", "Two", "Three"],
            "<html><head><title>T</title><h1>Top</h1><p>Body.</p></html>": ["Top", "Body."],
            "<p><ruby>AB<rt>x</p><p>Next.</p>": ["AB", "Next."],
            "<p><ruby>AB<rt>x<p>Next.</p>": ["AB", "Next."],
            "<p>Hello <![CDATA[you & me]]>!</p>": ["Hello you & me!"],
            "<h1><div>Top</div></h1><p>First.</p>": ["Top", "First."],
        }.items():
            with self.subTest(page):
                self.assertEqual(self.read(page), want)

    def test_encodings(self):
        page = "<html><body><p>Café.</p></body></html>"
        latin = '<?xml version="1.0" encoding="iso-8859-1"?>' + page
        meta = page.replace("<body>", '<head><meta charset="windows-1252"></head><body>')
        for raw in (meta.encode("cp1252"), page.encode("utf-32"), ("\n " + page).encode("utf-16-le"), ("\n " + page).encode("utf-16-be"), page.encode("utf-16"), page.encode("utf-16-le"), page.encode("utf-16-be"), page.encode("utf-8-sig"), latin.encode("latin-1")):
            self.assertEqual(self.read(raw), ["Café."])

    def test_images_in_the_reading_order_are_ignored(self):
        opf = OPF.replace('href="two.xhtml"', 'href="two.xhtml" media-type="image/jpeg"')
        self.assertEqual(len(e.read_epub(make_book(self.dir, {"OEBPS/book.opf": opf}))[1]), 1)

    def test_broken_package_and_encoding_names(self):
        extra = {"META-INF/container.xml": "<container><rootfiles><rootfile/></rootfiles></container>"}
        self.assertIn("missing the files", self.go(book=make_book(self.dir, extra))[2])
        self.assertEqual(self.read(b'<meta charset="idna"><p>Caf\xe9 ok.</p>'), ["Caf\ufffd ok."])

    def test_unusual_but_valid_package(self):
        opf = OPF.replace('href="two.xhtml"', 'href="two.xhtml" media-type="application/xhtml+xml; charset=utf-8"')
        extra = {"OEBPS/book.opf": opf, "META-INF/container.xml": CONTAINER.replace("OEBPS/", "./OEBPS/")}
        self.assertEqual(len(e.read_epub(make_book(self.dir, extra))[1]), 2)

    def test_damaged_and_huge_files(self):
        self.assertIn("encryption file is damaged", self.go(book=make_book(self.dir, {"META-INF/encryption.xml": "<not xml"}))[2])
        book = make_book(self.dir)
        data = book.read_bytes()
        book.write_bytes(data.replace(b"No heading here.", b"No heading HERE."))
        self.assertIn("damaged", self.go(book=book)[2])
        with unittest.mock.patch.object(e, "MAX_FILE", 1000):
            self.assertIn("too large", self.go(book=make_book(self.dir, {"OEBPS/two.xhtml": "<p>" + "a" * 2000}))[2])
        with unittest.mock.patch.object(e, "MAX_BOOK", 500):
            self.assertIn("too large", self.go()[2])

    def test_file_names_are_safe(self):
        self.assertEqual(e.file_name(1, "../..\\CON: a?"), "001 CON a.mp3")
        self.assertEqual(e.file_name(2, "???"), "002.mp3")

    def test_bad_files(self):
        bad = self.dir / "bad.epub"
        bad.write_text("hello")
        self.assertIn("not an EPUB", self.go(book=bad)[2])
        self.assertIn("does not exist", self.go(book=self.dir / "none.epub")[2])
        self.assertIn("file is missing", self.go(book=make_book(self.dir, drop=("OEBPS/two.xhtml",)))[2])


class ChunkTests(unittest.TestCase):
    def test_limits_and_no_lost_words(self):
        text = ["One two three. Four five six! Seven eight?", "x" * 45, "Short.", "End. " * 30]
        pieces = list(e.chunks(text, 20))
        self.assertTrue(all(0 < len(p) <= 20 for p in pieces))
        self.assertEqual("".join("".join(text).split()), "".join("".join(pieces).split()))

    def test_cuts_at_sentences(self):
        self.assertEqual(list(e.split_long("Hello there. Bye now.", 15)), ["Hello there.", "Bye now."])
        self.assertEqual(list(e.split_long("你好。再见。", 4)), ["你好。", "再见。"])


class MakeTests(Base):
    def test_plan_sends_nothing(self):
        code, out, _ = self.go()
        self.assertEqual((code, Api.calls), (0, []))
        self.assertIn("Nothing was sent", out)
        self.assertFalse((self.dir / "out").exists())

    def test_make_then_resume_costs_nothing(self):
        code, out, err = self.go("--make", "--yes")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(Api.calls), 2)
        path, key, body = Api.calls[0]
        self.assertEqual(path, "/v1/text-to-speech/XXxEgZQUteXm4aqJs5PQ?output_format=mp3_44100_128")
        self.assertEqual((key, body["model_id"]), ("k", "eleven_v4"))
        self.assertEqual((self.dir / "out" / "001 The First Day.mp3").read_bytes(), b"<1>")
        self.assertIn("002 Part 2.mp3", (self.dir / "out" / "playlist.m3u8").read_text(encoding="utf-8"))
        del os.environ["ELEVENLABS_API_KEY"]
        self.assertEqual(self.go("--make")[0], 0)
        os.environ["ELEVENLABS_API_KEY"] = "your key"
        self.assertEqual(self.go("--make")[0], 0)
        self.assertEqual(len(Api.calls), 2)

    def test_long_chapter_is_stitched_and_joined(self):
        book = make_book(self.dir, {"OEBPS/two.xhtml": "<p>" + "".join(f"Word {i:04d}. " for i in range(2400)) + "</p>"})
        self.assertEqual(self.go("--make", "--yes", "--chapters", "2", book=book)[0], 0)
        sent = [c[2].get("previous_request_ids") for c in Api.calls]
        self.assertEqual(sent, [None, ["req1"], ["req1", "req2"], ["req1", "req2", "req3"], ["req2", "req3", "req4"], ["req3", "req4", "req5"]])
        self.assertEqual((self.dir / "out" / "002 Part 2.mp3").read_bytes(), b"<1><2><3><4><5><6>")

    def test_repeated_text_is_paid_for_once(self):
        book = make_book(self.dir, {"OEBPS/two.xhtml": ONE})
        self.assertIn("Still to create: 52.", self.go(book=book)[1])
        self.assertEqual(self.go("--make", "--yes", book=book)[0], 0)
        self.assertEqual(len(Api.calls), 1)

    def test_v3_is_not_stitched(self):
        book = make_book(self.dir, {"OEBPS/two.xhtml": "<p>" + "".join(f"Word {i:04d}. " for i in range(600)) + "</p>"})
        self.go("--make", "--yes", "--chapters", "2", "--model", "eleven_v3", book=book)
        self.assertEqual(len(Api.calls), 2)
        self.assertNotIn("previous_request_ids", Api.calls[1][2])

    def test_stop_and_continue(self):
        Api.script = [200, 500]
        code, _, err = self.go("--make", "--yes")
        self.assertEqual((code, len(Api.calls)), (2, 2))
        self.assertIn("HTTP 500", err)
        self.assertEqual(self.go("--make", "--yes")[0], 0)
        self.assertEqual(len(Api.calls), 3)

    def test_slow_down_is_retried(self):
        Api.script = [429]
        self.assertEqual(self.go("--make", "--yes", "--chapters", "1")[0], 0)
        self.assertEqual(len(Api.calls), 2)

    def test_errors_are_explained(self):
        for status, words in ((401, "rejected the key"), (402, "paid ElevenLabs plan"), (404, "can't find this voice")):
            Api.script = [status]
            code, _, err = self.go("--make", "--yes", "--chapters", "1")
            self.assertEqual(code, 2)
            self.assertIn(words, err)

    def test_other_codes_are_shown(self):
        self.assertIn("404 model_not_found", e.explain(404, b'{"detail":{"code":"model_not_found"}}'))
        self.assertIn("402 other", e.explain(402, b'{"detail":{"code":"other"}}'))
        self.assertIn("HTTP 503", e.explain(503, b"<html>"))

    def test_key_never_follows_a_redirect(self):
        for status in (301, 302, 303, 307, 308):
            Api.calls, Api.script = [], [status]
            code, _, err = self.go("--make", "--yes", "--chapters", "1")
            self.assertEqual((code, len(Api.calls)), (2, 1))
            self.assertIn(f"HTTP {status}", err)

    def test_broken_key_is_refused_and_not_printed(self):
        for key in ("sk_one\nsk_two", "sk one", "sk_\u00e9"):
            os.environ["ELEVENLABS_API_KEY"] = key
            code, out, err = self.go("--make", "--yes")
            self.assertEqual((code, Api.calls), (2, []))
            self.assertNotIn("sk", out + err)

    def test_dropped_connection(self):
        Api.cut = 100
        code, _, err = self.go("--make", "--yes", "--chapters", "1")
        self.assertEqual((code, len(Api.calls)), (2, 1))
        self.assertIn("Connection to ElevenLabs failed", err)
        self.assertEqual(list((self.dir / "out" / "parts").iterdir()), [])

    def test_gives_up_when_told_to_slow_down_three_times(self):
        Api.script = [429, 429, 429]
        self.assertEqual(self.go("--make", "--yes", "--chapters", "1")[0], 2)
        self.assertEqual(len(Api.calls), 3)

    def test_plan_and_question_say_when_a_voice_uses_double_credits(self):
        for args, double in (((), True), (("--voice", "marcus"), True), (("--voice", "egdQA558M1sKeWXK6DIf"), True), (("--voice", "don"), False)):
            self.assertEqual("uses 2x credits" in self.go(*args)[1], double, args)
            with unittest.mock.patch("builtins.input", return_value="no") as ask:
                self.assertEqual(self.go("--make", *args)[0], 1)
            self.assertEqual("at 2x" in ask.call_args[0][0], double, args)
        self.assertEqual(Api.calls, [])

    def test_yes_and_own_voice(self):
        with unittest.mock.patch("builtins.input", return_value="y"):
            self.assertEqual(self.go("--make", "--voice", "my/ID")[0], 1)
        with unittest.mock.patch("builtins.input", return_value=" Yes "):
            self.assertEqual(self.go("--make", "--voice", "my/ID")[0], 0)
        self.assertTrue(Api.calls[0][0].startswith("/v1/text-to-speech/my%2FID?"))

    def test_playlist_keeps_earlier_chapters(self):
        self.go("--make", "--yes", "--chapters", "2")
        self.go("--make", "--yes", "--chapters", "1")
        lines = (self.dir / "out" / "playlist.m3u8").read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[2::2], ["001 The First Day.mp3", "002 Part 2.mp3"])

    def test_mp3_parts_are_joined_without_tags(self):
        frame = b"\xff\xfb\x90\x00" + b"a" * 413  # 128 kbps, 44.1 kHz stereo: 417 bytes
        info = b"\xff\xfb\x90\x00" + bytes(32) + b"Info" + bytes(377)
        id3 = b"ID3\x04\x00\x00\x00\x00\x01\x02" + bytes(130)
        self.assertEqual(e.bare_mp3(id3 + info + frame * 3 + b"TAG" + bytes(125)), frame * 3)
        self.assertEqual(e.bare_mp3(frame * 3), frame * 3)
        mono = b"\xff\xfb\x90\xc0" + bytes(17) + b"Xing" + bytes(392)
        self.assertEqual(e.bare_mp3(mono + frame), frame)
        crc = b"\xff\xfa\x90\xc0\x12\x34" + bytes(17) + b"Info" + bytes(390)
        self.assertEqual(e.bare_mp3(crc + frame), frame)
        low = b"\xff\xf3\x40\xc0" + bytes(9) + b"Xing" + bytes(87)  # MPEG-2, 32 kbps, 22.05 kHz: 104 bytes
        self.assertEqual(e.bare_mp3(low + frame), frame)

    def test_needs_key_and_consent(self):
        with unittest.mock.patch("builtins.input", return_value="no"):
            self.assertEqual(self.go("--make")[0], 1)
        with unittest.mock.patch("builtins.input", side_effect=EOFError):
            self.assertEqual(self.go("--make")[0], 1)
        del os.environ["ELEVENLABS_API_KEY"]
        self.assertIn("Set ELEVENLABS_API_KEY", self.go("--make", "--yes")[2])
        self.assertEqual(Api.calls, [])

    def test_chapter_choice(self):
        self.assertIn("chapters 1 to 2", self.go("--chapters", "3")[2])
        out = self.go("--chapters", "2-")[1]
        self.assertNotIn("The First Day", out)
        self.assertIn("Part 2", out)
        self.assertIn("Can't read", self.go("--chapters", "a")[2])


if __name__ == "__main__":
    unittest.main()
