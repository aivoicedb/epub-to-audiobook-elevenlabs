#!/usr/bin/env python3
"""Turn an EPUB into one MP3 per chapter with ElevenLabs. Python 3.9+, no dependencies."""
import argparse
import hashlib
import http.client
import json
import os
import posixpath
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib
from html.parser import HTMLParser
from pathlib import Path

# AIVoiceDB catalog voices. We promote these and may earn rewards when you use them. Colby and Marcus earn us more.
VOICES = {
    "colby": ("XXxEgZQUteXm4aqJs5PQ", "warm Southern storytelling, memoir and history", 177),
    "marcus": ("egdQA558M1sKeWXK6DIf", "business, self-help and other brisk nonfiction", 206),
    "don": ("8IbUB2LiiCZ85IJAHNnZ", "long audiobooks and documentaries", 161),
    "summer": ("AKwz5NMYNqYa2epAwn6M", "sleep stories and meditation", 125),
    "jake": ("ev2kMR9ZJZZsemuogS5u", "true crime, mystery and thrillers", 193),
    "dean": ("5OIl3MClvHTQsNIdLybn", "horror and noir", 157),
}
# These have a custom rate, so ElevenLabs charges extra credits. The multiplier can vary by plan.
DOUBLE_CREDITS = {VOICES["colby"][0], VOICES["marcus"][0]}
# Characters per request that ElevenLabs allows: https://elevenlabs.io/docs/overview/models
LIMITS = {
    "eleven_v4": 100000,
    "eleven_v4_turbo": 100000,
    "eleven_v3": 5000,
    "eleven_flash_v2_5": 40000,
    "eleven_multilingual_v2": 10000,
}
NO_STITCHING = {"eleven_v3"}
CHUNK = 5000
MAX_FILE = 20_000_000  # bytes read from one file inside the EPUB
MAX_BOOK = 200_000_000  # bytes read from the whole EPUB
FONT_ALGORITHMS = {
    "http://www.idpf.org/2008/embedding",
    "http://ns.adobe.com/pdf/enc#RC",
}
BLOCKS = {
    "p", "div", "section", "article", "blockquote", "li", "ul", "ol", "br", "hr", "tr",
    "table", "figure", "figcaption", "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6",
    "dl", "dt", "dd", "pre", "caption",
}
HEADINGS = {"h1", "h2"}
SHORT = 300  # text before a heading that is shorter than this belongs to that heading
PAGES = ("application/xhtml+xml", "text/html")
SKIP = {"script", "style", "head", "svg", "math", "rt", "rp"}
VOID = {"br", "hr", "img", "meta", "link", "input", "col", "wbr", "source", "area", "base", "embed", "track", "param"}


class Problem(Exception):
    """An error with a message for the user."""


class Reader(HTMLParser):
    """Collects sections of [heading, paragraphs]. Drops footnote markers."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.sections, self.buffer = [["", []]], []
        self.skipping, self.heading = [], None

    def flush(self):
        text = re.sub(r"\s+", " ", "".join(self.buffer)).strip()
        self.buffer = []
        if not text:
            return
        heading, self.heading = self.heading, None
        title, paragraphs = self.sections[-1]
        if heading and (title and paragraphs != [title] or sum(map(len, paragraphs)) >= SHORT):
            self.sections.append([text, [text]])
            return
        paragraphs.append(text)
        if heading and not title:
            self.sections[-1][0] = text

    def handle_starttag(self, tag, attrs):
        if self.skipping:
            last = self.skipping[-1]
            if last in ("rt", "rp") and tag in ("rt", "rp", "rb", "rtc"):
                self.skipping.pop()  # HTML lets these end without a closing tag
            elif (last not in SKIP or last in ("head", "rt", "rp")) and (tag == "body" or tag in BLOCKS):
                self.skipping = []  # the page head, reading aids and footnote markers never hold paragraphs
            else:
                if tag == last:
                    self.skipping.append(tag)
                return
        if tag in SKIP or "noteref" in (dict(attrs).get("epub:type") or "").split():
            if tag not in VOID:
                self.skipping.append(tag)
            return
        self.boundary(tag)
        if tag in HEADINGS:
            self.heading = tag

    def handle_startendtag(self, tag, attrs):
        if not self.skipping:
            self.boundary(tag)

    def handle_endtag(self, tag):
        if self.skipping:
            last = self.skipping[-1]
            if tag == last:
                self.skipping.pop()
                return
            aid = last in ("rt", "rp")
            if not (aid and tag == "ruby") and not (tag in BLOCKS and (aid or last not in SKIP)):
                return
            self.skipping = []
        self.boundary(tag)
        if tag == self.heading:
            self.heading = None

    def boundary(self, tag):
        if tag in ("td", "th") or (tag == "br" and self.heading):
            self.buffer.append(" ")
        elif tag in BLOCKS:
            self.flush()

    def unknown_decl(self, data):
        if data.startswith("CDATA["):
            self.handle_data(data[6:])

    def handle_data(self, data):
        if not self.skipping:
            self.buffer.append(data)


def local(tag):
    return tag.rsplit("}", 1)[-1]


def decode(raw):
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return raw.decode("utf-32", "replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", "replace")
    if re.match(rb"(?:[ \t\r\n]\x00)*<\x00", raw):
        return raw.decode("utf-16-le", "replace")
    if re.match(rb"(?:\x00[ \t\r\n])*\x00<", raw):
        return raw.decode("utf-16-be", "replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        named = re.search(rb"""(?:encoding|charset)\s*=\s*["']?([\w-]+)""", raw[:1024], re.I)
        try:
            return raw.decode(named[1].decode() if named else "utf-8", "replace")
        except (LookupError, UnicodeError):
            return raw.decode("utf-8", "replace")


