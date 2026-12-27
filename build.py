"""Build published Markdown articles into a static site, using only the stdlib."""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sqlite3
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, time, timezone
from email.utils import format_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

ROOT = Path(__file__).resolve().parent
DEFAULT_ARTICLES = ROOT / "articles"
DEFAULT_OUT = ROOT / "public" / "index.html"
DEFAULT_SITE = "http://localhost:8000/"
MANIFEST = ".news-site-manifest.json"
STYLESHEET = ROOT / "styles.css"
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
KEY = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*):(?:[ \t]*(.*))?\Z")


class BuildError(ValueError):
    """Invalid article, output, or site configuration."""


def scalar(value):
    """Parse the supported YAML subset: JSON strings, null, or plain scalars."""
    value = value.strip()
    if not value or value == "null" or value == "~":
        return None
    if value.startswith('"'):
        try:
            result = json.loads(value)
        except (ValueError, RecursionError):
            raise BuildError("invalid quoted scalar") from None
        if not isinstance(result, str):
            raise BuildError("expected a string")
        return result
    # Do not guess at unsupported YAML syntax or comments.
    if (value[0] in "'[{&*!|>@`" or " #" in value or
            re.search(r":\s", value) or any(ord(c) < 32 for c in value)):
        raise BuildError("unsupported or ambiguous scalar")
    return value


def parse_front_matter(text):
    """Parse top-level scalar keys and an indented sources list, not general YAML."""
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise BuildError("missing front matter")
    try:
        end = lines.index("---", 1)
    except ValueError:
        raise BuildError("unclosed front matter") from None
    fields = {}
    i = 1
    while i < end:
        line = lines[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = KEY.fullmatch(line)
        if not match:
            raise BuildError("invalid front matter line")
        key, raw = match.groups()
        if key in fields:
            raise BuildError(f"duplicate key: {key}")
        raw = raw or ""
        if key == "held_reasons":
            try:
                reasons = json.loads(raw)
                if not isinstance(reasons, list) or any(not isinstance(x, str) for x in reasons):
                    raise ValueError
                fields[key] = reasons
            except (ValueError, RecursionError):
                raise BuildError("invalid held reasons") from None
        elif key == "sources" and not raw.strip():
            sources = []
            while i < end and (not lines[i].strip() or lines[i][0].isspace()):
                line = lines[i]
                i += 1
                if not line.strip():
                    continue
                m = re.fullmatch(r"  - ([A-Za-z_][A-Za-z0-9_-]*):[ \t]*(.*)", line)
                if m:
                    sources.append({m[1]: scalar(m[2])})
                    continue
                m = re.fullmatch(r"    ([A-Za-z_][A-Za-z0-9_-]*):[ \t]*(.*)", line)
                if not m or not sources or m[1] in sources[-1]:
                    raise BuildError("invalid or duplicate source field")
                sources[-1][m[1]] = scalar(m[2])
            fields[key] = sources
        elif not raw.strip() and key not in ("status", "title", "date", "updated", "published_at"):
            # Unknown structured metadata is ignored, but cannot introduce top-level keys.
            fields[key] = None
            while i < end and (not lines[i].strip() or lines[i][0].isspace()):
                i += 1
        else:
            fields[key] = scalar(raw)
    return fields, "\n".join(lines[end + 1:]).strip()


def valid_url(value):
    """Validate decoded destinations, rejecting controls, credentials and malformed hosts."""
    if not isinstance(value, str) or not value:
        return False
    try:
        decoded = unquote(value)
        if (any(ord(c) <= 32 or 127 <= ord(c) <= 159 for c in value)
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in decoded)
                or "\\" in decoded or re.search(r"%(?![0-9A-Fa-f]{2})", value)):
            return False
        parts = urlsplit(value)
        host = parts.hostname
        if (parts.scheme.lower() not in ("http", "https") or not host
                or parts.username is not None or parts.password is not None
                or parts.port == 0 or any(c in host for c in '<>"\'()%')):
            return False
        host.encode("idna")
        return True
    except (ValueError, UnicodeError):
        return False


