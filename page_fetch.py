"""Fetch bounded text from public source pages."""
from __future__ import annotations

import base64
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import urllib.parse
import zlib
from html.parser import HTMLParser

TIMEOUT = 8
MAX_BYTES = 1024 * 1024
MAX_TEXT = 12000
# Checking needs the complete extracted source, including long reports. Keep
# writing's smaller limits while bounding both compressed and expanded input.
CHECK_MAX_BYTES = 8 * 1024 * 1024
CHECK_MAX_TEXT = 256000
MAX_REDIRECTS = 5
MAX_IMAGE_BYTES = 2 * 1024 * 1024
# Exact inline UI glyphs inspected on these publishers. A changed glyph or an
# SVG merely calling itself an icon is not automatically considered decorative.
UI_GLYPHS = {
    "www.theverge.com": {
        "ccb22c63f4a4d96a642c9fec164e26abf2554b0eb3d74e26c05e2fb3e58032a8",
        "10a464f85fa7e66ba8ba188b341575bb2f70937bfd2c04131a92aa84e56b4b4f",
        "db714e9e1569b21bea52dce8fe3bf756c0060a0ec6a4b7d3913bd0cc75db8f76",
        "fd26631131dedced83341d49110116aa2ed3eaeb2af59f3f2507a1a4a0807cc5",
        "d703e692b997d645b14f6099555361ceb3db9eb7bd2657796f0571b627177ac6",
        "668280c3480f6030ec5a67e3d5b4d6b5093fdb6a96fa22db25876bc15350aeee",
    },
    "techcrunch.com": {
        "6e8feca332080d12f3356053b6e25c5aad223ec730753496278498b7836a1a27",
    },
    "arstechnica.com": {
        "6eb54c4af54ada77f768d25ebb32d7b1ee74f70a5ac54dea6cdfd072e0ae078b",
        "0a7118e7cf845f71ec7c312295bce30ffed0377c68253bc777a3e612f1a3d915",
        "613865dc454b7d90268822d13138acc6565f198ba5dc7cfd671e2d3764487d82",
        "b2254d4cfbb98ff547f0b824c7d2e026f297821292d20f1d524f78716e808425",
    },
}

# Match recognizable page chrome, not arbitrary occurrences within words.
CHROME = re.compile(
    r"(?:^|[\s_-])(?:nav(?:igation)?|menu|sidebar|rail|related|"
    r"recommend(?:ed|ations?)?|most[\s_-]+(?:popular|read)|recirc(?:ulation)?|"
    r"social|share|newsletter)(?:$|[\s_-])", re.IGNORECASE,
)
VOID_TAGS = frozenset(("area", "base", "br", "col", "embed", "hr", "img",
                       "input", "link", "meta", "param", "source", "track", "wbr"))


def page_chrome(tag, attrs, article_header=False, publisher=""):
    attrs = dict(attrs)
    # Hugging Face renders engagement widgets alongside its articles. Their
    # mutable votes and comments are not the publisher's article evidence.
    if (publisher == "huggingface.co" and tag == "div" and
            attrs.get("data-target") in ("UpvoteControl", "DiscussionEvents")):
        return True
    if tag in ("script", "style", "noscript", "template", "nav", "footer", "aside") or (
            tag == "header" and not article_header):
        return True
    if (attrs.get("role") or "").lower() in ("navigation", "banner", "contentinfo", "complementary", "dialog"):
        return True
    if (attrs.get("aria-hidden") or "").lower() == "true":
        return True
    return tag in ("div", "section", "ul", "ol") and any(
        CHROME.search(attrs.get(key) or "") for key in ("id", "class", "aria-label")
    )