def read_epub(path):
    """Return (book title, [(chapter title, [paragraphs])])."""
    try:
        book = zipfile.ZipFile(path)
    except FileNotFoundError:
        raise Problem(f"{path} does not exist.")
    except (zipfile.BadZipFile, OSError):
        raise Problem(f"{path} is not an EPUB file.")
    budget = MAX_BOOK

    def read(name):
        nonlocal budget
        try:
            with book.open(name) as file:
                data = file.read(MAX_FILE + 1)
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError):
            raise Problem(f"Can't read {name} in this EPUB. The file is damaged or has a password.")
        budget -= len(data)
        if len(data) > MAX_FILE or budget < 0:
            raise Problem("This EPUB is too large to read safely.")
        return data

    with book:
        names = set(book.namelist())
        if "META-INF/encryption.xml" in names:
            try:
                encryption = ET.fromstring(read("META-INF/encryption.xml"))
            except ET.ParseError:
                raise Problem("Can't tell if this EPUB is copy-protected, because its encryption file is damaged.")
            for node in encryption.iter():
                if local(node.tag) == "EncryptionMethod" and node.get("Algorithm") not in FONT_ALGORITHMS:
                    raise Problem("This EPUB is copy-protected. This tool does not remove protection.")
        try:
            container = ET.fromstring(read("META-INF/container.xml"))
            opf = next(n.get("full-path") for n in container.iter() if local(n.tag) == "rootfile")
            package = ET.fromstring(read(posixpath.normpath(opf)))
        except (KeyError, StopIteration, TypeError, ET.ParseError):
            raise Problem(f"{path} is missing the files that describe an EPUB.")
        title, items, spine = "", {}, []
        for node in package.iter():
            name = local(node.tag)
            if name == "title" and not title:
                title = (node.text or "").strip()
            elif name == "item":
                items[node.get("id")] = (node.get("href") or "", (node.get("properties") or "").split(), node.get("media-type"))
            elif name == "itemref" and node.get("linear") != "no":
                spine.append(node.get("idref"))
        chapters = []
        for ref in spine:
            href, properties, kind = items.get(ref, ("", [], None))
            if not href or "nav" in properties or (kind or PAGES[0]).split(";")[0].strip().lower() not in PAGES:
                continue
            href = urllib.parse.unquote(href.split("#")[0])
            name = posixpath.normpath(posixpath.join(posixpath.dirname(opf), href))
            if name not in names:
                raise Problem(f"The EPUB lists {name}, but the file is missing.")
            reader = Reader()
            reader.feed(decode(read(name)))
            reader.close()
            reader.flush()
            for index, (heading, paragraphs) in enumerate(reader.sections):
                if not paragraphs:
                    continue
                if index == 0 and not heading and len(reader.sections) > 1 and chapters:
                    chapters[-1][1].extend(paragraphs)  # the end of a chapter that began in the last file
                else:
                    chapters.append((heading or f"Part {len(chapters) + 1}", paragraphs))
    if not chapters:
        raise Problem("No text found. The book may be made of images.")
    return title or Path(path).stem, chapters


def split_long(text, size):
    """Split one paragraph at sentence ends, then at spaces, then anywhere."""
    while len(text) > size:
        window = text[:size]
        ends = [m.end() for m in re.finditer(r"[.!?。！？][\"'”’)]*(?:\s|(?<=[。！？]))", window)]
        cut = ends[-1] if ends else window.rfind(" ") + 1 or size
        yield text[:cut].strip()
        text = text[cut:].strip()
    if text:
        yield text