def site_url(value):
    if not valid_url(value):
        raise BuildError("site URL must be an absolute HTTP(S) base URL")
    parts = urlsplit(value)
    if parts.query or parts.fragment:
        raise BuildError("site URL must not contain a query or fragment")
    return value.rstrip("/") + "/"


def parse_date(value, field, date_only=True):
    if not isinstance(value, str):
        raise BuildError(f"missing or invalid {field}")
    try:
        if date_only and re.fullmatch(r"\d{4}-\d\d-\d\d", value):
            return datetime.combine(date.fromisoformat(value), time.min, timezone.utc)
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError
        return result.astimezone(timezone.utc)
    except ValueError:
        raise BuildError(f"invalid {field} (expected ISO 8601 with timezone)") from None


def unescape_md(text):
    return TOKEN.sub(lambda m: m[1] if m[1] is not None else html.unescape(m[2]), text)


# Escaped characters and entities are consumed before Markdown punctuation.
LINK_START = re.compile(r"\[((?:\\.|[^\]\\\n])*)\]\(")
TOKEN = re.compile(r"\\([\\`*{}\[\]()#+.!_\-])|(&#(?:x[0-9a-fA-F]+|\d+);|&[A-Za-z][A-Za-z0-9]+;)")


def link_at(text, start=0):
    """Read an ordinary link, including escaped and balanced parentheses."""
    match = LINK_START.match(text, start)
    if not match:
        return None
    begin = match.end()
    depth = 0
    i = begin
    while i < len(text):
        char = text[i]
        if char.isspace():
            return None
        if char == "\\":
            if i + 1 >= len(text) or text[i + 1].isspace():
                return None
            i += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return match[1], text[begin:i], i + 1
            depth -= 1
        i += 1
    return None


def inline(text):
    out = []
    i = 0
    while i < len(text):
        m = TOKEN.match(text, i)
        if m:
            out.append(html.escape(m[1] if m[1] is not None else html.unescape(m[2])))
            i = m.end()
            continue
        link = link_at(text, i)
        if link:
            label_text, target, end = link
            destination = unescape_md(target)
            label = inline(label_text)
            if valid_url(destination):
                out.append(f'<a href="{html.escape(destination, quote=True)}">{label}</a>')
            else:
                out.append(html.escape(unescape_md(text[i:end])))
            i = end
            continue
        # Simple emphasis, deliberately leaving unclosed punctuation visible.
        marker = next((x for x in ("**", "__", "*", "_") if text.startswith(x, i)), None)
        if marker:
            if marker[0] == "_" and i and text[i - 1].isalnum():
                out.append(marker)
                i += len(marker)
                continue
            end = text.find(marker, i + len(marker))
            while end != -1:
                # Escaped delimiters and underscores within words cannot close emphasis.
                backslashes = len(text[:end]) - len(text[:end].rstrip("\\"))
                if not (backslashes % 2 or
                        (marker[0] == "_" and end + len(marker) < len(text) and
                         text[end + len(marker)].isalnum())):
                    break
                end = text.find(marker, end + len(marker))
            if end > i + len(marker) and not text[i + len(marker)].isspace():
                tag = "strong" if len(marker) == 2 else "em"
                out.append(f"<{tag}>{inline(text[i + len(marker):end])}</{tag}>")
                i = end + len(marker)
                continue
        out.append(html.escape(text[i]))
        i += 1
    return "".join(out)