class Paragraphs(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.paragraphs = []
        self.blocks = []
        self.hidden_tag = None
        self.hidden_depth = 0
        self.list_depth = 0
        self.visual_evidence = False

    def close_item(self):
        # HTML permits omitted </li> tags. Close the item at this list depth,
        # including an unclosed paragraph, without closing its parent list item.
        for index in range(len(self.blocks) - 1, -1, -1):
            if self.blocks[index][0] == "li" and self.blocks[index][2] == self.list_depth:
                while len(self.blocks) > index:
                    self.finish_paragraph()
                    self.blocks.pop()
                break

    def handle_starttag(self, tag, attrs):
        if self.hidden_tag:
            if tag == self.hidden_tag:
                self.hidden_depth += 1
        elif tag not in VOID_TAGS and page_chrome(tag, attrs):
            self.hidden_tag = tag
            self.hidden_depth = 1
        else:
            # The paragraph extractor cannot read numbers or qualifications in
            # visual material. A caption or alt text is not a transcription.
            # Refuse to certify the page as complete, even if prose is present.
            if tag in ("img", "svg", "canvas", "table", "iframe", "object", "embed", "video"):
                self.visual_evidence = True
            if tag in ("ul", "ol"):
                self.list_depth += 1
            elif tag == "li":
                self.close_item()
            elif tag == "p" and self.blocks and self.blocks[-1][0] == "p":
                self.finish_paragraph()
                self.blocks.pop()
            if tag in ("p", "li"):
                self.finish_paragraph()
                self.blocks.append((tag, [], self.list_depth))
            elif tag == "br" and self.blocks:
                self.blocks[-1][1].append(" ")

    def handle_endtag(self, tag):
        if self.hidden_tag:
            if tag == self.hidden_tag:
                self.hidden_depth -= 1
                if not self.hidden_depth:
                    self.hidden_tag = None
        elif tag in ("ul", "ol"):
            self.close_item()
            self.list_depth = max(0, self.list_depth - 1)
        elif tag == "li":
            self.close_item()
        elif self.blocks and tag == self.blocks[-1][0]:
            self.finish_paragraph()
            self.blocks.pop()

    def handle_data(self, data):
        if self.blocks and not self.hidden_tag:
            self.blocks[-1][1].append(data)

    def finish_paragraph(self):
        if self.blocks:
            current = self.blocks[-1][1]
            text = " ".join("".join(current).split())
            if text:
                self.paragraphs.append(text)
            current.clear()


BLOCK_TAGS = frozenset((
    "address", "article", "blockquote", "br", "caption", "dd", "details",
    "div", "dl", "dt", "figcaption", "figure", "h1", "h2", "h3", "h4",
    "h5", "h6", "hr", "li", "main", "ol", "p", "pre", "section",
    "summary", "ul",
))


class EvidenceText(HTMLParser):
    """Extract visible text, including article headers, in page order."""
    def __init__(self, publisher=""):
        super().__init__(convert_charrefs=True)
        self.paragraphs = []
        self.current = []
        self.hidden_tag = None
        self.hidden_depth = 0
        self.article_depth = 0
        self.main_depth = 0
        self.publisher = publisher

    def finish(self):
        text = " ".join("".join(self.current).split())
        if text:
            self.paragraphs.append(text)
        self.current.clear()

    def complete(self):
        self.finish()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.hidden_tag:
            if tag == self.hidden_tag:
                self.hidden_depth += 1
            return
        style = attrs.get("style") or ""
        invisible = ("hidden" in attrs or
                     re.search(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:;|$)",
                               style, re.I) or
                     (tag == "iframe" and attrs.get("width") == "0" and attrs.get("height") == "0"))
        if tag == "head" or invisible or page_chrome(
                tag, attrs.items(), bool(self.article_depth or self.main_depth), self.publisher):
            if tag not in VOID_TAGS:
                self.hidden_tag, self.hidden_depth = tag, 1
            return
        if tag in BLOCK_TAGS:
            self.finish()
        if tag == "article":
            self.article_depth += 1
        elif tag == "main":
            self.main_depth += 1
        if tag in ("svg", "canvas", "iframe", "object", "video"):
            self.hidden_tag, self.hidden_depth = tag, 1

    def handle_endtag(self, tag):
        if self.hidden_tag:
            if tag == self.hidden_tag:
                self.hidden_depth -= 1
                if not self.hidden_depth:
                    self.hidden_tag = None
            return
        if tag in BLOCK_TAGS:
            self.finish()
        if tag == "article":
            self.article_depth = max(0, self.article_depth - 1)
        elif tag == "main":
            self.main_depth = max(0, self.main_depth - 1)

    def handle_data(self, data):
        if not self.hidden_tag:
            self.current.append(data)


