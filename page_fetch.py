"""Fetch bounded paragraph and list-item text from public source pages."""
from __future__ import annotations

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
MAX_REDIRECTS = 5

# Match recognizable page chrome, not arbitrary occurrences within words.
CHROME = re.compile(
    r"(?:^|[\s_-])(?:nav(?:igation)?|menu|sidebar|rail|related|"
    r"recommend(?:ed|ations?)?|most[\s_-]+popular|recirc(?:ulation)?|"
    r"social|share|newsletter)(?:$|[\s_-])", re.IGNORECASE,
)
VOID_TAGS = frozenset(("area", "base", "br", "col", "embed", "hr", "img",
                       "input", "link", "meta", "param", "source", "track", "wbr"))


def page_chrome(tag, attrs):
    attrs = dict(attrs)
    if tag in ("script", "style", "noscript", "template", "nav", "header", "footer", "aside"):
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


def decode_response(raw, encoding):
    """Decode gzip without allowing compressed pages to exceed the byte limit."""
    encoding = (encoding or "").strip().lower()
    if encoding in ("", "identity") and not raw.startswith(b"\x1f\x8b"):
        return raw
    if encoding not in ("", "identity", "gzip"):
        raise ValueError("unsupported content encoding")
    result = bytearray()
    remaining = raw
    try:
        while remaining and len(result) < MAX_BYTES:
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            result.extend(decoder.decompress(remaining, MAX_BYTES - len(result)))
            if not decoder.eof:
                if len(raw) < MAX_BYTES and len(result) < MAX_BYTES:
                    raise ValueError("incomplete gzip response")
                break
            remaining = decoder.unused_data
    except zlib.error:
        raise ValueError("invalid gzip response") from None
    if not result:
        raise ValueError("empty gzip response")
    return bytes(result)


def fetch(url):
    """Fetch a page in the worker; redirects are validated before each request."""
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
            raw = response.read(MAX_BYTES)
            # A bounded HTTPResponse.read() does not raise IncompleteRead when
            # the peer closes early. Do not mistake a partial page for a source.
            if expected is not None and expected <= MAX_BYTES and len(raw) < expected:
                raise ValueError("incomplete response")
            raw = decode_response(raw, response.getheader("Content-Encoding"))
            charset = response.headers.get_content_charset() or "utf-8"
            text = raw.decode(charset, errors="replace")
        finally:
            connection.close()
        parser = Paragraphs()
        parser.feed(text)
        parser.finish_paragraph()
        result = "\n\n".join(parser.paragraphs)[:MAX_TEXT].strip()
        if not result:
            raise ValueError("empty page")
        return result
    raise ValueError("too many redirects")


def fetch_page(url):
    """Return paragraph and list-item text or None, within a total deadline."""
    try:
        result = subprocess.run(
            [sys.executable, "-I", os.path.abspath(__file__), "--fetch"],
            input=json.dumps(url).encode("utf-8"), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=TIMEOUT,
        )
        if result.returncode:
            return None
        text = json.loads(result.stdout)
        return text if isinstance(text, str) and text.strip() else None
    except (OSError, ValueError, TypeError, UnicodeError, subprocess.TimeoutExpired):
        return None


if __name__ == "__main__" and sys.argv[1:] == ["--fetch"]:
    try:
        print(json.dumps(fetch(json.load(sys.stdin)), ensure_ascii=True))
    except Exception:
        sys.exit(1)