def markdown(text):
    lines = text.splitlines()
    result = []
    i = 0

    def kind(line):
        if re.match(r"^#{1,6}\s+", line):
            return "heading"
        if re.match(r"^\s*>", line):
            return "quote"
        if re.match(r"^\s*[-+*]\s+", line):
            return "ul"
        if re.match(r"^\s*\d+[.)]\s+", line):
            return "ol"
        return "paragraph"

    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        current = kind(line)
        if current == "heading":
            m = re.match(r"^(#{1,6})\s+(.*)", line)
            level = len(m[1])
            result.append(f"<h{level}>{inline(m[2])}</h{level}>")
            i += 1
        elif current == "quote":
            group = []
            while i < len(lines) and kind(lines[i]) == "quote":
                group.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            result.append("<blockquote>" + markdown("\n".join(group)) + "</blockquote>")
        elif current in ("ul", "ol"):
            group = []
            while i < len(lines) and kind(lines[i]) == current:
                group.append("<li>" + inline(re.sub(r"^\s*(?:[-+*]|\d+[.)])\s+", "", lines[i])) + "</li>")
                i += 1
            result.append(f"<{current}>" + "".join(group) + f"</{current}>")
        else:
            group = [line]
            i += 1
            while i < len(lines) and lines[i].strip() and kind(lines[i]) == "paragraph":
                group.append(lines[i])
                i += 1
            result.append("<p>" + inline(" ".join(group)) + "</p>")
    return "\n".join(result)


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def teaser(body):
    # First actual paragraph, not headings or list entries.
    rendered = markdown(body)
    m = re.search(r"<p>(.*?)</p>", rendered, re.S)
    if not m:
        return ""
    parser = TextExtractor()
    parser.feed(m[1])
    text = " ".join("".join(parser.parts).split())
    return text[:sentence_end(text)]


def sentence_end(text):
    for match in re.finditer(r'[.!?]+["\u201d\u2019\']*(?=\s|$)', text):
        prefix = text[:match.end()]
        ending = prefix.rstrip("\"'\u201d\u2019")
        if re.search(r"\b(?:U\.S|U\.K)\.$", ending, re.I):
            # Country abbreviations can end a sentence, but also commonly
            # precede a capitalized noun (U.S. Congress). Split only when
            # the following word strongly suggests a new sentence.
            following = re.match(r"\s+([A-Za-z]+)\b", text[match.end():])
            if not following or following[1] in {
                "A", "An", "The", "This", "That", "These", "Those", "It",
                "They", "He", "She", "We", "I", "Its", "Their", "His", "Her",
                "In", "On", "At", "For", "But", "However", "Meanwhile",
                "After", "Before", "Since", "According", "There", "Now",
            }:
                return match.end()
            continue
        if re.search(r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|e\.g|i\.e|"
                     r"Hon|Rev|Gen|Gov|Sen|Rep|Pres|Capt|Col|Lt|Sgt|Cmdr)\.$",
                     ending, re.I):
            continue
        if re.search(r"(?:^|\s)(?:[A-Z]\.)+$", ending):
            continue
        # A month abbreviation followed by a day is not the end of the lead.
        if (re.search(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.$",
                      ending, re.I)
                and re.match(r"\s+\d{1,2}\b", text[match.end():])):
            continue
        # A company suffix can also end a sentence: a following capitalized
        # word usually starts the next one, whereas lowercase or an acronym
        # typically continues the current sentence.
        next_word = re.match(r"\s+([^\W\d_]+)", text[match.end():])
        if (re.search(r"\b(?:Inc|Corp|Co|Ltd)\.$", ending, re.I) and next_word and
                (next_word[1][0].islower() or next_word[1].isupper())):
            continue
        return match.end()
    return len(text)


def split_opening(rendered):
    """Split a leading paragraph while preserving its inline HTML."""
    match = re.match(r"<p>(.*?)</p>", rendered, re.S)
    if not match:
        # Keep a non-paragraph opening intact and in its original position.
        block = re.match(r"(<blockquote>.*?</blockquote>|<h[1-6]>.*?</h[1-6]>|<ul>.*?</ul>|<ol>.*?</ol>)", rendered, re.S)
        return (block[0], rendered[block.end():]) if block else ("", rendered)
    tokens = re.findall(r"<[^>]+>|&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);|[^<&]+|[<&]", match[1])
    text = "".join(html.unescape(t) for t in tokens if not t.startswith("<"))
    boundary = sentence_end(text)
    before, after, stack = [], [], []
    count = 0
    split = False
    for token in tokens:
        if token.startswith("<"):
            if token.startswith("</"):
                if not stack or stack[-1][0] != token[2:-1]:
                    return "", rendered
                stack.pop()
            else:
                name = token[1:].split(None, 1)[0].rstrip(">")
                if name not in ("a", "em", "strong"):
                    return "", rendered
                stack.append((name, token))
            (after if split else before).append(token)
        else:
            decoded = html.unescape(token)
            remaining = boundary - count
            if not split and remaining < len(decoded):
                if token.startswith("&"):
                    return "", rendered
                before.append(token[:remaining])
                before.extend(f"</{name}>" for name, _ in reversed(stack))
                after.extend(tag for _, tag in stack)
                after.append(token[remaining:])
                split = True
            else:
                (after if split else before).append(token)
            count += len(decoded)
    if stack:
        return "", rendered
    opening = "<p>" + "".join(before) + "</p>"
    rest = "".join(after)
    return opening, ("<p>" + rest + "</p>" if rest else "") + rendered[match.end():]