class Visuals(HTMLParser):
    """Conservatively retain visible visuals, not just ones with chart-like labels."""
    def __init__(self, publisher=""):
        super().__init__(convert_charrefs=True)
        self.content_depth = 0
        self.picture_depth = 0
        self.hidden_tag = None
        self.hidden_depth = 0
        self.visuals = []
        self.capture = None
        self.capture_depth = 0
        self.publisher = publisher
        self.control_buttons = []
        self.ancestors = []

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.capture is not None:
            self.capture.append(["start", tag, sorted(attrs.items())])
            if tag not in VOID_TAGS:
                self.capture_depth += 1
            return
        if self.hidden_tag:
            if tag == self.hidden_tag:
                self.hidden_depth += 1
            return
        style = attrs.get("style") or ""
        if (tag == "head" or "hidden" in attrs or
                re.search(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:;|$)", style, re.I) or
                page_chrome(tag, attrs.items(), bool(self.content_depth), self.publisher)):
            if tag not in VOID_TAGS:
                self.hidden_tag, self.hidden_depth = tag, 1
            return
        if tag in ("article", "main"):
            self.content_depth += 1
        if tag == "button":
            label = (attrs.get("aria-label") or "").strip().lower()
            self.control_buttons.append(bool(re.fullmatch(
                r"(?:open |close )?(?:text settings(?: dropdown)?|search|menu|share)", label)))
        # Ars's section badge sits directly inside the upper-deck navigation
        # label. Do not exempt other SVGs, even if they use icon-like classes.
        badge = (self.publisher == "arstechnica.com" and len(self.ancestors) >= 2
                 and self.ancestors[-1][0] == "span"
                 and "upper-deck__icon" in self.ancestors[-1][1]
                 and self.ancestors[-2][0] == "div"
                 and "upper-deck" in self.ancestors[-2][1])
        # Preserve Verge control glyphs for exact-record recognition and fingerprinting.
        # Other publishers retain their existing control behavior.
        if (tag == "svg" and (badge or (self.publisher != "www.theverge.com" and any(self.control_buttons))) and
                not re.search(r"chart|graph|plot|data|diagram", " ".join(
                    attrs.get(k) or "" for k in ("class", "id", "aria-label", "role")), re.I)):
            self.hidden_tag, self.hidden_depth = tag, 1
            return
        if tag == "picture":
            self.picture_depth += 1
        if tag == "source" and self.picture_depth:
            # The selected image may come from srcset, not the fallback img.
            self.visuals.append([["start", tag, sorted(attrs.items())]])
        if tag in ("img", "svg", "canvas", "table", "iframe", "object", "embed", "video"):
            record = [["start", tag, sorted(attrs.items())]]
            self.visuals.append(record)
            if tag not in VOID_TAGS:
                self.capture, self.capture_depth = record, 1
            return
        if tag not in VOID_TAGS:
            self.ancestors.append((tag, (attrs.get("class") or "").split()))

    def handle_endtag(self, tag):
        if self.capture is not None:
            self.capture.append(["end", tag])
            self.capture_depth -= 1
            if not self.capture_depth:
                self.capture = None
            return
        if self.hidden_tag:
            if tag == self.hidden_tag:
                self.hidden_depth -= 1
                if not self.hidden_depth:
                    self.hidden_tag = None
            return
        if tag in ("article", "main"):
            self.content_depth = max(0, self.content_depth - 1)
        if tag == "button":
            if self.control_buttons:
                self.control_buttons.pop()
        if tag == "picture":
            self.picture_depth = max(0, self.picture_depth - 1)
        for i in range(len(self.ancestors) - 1, -1, -1):
            if self.ancestors[i][0] == tag:
                del self.ancestors[i:]
                break

    def handle_data(self, data):
        if self.capture is not None:
            self.capture.append(["text", data])