def chunks(paragraphs, size):
    """Join paragraphs into pieces of at most `size` characters."""
    piece = ""
    for paragraph in paragraphs:
        for part in split_long(paragraph, size):
            if piece and len(piece) + 2 + len(part) > size:
                yield piece
                piece = part
            else:
                piece = f"{piece}\n\n{part}" if piece else part
    if piece:
        yield piece


def explain(status, body):
    try:
        detail = json.loads(body).get("detail")
        code = (detail.get("code") or detail.get("status") or "") if isinstance(detail, dict) else str(detail or "")
    except (ValueError, AttributeError):
        code = ""
    if status == 401:
        return "ElevenLabs rejected the key, or the account is out of credits." + (f" ({code})" if code else "")
    if status == 402:
        if code not in ("", "paid_plan_required"):
            return f"ElevenLabs asked for payment. (402 {code})"
        return "This voice needs a paid ElevenLabs plan over the API. (402)"
    if status == 404:
        if code not in ("", "voice_not_found"):
            return f"ElevenLabs can't find something in this request. (404 {code})"
        return "ElevenLabs can't find this voice ID. (404)"
    return f"ElevenLabs returned HTTP {status}." + (f" ({code})" if code else "")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect, because that would send the API key to another address."""

    def redirect_request(self, *args):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def speak(text, voice, model, key, previous):
    """Return (mp3 bytes, request id, characters charged). Retries only when told to slow down."""
    base = os.environ.get("ELEVENLABS_BASE_URL", "https://api.elevenlabs.io").rstrip("/")
    body = {"text": text, "model_id": model}
    if previous and model not in NO_STITCHING:
        body["previous_request_ids"] = previous[-3:]
    request = urllib.request.Request(
        f"{base}/v1/text-to-speech/{urllib.parse.quote(voice, safe='')}?output_format=mp3_44100_128",
        data=json.dumps(body).encode(),
        headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
    )
    for wait in (5, 20, None):
        try:
            with OPENER.open(request, timeout=600) as response:
                audio = response.read()
                if not audio:
                    raise Problem("ElevenLabs returned no audio.")
                return audio, response.headers.get("request-id"), response.headers.get("character-cost")
        except urllib.error.HTTPError as error:
            message = explain(error.code, error.read())
            if error.code != 429 or wait is None:
                raise Problem(message)
            print(f"  ElevenLabs asked us to slow down. Trying again in {wait} seconds.")
            time.sleep(float(os.environ.get("EPUB2AUDIOBOOK_WAIT", wait)))
        except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
            raise Problem(f"Connection to ElevenLabs failed: {getattr(error, 'reason', error)}")


def save(path, data):
    """Write to a temporary file first, so a stopped run never leaves half a file."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def bare_mp3(data):
    """Drop tags and the length header, so joined parts play and show the right length."""
    if data[:3] == b"ID3" and len(data) > 10:
        size = (data[6] & 127) << 21 | (data[7] & 127) << 14 | (data[8] & 127) << 7 | data[9] & 127
        data = data[10 + size + (10 if data[5] & 16 else 0):]
    if data[-128:-125] == b"TAG":
        data = data[:-128]
    if len(data) > 40 and data[0] == 0xFF and data[1] & 0xE6 == 0xE2 and data[1] & 0x18 != 0x08:  # MPEG layer III
        mpeg1, mono = data[1] & 0x18 == 0x18, data[3] >> 6 == 3
        start = 4 + (0 if data[1] & 1 else 2) + ((17 if mono else 32) if mpeg1 else (9 if mono else 17))
        rates = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320) if mpeg1 else (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
        rate, hertz = data[2] >> 4, data[2] >> 2 & 3
        if data[start:start + 4] in (b"Xing", b"Info") and 0 < rate < 15 and hertz < 3:
            hertz = (44100, 48000, 32000)[hertz] // {3: 1, 2: 2, 0: 4}.get(data[1] >> 3 & 3, 1)
            data = data[(144 if mpeg1 else 72) * rates[rate - 1] * 1000 // hertz + (data[2] >> 1 & 1):]
    return data


def join(paths, target):
    temporary = target.with_name(target.name + ".tmp")
    with open(temporary, "wb") as file:
        for path in paths:
            file.write(bare_mp3(path.read_bytes()))
    os.replace(temporary, target)


def file_name(number, title):
    clean = re.sub(r"[^\w\- ]+", "", title).strip()[:60].strip()
    return f"{number:03d} {clean}".strip() + ".mp3"


def pick(chapters, wanted):
    """Turn '1-3,7' into a list of (number, title, paragraphs)."""
    numbered = [(i, title, text) for i, (title, text) in enumerate(chapters, 1)]
    if not wanted:
        return numbered
    keep = set()
    for part in wanted.split(","):
        match = re.fullmatch(r"\s*(\d+)(?:\s*(-)\s*(\d+)?)?\s*", part)
        if not match:
            raise Problem(f"Can't read --chapters {wanted}. Use a form like 1-3,7 or 2-.")
        first, last = int(match[1]), int(match[3] or (len(chapters) if match[2] else match[1]))
        if not 1 <= first <= last <= len(chapters):
            raise Problem(f"This book has chapters 1 to {len(chapters)}.")
        keep.update(range(first, last + 1))
    return [chapter for chapter in numbered if chapter[0] in keep]


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Turn an EPUB into one MP3 per chapter with ElevenLabs.")
    parser.add_argument("epub", help="the book")
    parser.add_argument("--make", action="store_true", help="create the audio; without this, only show the plan")
    parser.add_argument("--voice", default="colby", help=f"{', '.join(VOICES)}, or any ElevenLabs voice ID (default: colby)")
    parser.add_argument("--model", default="eleven_v4", choices=sorted(LIMITS), help="default: eleven_v4")
    parser.add_argument("--chapters", help="for example 1-3,7 or 2-")
    parser.add_argument("--out", help="output folder (default: named after the book file)")
    parser.add_argument("--yes", action="store_true", help="don't ask before spending credits")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except Problem as problem:
        print(f"Error: {problem}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to continue.", file=sys.stderr)
        return 130


def run(args):
    title, chapters = read_epub(args.epub)
    voice, note, wpm = VOICES.get(args.voice.lower(), (args.voice, "your own choice", 160))
    size = min(CHUNK, LIMITS[args.model])
    out = Path(args.out) if args.out else Path(Path(args.epub).stem + " audiobook")
    parts = out / "parts"
    plan, missing = [], {}
    print(f"{title}\n")
    for number, name, paragraphs in pick(chapters, args.chapters):
        pieces = []
        for text in chunks(paragraphs, size):
            key = hashlib.sha256(json.dumps([voice, args.model, text]).encode()).hexdigest()[:24]
            path = parts / f"{key}.mp3"
            pieces.append((text, path))
            if not path.exists():
                missing[path] = len(text)
        plan.append((number, name, pieces))
        words = sum(len(p.split()) for p in paragraphs)
        print(f"{number:4d}  {name[:50]:50}  {sum(len(t) for t, _ in pieces):8,} characters  about {max(1, round(words / wpm))} min")
    new = sum(missing.values())
    total = sum(len(t) for _, _, pieces in plan for t, _ in pieces)
    print(f"\nVoice: {args.voice} ({note}). Model: {args.model}.")
    print(f"Total: {total:,} characters. Still to create: {new:,}.")
    if voice in DOUBLE_CREDITS:
        print("This voice uses 2x credits, though that can vary by plan. For the standard rate, use --voice don.")
    if not args.make:
        print("\nNothing was sent. Add --make to create the audio.")
        return 0
    api_key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if new and not api_key:
        raise Problem("Set ELEVENLABS_API_KEY first.")
    if new and not all(33 <= ord(letter) <= 126 for letter in api_key):
        raise Problem("ELEVENLABS_API_KEY has a space, line break or other character that can't be in a key.")
    if new and not args.yes:
        try:
            answer = input(f"\nThis uses your ElevenLabs credits for {new:,} characters{' at 2x' if voice in DOUBLE_CREDITS else ''}. Type yes to continue: ")
        except EOFError:
            answer = ""
        if answer.strip().lower() != "yes":
            print("Nothing was sent.")
            return 1
    parts.mkdir(parents=True, exist_ok=True)
    charged = 0
    for number, name, pieces in plan:
        previous = []
        for index, (text, path) in enumerate(pieces, 1):
            if path.exists():
                previous = []
                continue
            print(f"  Chapter {number}, part {index} of {len(pieces)}")
            audio, request_id, cost = speak(text, voice, args.model, api_key, previous)
            save(path, audio)
            charged += int(cost) if (cost or "").isdigit() else 0
            previous = (previous + [request_id])[-3:] if request_id else []
        join([path for _, path in pieces], out / file_name(number, name))
    playlist = ["#EXTM3U"]
    for number, name, _ in pick(chapters, None):
        if (out / file_name(number, name)).exists():
            playlist += [f"#EXTINF:-1,{name}", file_name(number, name)]
    save(out / "playlist.m3u8", ("\n".join(playlist) + "\n").encode())
    print(f"\nDone: {len(plan)} chapters in {out}")
    if charged:
        print(f"ElevenLabs reported a cost of {charged:,} characters.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