def strip_sources(body):
    # Replace only a terminal writer-style list; preserve prose and other sections.
    for heading in reversed(list(re.finditer(r"(?m)^## Sources[ \t]*\n", body))):
        lines = [line for line in body[heading.end():].splitlines() if line.strip()]
        if lines and all(
            line.startswith("- ") and (link := link_at(line[2:])) and link[2] == len(line[2:])
            for line in lines
        ):
            return body[:heading.start()].rstrip()
    return body


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from strings(key)
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def load_article(path, data=None):
    try:
        fields, body = parse_front_matter(data.decode("utf-8") if data is not None
                                          else path.read_text(encoding="utf-8"))
        if fields.get("status") != "published":
            return None
        # XML 1.0 cannot represent controls or lone surrogates.
        if any((ord(c) < 32 and c not in "\t\n\r") or
               0xD800 <= ord(c) <= 0xDFFF or ord(c) in (0xFFFE, 0xFFFF)
               for value in (*strings(fields), body) for c in value):
            raise BuildError("invalid XML character")
        if not SLUG.fullmatch(path.stem):
            raise BuildError("unsafe filename stem")
        title = fields.get("title")
        if not isinstance(title, str) or not title.strip():
            raise BuildError("missing title")
        published = parse_date(fields.get("date"), "date")
        if fields.get("published_at") is not None:
            published = parse_date(fields["published_at"], "published_at", False)
        updated = fields.get("updated")
        if updated is not None:
            parse_date(updated, "updated", False)
        entries = fields.get("sources")
        if not isinstance(entries, list) or not entries:
            raise BuildError("missing sources")
        sources = []
        seen = set()
        for entry in entries:
            name, link = entry.get("name"), entry.get("link")
            if not isinstance(name, str) or not name.strip() or not valid_url(link):
                raise BuildError("invalid source name or link")
            if link not in seen:
                sources.append((name, link))
                seen.add(link)
        body = strip_sources(body)
        if not body.strip():
            raise BuildError("missing article body")
        return dict(slug=path.stem, title=title, date=fields["date"], updated=updated,
                    published=published, sources=sources, body=body, teaser=teaser(body))
    except (BuildError, OSError, UnicodeError) as exc:
        raise BuildError(f"{path}: {exc}") from exc