def verge_image_family(url):
    """Recognize the observed CDN transformation, preserving crop and path."""
    if any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return None
    try:
        p = urllib.parse.urlsplit(url)
        if (p.scheme != "https" or p.netloc != "platform.theverge.com"
                or not p.path.startswith("/") or "#" in url):
            return None
        # Restrict syntax as well as values: encoded keys, duplicates, extra
        # parameters and ambiguous encodings are not known transformations.
        fields = p.query.split("&")
        if len(fields) != 4 or any("=" not in field for field in fields):
            return None
        pairs = [field.split("=", 1) for field in fields]
        params = dict(pairs)
        if (len(params) != 4 or set(params) != {"quality", "strip", "crop", "w"}
                or params["quality"] != "90" or params["strip"] != "all"
                or not re.fullmatch(r"[0-9]+(?:%2C[0-9]+){3}", params["crop"])
                or not re.fullmatch(r"[1-9][0-9]{0,5}", params["w"])):
            return None
        return (p.path, params["crop"]), int(params["w"])
    except ValueError:
        return None


def decorative_images(visuals, page_url):
    """Return raster URLs eligible for visual inspection, or None if uncertain.

    Never trust alt text to identify a chart. Only known publisher resize
    conventions are treated as alternative sizes of the same image.
    """
    publisher = (urllib.parse.urlsplit(page_url).hostname or "").lower()
    images = []
    verge_families = {}
    for record in visuals:
        _, tag, pairs = record[0]
        attrs = dict(pairs)
        if tag == "svg":
            raw = json.dumps(record, ensure_ascii=True, separators=(",", ":")).encode("ascii")
            if hashlib.sha256(raw).hexdigest() not in UI_GLYPHS.get(publisher, set()):
                return None
            continue
        if tag != "img":
            return None
        src = attrs.get("src") or ""
        # A known loading spinner is interface chrome, not article evidence.
        if (publisher == "arstechnica.com" and attrs.get("alt") == "Loading" and
                src == "https://cdn.arstechnica.net/wp-content/themes/ars-v9/public/images/firework-loader.1aaa7fe5bba8356d.gif"):
            continue
        if not src.startswith(("https://", "http://")):
            return None
        candidates = []
        srcset = attrs.get("srcset")
        if publisher == "www.theverge.com":
            original = verge_image_family(src)
            if original is None:
                return None
            choices = [(src, original[1])]
            descriptors = set()
            descriptor_type = None
            if srcset is not None:
                for entry in srcset.split(","):
                    match = re.fullmatch(r"\s*(\S+)\s+([1-9][0-9]*w|(?:[1-9][0-9]*(?:\.[0-9]+)?|0\.[0-9]*[1-9][0-9]*)x)\s*", entry)
                    if not match:
                        return None
                    candidate, descriptor = match.groups()
                    family = verge_image_family(candidate)
                    if (family is None or family[0] != original[0]
                            or descriptor in descriptors
                            or (descriptor_type and descriptor_type != descriptor[-1])
                            or (descriptor.endswith("w") and int(descriptor[:-1]) != family[1])):
                        return None
                    descriptors.add(descriptor)
                    descriptor_type = descriptor[-1]
                    choices.append((candidate, family[1]))
            best = max(choices, key=lambda item: item[1])
            previous = verge_families.get(original[0])
            if previous is None:
                verge_families[original[0]] = (len(images), best[1])
                images.append(best[0])
            elif best[1] > previous[1]:
                images[previous[0]] = best[0]
                verge_families[original[0]] = (previous[0], best[1])
            continue
        if srcset:
            for entry in srcset.split(", "):
                match = re.fullmatch(r"(\S+)\s+\d+[wx]", entry.strip())
                if not match:
                    return None
                candidates.append(match[1])
            def family(url):
                p = urllib.parse.urlsplit(url)
                if (publisher == "techcrunch.com" and p.hostname == "techcrunch.com"
                        and not p.fragment and (not p.query or re.fullmatch(r"(?:w=\d+|resize=\d+,\d+)", p.query))):
                    return (p.scheme, p.netloc, p.path)
                if (publisher == "arstechnica.com" and p.hostname == "cdn.arstechnica.net"
                        and not p.query and not p.fragment):
                    path = re.sub(r"-\d+x\d+(?:-\d+)?(?=\.[^.]+$)", "", p.path)
                    return (p.scheme, p.netloc, path)
                return None
            original = family(src)
            if original is None or any(family(candidate) != original for candidate in candidates):
                return None
        if src not in images:
            images.append(src)
    return images if len(images) <= 4 else None