def shell(title, content, stylesheet, main_class=""):
    main_attribute = f' class="{main_class}"' if main_class else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
{stylesheet}
</style></head><body><main{main_attribute}>{content}</main></body></html>
"""


def article_page(article, index_name, stylesheet):
    esc = html.escape
    updated = (f' · Draft updated <time datetime="{esc(article["updated"], quote=True)}">'
               f'{esc(article["updated"])}</time>') if article["updated"] else ""
    sources = "".join(f'<li><a href="{esc(link, quote=True)}">{esc(name)}</a></li>'
                      for name, link in article["sources"])
    content = (f'<header class="masthead"><nav aria-label="Site"><a href="../{quote(index_name, safe="")}">News</a></nav></header>'
               f'<article class="story"><h1>{esc(article["title"])}</h1><p class="meta">'
               f'{source_date(article)}'
               f'{updated}</p>{markdown(article["body"])}'
               f'<section class="sources"><h2>Sources</h2><ul>{sources}</ul></section></article>')
    return shell(article["title"], content, stylesheet)


def source_date(article):
    published = article["published"]
    if published.year == 1:
        return "Source publication date unavailable"
    return (f'Source published <time datetime="{html.escape(published.isoformat(), quote=True)}">'
            f'{published:%Y-%m-%d %H:%M} UTC</time>')


def index_page(articles, stylesheet):
    entries = []
    for index, a in enumerate(articles):
        body = markdown(a["body"])
        sources = ('<section class="sources"><h3>Sources</h3><ul>'
                   + "".join(f'<li><a href="{html.escape(link, quote=True)}">{html.escape(name)}</a></li>'
                             for name, link in a["sources"])
                   + '</ul></section>')
        if index:
            opening, rest = split_opening(body)
            body = opening + '<details><summary>Read the full story</summary>' + rest + sources + '</details>'
        else:
            body += sources
        shortcut = (f'<a class="secondary-shortcut" href="#story-{html.escape(articles[1]["slug"], quote=True)}">Skip to secondary stories</a>'
                    if index == 0 and len(articles) > 1 else '')
        entries.append(f'<article id="story-{a["slug"]}" class="story">{shortcut}<h2><a href="articles/{a["slug"]}.html">{html.escape(a["title"])}</a></h2>'
                       f'<p class="meta">{source_date(a)}</p>{body}</article>')
    if entries:
        contents = '<div class="front-stories"><div class="lead">' + entries[0] + '</div>'
        if len(entries) > 1:
            contents += '<div class="secondary">' + "\n".join(entries[1:]) + '</div>'
        contents += '</div>'
    else:
        contents = '<p class="empty">No checked articles yet.</p>'
    return shell("News", '<header class="masthead"><h1>News</h1></header>' + contents,
                 stylesheet, main_class="home")


def feed(articles, base):
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    for key, value in (("title", "News"), ("link", base), ("description", "Latest news articles")):
        ET.SubElement(channel, key).text = value
    for a in articles[:30]:
        item = ET.SubElement(channel, "item")
        link = urljoin(base, "articles/" + a["slug"] + ".html")
        fields = [("title", a["title"]), ("link", link), ("guid", link)]
        if a["published"].year > 1:
            fields.append(("pubDate", format_datetime(a["published"], usegmt=True)))
        fields.append(("description", a["teaser"]))
        for key, value in fields:
            node = ET.SubElement(item, key)
            if key == "guid":
                node.set("isPermaLink", "true")
            node.text = value
    return ET.tostring(rss, encoding="unicode", xml_declaration=True)


def read_manifest(root):
    path = root / MANIFEST
    if path.is_symlink():
        raise BuildError("manifest is a symlink")
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or set(data) != {"articles"} or
                not isinstance(data["articles"], list) or
                any(not isinstance(x, str) or not SLUG.fullmatch(x) for x in data["articles"]) or
                len(set(data["articles"])) != len(data["articles"])):
            raise ValueError
        return set(data["articles"])
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise BuildError(f"{path}: invalid manifest") from exc


def load_checked(db):
    import fact_check
    import writer

    articles = []
    rows = db.execute(
        "SELECT m.story_id, m.path, c.digest FROM article_mapping m "
        "JOIN article_checks c ON c.story_id=m.story_id "
        "WHERE c.verdict='published' AND NOT EXISTS "
        "(SELECT 1 FROM pending_writes p WHERE p.story_id=m.story_id) ORDER BY m.story_id"
    ).fetchall()
    slugs = set()
    for sid, path, digest in rows:
        try:
            path = Path(path)
            if not path.is_absolute():
                continue
            data = writer.read_target(path)
            if data is None or writer.digest(data) != digest:
                continue
            checked = fact_check.parse(data)
            if checked.get("status") != "published" or fact_check.deterministic(checked):
                continue
            article = load_article(path, data)
            if article is None or article["slug"] in slugs:
                continue
            slugs.add(article["slug"])
            source_urls = {fact_check.url_key(writer.source_link(url)) for _, url in checked["sources"]}
            times = []
            for link, value in db.execute("SELECT link, published FROM items WHERE story_id=?", (sid,)):
                try:
                    if fact_check.url_key(writer.source_link(link)) in source_urls:
                        times.append(parse_date(value, "source publication", False))
                except (BuildError, writer.WriteError):
                    pass
            article["published"] = max(times, default=datetime.min.replace(tzinfo=timezone.utc))
            article["story_id"] = sid
            articles.append(article)
        except (writer.WriteError, fact_check.ArticleError, BuildError, ValueError, OSError):
            continue
    articles.sort(key=lambda a: a["story_id"])
    articles.sort(key=lambda a: a["published"], reverse=True)
    return articles


def build(db_path, out_path, base=DEFAULT_SITE):
    import writer
    db = writer.open_database(db_path)
    try:
        db.execute("BEGIN IMMEDIATE")
        result = build_locked(db, out_path, base)
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def build_locked(db, out_path, base=DEFAULT_SITE):
    base = site_url(base)
    try:
        stylesheet = STYLESHEET.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise BuildError(f"{STYLESHEET}: cannot read stylesheet: {exc}") from exc
    articles = load_checked(db)
    root = Path(out_path).parent
    out = Path(out_path)
    if out.name in ("feed.xml", MANIFEST, "articles", "", ".", ".."):
        raise BuildError("index output conflicts with site files")
    old = read_manifest(root)
    new = {a["slug"] for a in articles}
    pages = root / "articles"
    if pages.is_symlink() or (pages.exists() and not pages.is_dir()):
        raise BuildError(f"{pages}: not a safe article directory")
    for slug in old | new:
        path = pages / (slug + ".html")
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise BuildError(f"{path}: unsafe output path")
        if slug in new - old and path.exists():
            raise BuildError(f"{path}: refusing to overwrite unmanaged file")
    for path in (out, root / "feed.xml"):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise BuildError(f"{path}: unsafe output path")
    # Render everything, then stage all files before changing live output.
    rendered = {a["slug"] + ".html": article_page(a, out.name, stylesheet) for a in articles}
    index = index_page(articles, stylesheet)
    rss = feed(articles, base)
    manifest = json.dumps({"articles": sorted(new)})
    def identical(path, content):
        return path.is_file() and path.read_bytes() == content.encode("utf-8")

    if (old == new and identical(root / MANIFEST, manifest)
            and identical(out, index) and identical(root / "feed.xml", rss)
            and all(identical(pages / name, content) for name, content in rendered.items())):
        return len(articles)
    root.mkdir(parents=True, exist_ok=True)
    resolved_root = root.resolve()
    stage_parent = resolved_root.parent
    if stage_parent == resolved_root or stage_parent.stat().st_dev != resolved_root.stat().st_dev:
        raise BuildError(f"{root}: cannot stage outside site on the same filesystem")
    with tempfile.TemporaryDirectory(prefix=".news-build-", dir=stage_parent) as temp:
        stage = Path(temp)
        for name, content in rendered.items():
            (stage / name).write_text(content, encoding="utf-8")
        (stage / "index").write_text(index, encoding="utf-8")
        (stage / "feed").write_text(rss, encoding="utf-8")
        # A union journal makes newly installed pages recoverable after interruption.
        (stage / "journal").write_text(json.dumps({"articles": sorted(old | new)}), encoding="utf-8")
        (stage / "manifest").write_text(manifest, encoding="utf-8")
        pages.mkdir(exist_ok=True)
        os.replace(stage / "journal", root / MANIFEST)
        for name in rendered:
            if not identical(pages / name, rendered[name]):
                os.replace(stage / name, pages / name)
        for slug in old - new:
            (pages / (slug + ".html")).unlink(missing_ok=True)
        if not identical(out, index):
            os.replace(stage / "index", out)
        if not identical(root / "feed.xml", rss):
            os.replace(stage / "feed", root / "feed.xml")
        os.replace(stage / "manifest", root / MANIFEST)
    return len(articles)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build published articles.")
    import collector
    import writer
    parser.add_argument("--db", default=str(collector.DEFAULT_DB), help="path to news.db")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="path to index.html")
    parser.add_argument("--site-url", default=DEFAULT_SITE, help="public base URL (default: localhost preview)")
    args = parser.parse_args(argv)
    try:
        count = build(args.db, args.out, args.site_url)
    except (BuildError, writer.WriteError, sqlite3.Error, OSError, UnicodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {count} published articles to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