def fetch_raster(url):
    """Fetch a bounded raster image with the same public-address protections."""
    for redirects in range(MAX_REDIRECTS + 1):
        if any(ord(c) <= 32 or ord(c) == 127 for c in url):
            raise ValueError("invalid URL")
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme.lower() not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None):
            raise ValueError("invalid URL")
        host = parts.hostname.encode("idna").decode("ascii")
        secure = parts.scheme.lower() == "https"
        port = parts.port or (443 if secure else 80)
        if parts.port == 0:
            raise ValueError("invalid port")
        connection = PinnedConnection(host, port, public_addresses(host, port), secure)
        try:
            path = urllib.parse.quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
            if parts.query:
                path += "?" + urllib.parse.quote(parts.query, safe="/%?:@!$&'()*+,;=-._~")
            connection.request("GET", path, headers={"Accept": "image/jpeg,image/png,image/webp",
                                                     "User-Agent": "news-site/1.0"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location or redirects == MAX_REDIRECTS:
                    raise ValueError("invalid redirect")
                url = urllib.parse.urljoin(url, location)
                continue
            mime = response.headers.get_content_type()
            if response.status != 200 or mime not in ("image/jpeg", "image/png", "image/webp"):
                raise ValueError("unsupported image")
            length = response.length
            if length is not None and length > MAX_IMAGE_BYTES:
                raise ValueError("image too large")
            data = response.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES or (length is not None and len(data) < length):
                raise ValueError("incomplete image")
            magic = ((mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff")) or
                     (mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n")) or
                     (mime == "image/webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP"))
            if not magic:
                raise ValueError("invalid image")
            # A vision model may inspect only the first frame; later frames
            # could contain evidence absent from that frame.
            if ((mime == "image/png" and b"acTL" in data) or
                    (mime == "image/webp" and (b"ANIM" in data or b"ANMF" in data))):
                raise ValueError("animated image requires review")
            return "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")
        finally:
            connection.close()
    raise ValueError("too many redirects")


def fetch_raster_result(url):
    try:
        result = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--fetch"],
                                input=json.dumps({"image": url}).encode(), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=TIMEOUT)
        if result.returncode:
            return None
        data = json.loads(result.stdout)
        return data if isinstance(data, str) and data.startswith("data:image/") else None
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return None


def public_addresses(host, port):
    """Resolve once, reject non-public answers, and connect only to these IPs."""
    if "%" in host:
        raise ValueError("scoped address")
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips = []
    for _, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if isinstance(ip, ipaddress.IPv6Address) and ip.sixtofour:
            embedded = ip.sixtofour
            if not embedded.is_global or embedded.is_multicast or embedded.is_reserved:
                raise ValueError("non-public embedded address")
        if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError("non-public address")
        if str(ip) not in ips:
            ips.append(str(ip))
    if not ips:
        raise ValueError("no address")
    return ips


class PinnedConnection(http.client.HTTPConnection):
    def __init__(self, host, port, ips, secure):
        super().__init__(host, port, timeout=TIMEOUT)
        self.ips = ips
        self.secure = secure

    def connect(self):
        last_error = None
        for ip in self.ips:
            try:
                sock = socket.create_connection((ip, self.port), self.timeout)
                if self.secure:
                    try:
                        sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
                    except BaseException:
                        sock.close()
                        raise
                self.sock = sock
                return
            except OSError as exc:
                last_error = exc
        raise last_error or OSError("no usable address")


def decode_response(raw, encoding, strict=False):
    """Decode gzip without allowing compressed pages to exceed the byte limit."""
    limit = CHECK_MAX_BYTES if strict else MAX_BYTES
    encoding = (encoding or "").strip().lower()
    if encoding in ("", "identity") and not raw.startswith(b"\x1f\x8b"):
        return raw
    if encoding not in ("", "identity", "gzip"):
        raise ValueError("unsupported content encoding")
    result = bytearray()
    remaining = raw
    try:
        while remaining and len(result) < limit:
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            result.extend(decoder.decompress(remaining, limit - len(result)))
            if not decoder.eof:
                if strict:
                    raise ValueError("decompressed page exceeds byte limit or is incomplete")
                if len(raw) < limit and len(result) < limit:
                    raise ValueError("incomplete gzip response")
                break
            remaining = decoder.unused_data
    except zlib.error:
        raise ValueError("invalid gzip response") from None
    if not result:
        raise ValueError("empty gzip response")
    if strict and remaining:
        raise ValueError("decompressed page exceeds byte limit or is incomplete")
    return bytes(result)


def fetch(url, strict=False, reviewed_digest=None, snapshot=False):
    """Fetch a page in the worker; redirects are validated before each request."""
    byte_limit = CHECK_MAX_BYTES if strict else MAX_BYTES
    text_limit = CHECK_MAX_TEXT if strict else MAX_TEXT
    for redirects in range(MAX_REDIRECTS + 1):
        if any(ord(c) <= 32 or ord(c) == 127 for c in url):
            raise ValueError("invalid URL")
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme.lower() not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None):
            raise ValueError("invalid URL")
        host = parts.hostname.encode("idna").decode("ascii")
        secure = parts.scheme.lower() == "https"
        port = parts.port or (443 if secure else 80)
        if parts.port == 0:
            raise ValueError("invalid port")
        ips = public_addresses(host, port)
        connection = PinnedConnection(host, port, ips, secure)
        try:
            path = urllib.parse.quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
            if parts.query:
                path += "?" + urllib.parse.quote(parts.query, safe="/%?:@!$&'()*+,;=-._~")
            connection.request("GET", path, headers={"Accept": "text/html", "Accept-Encoding": "gzip",
                                                     "User-Agent": "news-site/1.0"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location or redirects == MAX_REDIRECTS:
                    raise ValueError("invalid redirect")
                url = urllib.parse.urljoin(url, location)
                continue
            if response.status != 200 or response.headers.get_content_type() not in ("text/html", "application/xhtml+xml"):
                raise ValueError("unreadable page")
            expected = response.length
            if strict and expected is not None and expected > byte_limit:
                raise ValueError("page exceeds byte limit")
            raw = response.read(byte_limit + 1 if strict else byte_limit)
            if strict and len(raw) > byte_limit:
                raise ValueError("page exceeds byte limit")
            # A bounded HTTPResponse.read() does not raise IncompleteRead when
            # the peer closes early. Do not mistake a partial page for a source.
            if expected is not None and expected <= byte_limit and len(raw) < expected:
                raise ValueError("incomplete response")
            raw = decode_response(raw, response.getheader("Content-Encoding"), strict)
            charset = response.headers.get_content_charset() or "utf-8"
            text = raw.decode(charset, errors="strict" if strict else "replace")
        finally:
            connection.close()
        publisher = (urllib.parse.urlsplit(url).hostname or "").lower()
        parser = EvidenceText(publisher) if strict else Paragraphs()
        parser.feed(text)
        if strict:
            parser.complete()
            visuals = Visuals(publisher)
            visuals.feed(text)
        else:
            parser.finish_paragraph()
        result = "\n\n".join(parser.paragraphs)
        if strict and len(result) > text_limit:
            raise ValueError("extracted text exceeds limit")
        result = result[:text_limit].strip()
        if not result:
            raise ValueError("empty page")
        if strict:
            # Version the fingerprint: older snapshots may have missed visuals.
            evidence = json.dumps(["visuals-v4", result, visuals.visuals], ensure_ascii=True, separators=(",", ":"))
            digest = hashlib.sha256(evidence.encode("ascii")).hexdigest()
        if strict and reviewed_digest is not None and reviewed_digest != digest:
            raise ValueError("source changed since visual review")
        if strict and visuals.visuals and reviewed_digest is None and not snapshot:
            raise ValueError("page contains visual or embedded material that requires manual review")
        if snapshot:
            return {"digest": digest, "text": result, "visual": bool(visuals.visuals),
                    "visuals": visuals.visuals}
        return result
    raise ValueError("too many redirects")


def fetch_page_result(url, strict=False, reviewed_digest=None, snapshot=False):
    """Return (text, safe failure reason) within a total deadline."""
    try:
        result = subprocess.run(
            [sys.executable, "-I", os.path.abspath(__file__), "--fetch"],
            input=json.dumps([url, True, reviewed_digest, snapshot] if strict and (reviewed_digest is not None or snapshot)
                             else [url, True] if strict else url).encode("utf-8"), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=TIMEOUT,
        )
        if result.returncode:
            return None, "page unavailable, incomplete or unsafe"
        answer = json.loads(result.stdout)
        if strict and isinstance(answer, dict):
            if answer.get("error") in ("page exceeds byte limit",
                                       "decompressed page exceeds byte limit or is incomplete",
                                       "extracted text exceeds limit",
                                       "incomplete response",
                                       "source changed since visual review",
                                       "page contains visual or embedded material that requires manual review"):
                return None, answer["error"]
            if snapshot:
                return answer.get("snapshot"), None
            text = answer.get("text")
        else:
            text = answer
        if isinstance(text, str) and text.strip():
            return text, None
        return None, "page unavailable, incomplete or unsafe"
    except subprocess.TimeoutExpired:
        return None, "page fetch timed out"
    except (OSError, ValueError, TypeError, UnicodeError):
        return None, "page unavailable, incomplete or unsafe"


def fetch_page(url, strict=False):
    """Return extracted text or None, within a total deadline."""
    return fetch_page_result(url, strict)[0]


if __name__ == "__main__" and sys.argv[1:] == ["--fetch"]:
    try:
        request = json.load(sys.stdin)
        if isinstance(request, dict):
            print(json.dumps(fetch_raster(request["image"])))
            sys.exit(0)
        if isinstance(request, list):
            url, strict = request[:2]
            reviewed_digest = request[2] if len(request) > 2 else None
            snapshot = request[3] if len(request) > 3 else False
        else:
            url, strict, reviewed_digest, snapshot = request, False, None, False
        try:
            text = fetch(url, strict, reviewed_digest, snapshot)
            print(json.dumps({"snapshot": text} if snapshot else {"text": text} if strict else text, ensure_ascii=True))
        except ValueError as exc:
            safe = ("page exceeds byte limit", "decompressed page exceeds byte limit or is incomplete",
                    "extracted text exceeds limit", "incomplete response", "source changed since visual review",
                    "page contains visual or embedded material that requires manual review")
            if strict and str(exc) in safe:
                print(json.dumps({"error": str(exc)}))
            else:
                raise
    except Exception:
        sys.exit(1)
