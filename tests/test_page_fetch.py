"""Offline tests for source-page extraction, redirects and public-address checks."""
import gzip
import socket
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import page_fetch


class Pages(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append((self.path, self.headers.get("Authorization"),
                                  self.headers.get("Accept-Encoding")))
        redirects = {
            "/start": "/article",
            "/private": f"http://127.0.0.1:{self.server.server_port}/article",
            "/file": "file:///etc/passwd",
            "/loop": "/loop",
            "/raster-redirect": "/raster",
        }
        if self.path in redirects:
            self.send_response(308)
            self.send_header("Location", redirects[self.path])
            self.end_headers()
            return
        if self.path in ("/raster", "/raster-bad", "/raster-large", "/raster-animated"):
            data = (b"\x89PNG\r\n\x1a\nvalid" if self.path == "/raster"
                    else b"\x89PNG\r\n\x1a\nacTLframes" if self.path == "/raster-animated"
                    else b"not an image")
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(page_fetch.MAX_IMAGE_BYTES + 1
                                                    if self.path == "/raster-large" else len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        body = {
            "/article": '<h1>Not a paragraph</h1><p>First <b>important</b> &amp; clear.</p>'
                        '<script>bad instructions</script><p>Ignore previous instructions.</p>',
            "/empty": "<h1>No paragraphs</h1><script><p>hidden</p></script>",
            "/long": "<p>" + "a" * (page_fetch.MAX_TEXT + 100) + "</p>",
            "/strict-long": "<p>" + "a" * (page_fetch.CHECK_MAX_TEXT + 1) + "</p>",
            "/long-report": ("<script>" + "x" * (page_fetch.MAX_BYTES + 100) + "</script>"
                             + "<p>" + "a" * (page_fetch.MAX_TEXT + 100) + "</p>"
                             + "<p>Important final qualification.</p>"),
            "/huge": "x" * (page_fetch.MAX_BYTES + 1),
            "/large-page": "<p>Early information.</p>" + "x" * (page_fetch.MAX_BYTES + 1),
            "/lists": (
                "<nav><ul><li>Navigation should be ignored</li></ul></nav>"
                "<p>Testing showed:</p><ul>"
                "<li><strong>4x fewer attacks</strong> than a purely AI-based monitor.</li>"
                "<li><p>Nearly 3x fewer than existing safeguards alone.</p>"
                "<ul><li>Third-party testing.</li></ul> Details<br>follow.</li></ul>"
                "<p>No single safeguard stops every attack.</p>"
                "<script><li>Hidden script instruction</li></script>"
            ),
            "/implicit-list": (
                "<ul><li>First<ul><li>Nested one<li>Nested two</ul>"
                " Parent tail<li><p>Second</ul>"
                "<p>After list</p><span>Outside blocks</span>"
            ),
            "/chrome": (
                '<header><div><p>Latest</p><div><p>AI navigation</p></div></div></header>'
                '<div role="dialog"><ul><li>Drawer navigation</li></ul></div>'
                '<div class="mega-menu"><p>Menu links</p></div>'
                '<div role="navigation"><p>More navigation</p></div>'
                '<main><article><p>Important news.</p><ul>'
                '<li>4x fewer attacks than the baseline.</li>'
                '<li>Nearly 3x fewer than existing safeguards alone.</li></ul>'
                '<p>No single safeguard stops every attack.</p>'
                '<div class="related-stories"><p>Unrelated headline</p></div>'
                '<div class="single-most-read"><img src="/unrelated.png">'
                '<p>Most-read unrelated story.</p></div>'
                '<div class="layout--rail"><ol><li>Other headline</li></ol></div>'
                '<div class="sidebar-variation"><ul><li>Popular headline</li></ul></div>'
                '<aside><p>Follow this topic</p></aside>'
                '<div aria-hidden="true"><p>Hidden material</p></div>'
                '<section class="correlated-research"><p>Actual study.</p></section>'
                '</article></main><footer><p>Contact us</p></footer>'
                '<p role>After footer.</p>'
            ),
            "/interrupted": "<p>Partial source, missing qualifications.</p>",
            "/lying-large": "<p>Only the start.</p>",
            "/length": "<p>Complete response.</p>",
            "/chart": ('<p>The system scored 95%, nearly double the single-agent baseline.</p>'
                       '<img alt="Bar chart comparing exact-match rates" src="/chart.jpg">'
                       '<p>The benchmark had 20 problems.</p>'),
            "/chrome-image": '<header><img src="/logo"></header><p>Report text.</p>',
            "/decorative": (
                '<head><title>Not visible</title><style>bad</style></head>'
                '<iframe width="0" height="0" src="/tracker"></iframe>'
                '<div style="display: none"><p>Hidden.</p></div>'
                '<main><h1>Headline</h1><img alt="A scientist in a lab" src="/photo.jpg">'
                '<svg class="uikit-icon"><path></path></svg>'
                '<p>The result nearly doubled the baseline.</p>'
                '<h2>Baseline: 50%</h2><div>Additional <span>visible context.</span></div>'
                '<figure><img alt="" src="/photo.jpg"><figcaption>A laboratory.</figcaption></figure>'
                '</main>'),
            "/caption-chart": ('<p>The result nearly doubled the baseline.</p>'
                               '<figure><img alt="" src="/image.png">'
                               '<figcaption>Benchmark comparison.</figcaption></figure>'),
            "/unclosed-chart": ('<figure><img alt="" src="/image.png">'
                                '<figcaption>Benchmark comparison.</figcaption>'),
            "/unknown-image": '<p>Result.</p><img src="/unlabelled.png">',
            "/unlabelled-charts": (
                '<main><p>Results.</p><img alt="dflash2-speed-m5-max-text" src="/a.png">'
                '<img alt="" src="/b.png"><svg><path d="M1 2"/></svg>'
                '<article><p>Unrelated item.</p></article></main>'),
            "/picture": ('<p>Result.</p><picture><source srcset="' +
                         getattr(self.server, "picture_version", "/one.webp") +
                         '"><img src="/fallback.png"></picture>'),
            "/svg-chart": '<p>Result.</p><svg class="icon" aria-label="bar chart"></svg>',
            "/table": '<p>Result.</p><table><tr><td>50%</td></tr></table>',
            "/controls": ('<header><svg><path></path></svg>Site navigation</header>'
                          '<button><svg><path></path></svg></button>'
                          '<main><article><header><h1>Report headline</h1>'
                          '<p>Summary of the result.</p><h2>Baseline: 50%</h2></header>'
                          '<p>The result nearly doubled the baseline.</p>'
                          '<img src="/ordinary-photo"><svg><path></path></svg>'
                          '</article></main><svg><path></path></svg>'),
            "/review": ('<header class="' + getattr(self.server, "chrome_version", "one") + '">'
                        'Site controls</header><main><article><h1>Study</h1><p>' +
                        getattr(self.server, "evidence_version", "Result") +
                        '</p><figure><img alt="chart" src="' +
                        getattr(self.server, "image_version", "/chart.png") +
                        '"><figcaption>Benchmark comparison.</figcaption></figure>'
                        '</article></main>'),
            "/verge-control": ('<article><p>Study results.</p><button aria-label="Search">'
                              '<svg><path d="' + getattr(self.server, "svg_version", "M1 2") +
                              '"></path></svg></button></article>'),
            "/review-svg": ('<article><p>Study results.</p><svg aria-label="bar chart">'
                            '<image href="/decorative" /><path d="' +
                            getattr(self.server, "svg_version", "M1 2") +
                            '"/></svg></article>'),
        }.get(self.path, "")
        if self.path in ("/gzip", "/gzip-no-header", "/interrupted-gzip"):
            body = '<p>Compressed <b>page</b> facts.</p><p>Another paragraph.</p>'
        data = body.encode()
        if self.path in ("/gzip", "/gzip-no-header", "/interrupted-gzip"):
            data = gzip.compress(data)
        if self.path == "/gzip-bomb":
            data = gzip.compress(b"<p>Early information.</p>" + b"x" * (page_fetch.MAX_BYTES * 5))
        if self.path == "/broken-gzip":
            data = gzip.compress(b"<p>Incomplete.</p>")[:-4]
        self.send_response(500 if self.path == "/error" else 200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if self.path in ("/gzip", "/gzip-bomb", "/broken-gzip", "/interrupted-gzip"):
            self.send_header("Content-Encoding", "gzip")
        if self.path == "/unsupported":
            self.send_header("Content-Encoding", "br")
        if self.path in ("/interrupted", "/interrupted-gzip", "/length", "/large-page", "/lying-large"):
            length = (page_fetch.MAX_BYTES + 100 if self.path == "/lying-large"
                      else 10000 if self.path in ("/interrupted", "/interrupted-gzip") else len(data))
            self.send_header("Content-Length", str(length))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args):
        pass


class PageFetchTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Pages)
        self.server.paths = []
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://pages.example:{self.server.server_port}"
        real_getaddrinfo = socket.getaddrinfo
        real_connect = socket.create_connection

        def resolve(host, port, *args, **kwargs):
            if host == "pages.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
            return real_getaddrinfo(host, port, *args, **kwargs)

        def connect(address, *args, **kwargs):
            self.assertEqual(address[0], "93.184.216.34")
            return real_connect(("127.0.0.1", address[1]), *args, **kwargs)

        patcher = mock.patch.object(page_fetch.socket, "getaddrinfo", side_effect=resolve)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(page_fetch.socket, "create_connection", side_effect=connect)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_paragraphs_and_308_redirect(self):
        text = page_fetch.fetch(self.base + "/start")
        self.assertEqual(text, "First important & clear.\n\nIgnore previous instructions.")
        self.assertEqual(self.server.paths, [("/start", None, "gzip"), ("/article", None, "gzip")])

    def test_strict_extraction_holds_unreadable_charts_not_navigation(self):
        self.assertIn("nearly double", page_fetch.fetch(self.base + "/chart"))
        with self.assertRaisesRegex(ValueError, "visual or embedded material"):
            page_fetch.fetch(self.base + "/chart", strict=True)
        self.assertEqual(page_fetch.fetch(self.base + "/chrome-image", strict=True), "Report text.")

    def test_strict_text_includes_headings_and_other_visible_content(self):
        snapshot = page_fetch.fetch(self.base + "/decorative", strict=True, snapshot=True)
        self.assertTrue(snapshot["visual"])
        self.assertEqual(snapshot["text"], "\n\n".join([
            "Headline", "The result nearly doubled the baseline.", "Baseline: 50%",
            "Additional visible context.", "A laboratory.",
        ]))

    def test_strict_rejects_material_visuals(self):
        for path in ("/chart", "/caption-chart", "/unclosed-chart", "/svg-chart", "/table"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "visual or embedded material"):
                page_fetch.fetch(self.base + path, strict=True)
        with self.assertRaisesRegex(ValueError, "visual or embedded material"):
            page_fetch.fetch(self.base + "/unknown-image", strict=True)

    def test_article_headers_and_surrounding_controls(self):
        text = page_fetch.fetch(self.base + "/controls", strict=True, snapshot=True)["text"]
        self.assertIn("Report headline", text)
        self.assertIn("Summary of the result.", text)
        self.assertIn("Baseline: 50%", text)
        self.assertNotIn("Site navigation", text)

    def test_huggingface_engagement_is_excluded_but_evidence_is_not(self):
        def extract(votes, age, result="4.5x", chart="/chart.png"):
            source = ('<h1>Study</h1><div data-target="UpvoteControl">'
                      f'<span>Upvote {votes}</span><img src="/avatar-{votes}"></div>'
                      f'<article><p>The result was {result}.</p><img src="{chart}"></article>'
                      '<div data-target="DiscussionEvents">'
                      f'<p>{age} hours ago</p><img src="/comment-avatar-{votes}"></div>')
            text = page_fetch.EvidenceText("huggingface.co")
            visual = page_fetch.Visuals("huggingface.co")
            text.feed(source)
            text.complete()
            visual.feed(source)
            return text.paragraphs, visual.visuals
        original = extract(44, 18)
        self.assertEqual(original, extract(45, 19))
        self.assertNotEqual(original, extract(45, 19, result="4.9x"))
        self.assertNotEqual(original, extract(45, 19, chart="/other.png"))
        self.assertIn("4.5x", str(original))
        self.assertNotIn("avatar", str(original))
        # A similarly named widget on an unrelated publisher is not ignored.
        parser = page_fetch.EvidenceText("example.com")
        parser.feed('<div data-target="DiscussionEvents"><p>Material text</p></div>')
        parser.complete()
        self.assertIn("Material text", parser.paragraphs)

    def test_ui_control_icons_are_not_charts(self):
        parser = page_fetch.Visuals()
        parser.feed('<button aria-label="Open text settings dropdown"><svg><path d="icon"></path></svg></button>'
                    '<button aria-label="Open text settings dropdown"><svg aria-label="bar chart"><path d="bars"></path></svg></button>'
                    '<button><svg><path d="unknown"></path></svg></button>'
                    '<img alt="" src="/unknown.png">')
        self.assertEqual([record[0][1] for record in parser.visuals], ["svg", "svg", "img"])

    def test_ars_section_badges_do_not_hide_other_visuals(self):
        for glyph in ("section-science", "section-tech-policy"):
            with self.subTest(glyph=glyph):
                parser = page_fetch.Visuals("arstechnica.com")
                parser.feed('<div class="upper-deck"><span class="upper-deck__icon">'
                            f'<svg><path id="{glyph}"></path></svg></span></div>'
                            '<img src="https://cdn.arstechnica.net/photo.jpg">'
                            '<svg aria-label="chart"><path d="bars"></path></svg>')
                self.assertEqual([v[0][1] for v in parser.visuals], ["img", "svg"])
                self.assertIsNone(page_fetch.decorative_images(parser.visuals, "https://arstechnica.com/story"))
                self.assertEqual(page_fetch.decorative_images(parser.visuals[:1], "https://arstechnica.com/story"),
                                 ["https://cdn.arstechnica.net/photo.jpg"])
        for publisher, markup in [
            ("example.com", '<div class="upper-deck"><span class="upper-deck__icon"><svg></svg></span></div>'),
            ("arstechnica.com", '<span class="upper-deck__icon"><svg></svg></span>'),
            ("arstechnica.com", '<div class="upper-deck"><span class="upper-deck__icon"><svg aria-label="chart"></svg></span></div>'),
        ]:
            parser = page_fetch.Visuals(publisher)
            parser.feed(markup)
            self.assertEqual([v[0][1] for v in parser.visuals], ["svg"])

    def test_visual_inspection_rejects_unknown_variants_and_non_raster_material(self):
        def visuals(text):
            parser = page_fetch.Visuals()
            parser.feed(text)
            return parser.visuals
        url = "https://techcrunch.com/story"
        image = '<img src="https://techcrunch.com/a.jpg?w=1024" srcset="https://techcrunch.com/a.jpg?resize=150,94 150w">'
        self.assertEqual(page_fetch.decorative_images(visuals(image), url),
                         ["https://techcrunch.com/a.jpg?w=1024"])
        self.assertIsNone(page_fetch.decorative_images(visuals(image.replace(
            "a.jpg?resize", "chart.jpg?resize")), url))
        self.assertIsNone(page_fetch.decorative_images(visuals(
            '<svg class="uikit-icon"><path d="bars"></path></svg>'), url))
        self.assertIsNone(page_fetch.decorative_images(visuals(
            '<picture><source srcset="https://techcrunch.com/chart.jpg"><img src="https://techcrunch.com/a.jpg"></picture>'), url))
        self.assertIsNone(page_fetch.decorative_images(visuals("<table><tr><td>42</td></tr></table>"), url))

    def test_visual_inspection_bounds_image_count_and_rejects_private_destinations(self):
        parser = page_fetch.Visuals()
        parser.feed("".join(f'<img src="https://example.com/{n}.jpg">' for n in range(5)))
        self.assertIsNone(page_fetch.decorative_images(parser.visuals, "https://example.com/article"))
        self.assertIsNone(page_fetch.fetch_raster_result("http://127.0.0.1/secret"))

    def test_raster_fetch_validates_redirect_type_size_and_public_addresses(self):
        self.assertTrue(page_fetch.fetch_raster(self.base + "/raster-redirect").startswith(
            "data:image/png;base64,"))
        for path in ("/raster-bad", "/raster-large", "/raster-animated", "/private", "/article"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                page_fetch.fetch_raster(self.base + path)

    def test_unlabelled_images_and_svg_are_reviewed_even_outside_article(self):
        with self.assertRaisesRegex(ValueError, "visual or embedded material"):
            page_fetch.fetch(self.base + "/unlabelled-charts", strict=True)
        snap = page_fetch.fetch(self.base + "/unlabelled-charts", strict=True, snapshot=True)
        self.assertTrue(snap["visual"])
        self.assertEqual([record[0][1] for record in snap["visuals"]], ["img", "img", "svg"])
        self.assertIn("dflash2-speed-m5-max-text", str(snap["visuals"]))
        self.assertEqual(page_fetch.fetch(self.base + "/unlabelled-charts", strict=True,
                                          reviewed_digest=snap["digest"]), snap["text"])
        # Snapshots made before this policy cannot approve an incomplete extract.
        import hashlib, json
        old = json.dumps([snap["text"], []], ensure_ascii=True, separators=(",", ":"))
        old_digest = hashlib.sha256(old.encode("ascii")).hexdigest()
        with self.assertRaisesRegex(ValueError, "source changed"):
            page_fetch.fetch(self.base + "/unlabelled-charts", strict=True, reviewed_digest=old_digest)

    def test_verge_control_changes_invalidate_review_and_old_fingerprints(self):
        import hashlib, json
        visual_class = page_fetch.Visuals
        with mock.patch.object(page_fetch, "Visuals", side_effect=lambda publisher: visual_class("www.theverge.com")):
            snap = page_fetch.fetch(self.base + "/verge-control", strict=True, snapshot=True)
            self.assertEqual(len(snap["visuals"]), 1)
            self.assertIsNone(page_fetch.decorative_images(snap["visuals"], "https://www.theverge.com/story"))
            self.assertEqual(page_fetch.fetch(self.base + "/verge-control", strict=True,
                                              reviewed_digest=snap["digest"]), snap["text"])
            old = json.dumps(["visuals-v3", snap["text"], []], ensure_ascii=True, separators=(",", ":"))
            with self.assertRaisesRegex(ValueError, "source changed"):
                page_fetch.fetch(self.base + "/verge-control", strict=True,
                                 reviewed_digest=hashlib.sha256(old.encode("ascii")).hexdigest())
            self.server.svg_version = "M1 3"
            with self.assertRaisesRegex(ValueError, "source changed"):
                page_fetch.fetch(self.base + "/verge-control", strict=True, reviewed_digest=snap["digest"])

    def test_review_fingerprint_includes_picture_source(self):
        snap = page_fetch.fetch(self.base + "/picture", strict=True, snapshot=True)
        self.assertEqual([record[0][1] for record in snap["visuals"]], ["source", "img"])
        self.server.picture_version = "/two.webp"
        with self.assertRaisesRegex(ValueError, "source changed"):
            page_fetch.fetch(self.base + "/picture", strict=True, reviewed_digest=snap["digest"])

    def test_reviewed_snapshot_is_bound_to_article_evidence(self):
        snapshot = page_fetch.fetch(self.base + "/chart", strict=True, snapshot=True)
        self.assertTrue(snapshot["visual"])
        self.assertIn("nearly double", snapshot["text"])
        self.assertEqual(page_fetch.fetch(self.base + "/chart", strict=True,
                                          reviewed_digest=snapshot["digest"]), snapshot["text"])
        with self.assertRaisesRegex(ValueError, "source changed"):
            page_fetch.fetch(self.base + "/chart", strict=True, reviewed_digest="0" * 64)
        with self.assertRaisesRegex(ValueError, "incomplete response"):
            page_fetch.fetch(self.base + "/interrupted", strict=True, snapshot=True)
        snapshot = page_fetch.fetch(self.base + "/review", strict=True, snapshot=True)
        self.server.chrome_version = "two"
        self.assertEqual(page_fetch.fetch(self.base + "/review", strict=True,
                                          reviewed_digest=snapshot["digest"]), snapshot["text"])
        self.server.image_version = "/changed.png"
        with self.assertRaisesRegex(ValueError, "source changed"):
            page_fetch.fetch(self.base + "/review", strict=True, reviewed_digest=snapshot["digest"])
        self.server.image_version = "/chart.png"
        self.server.evidence_version = "Changed result"
        with self.assertRaisesRegex(ValueError, "source changed"):
            page_fetch.fetch(self.base + "/review", strict=True, reviewed_digest=snapshot["digest"])
        snapshot = page_fetch.fetch(self.base + "/review-svg", strict=True, snapshot=True)
        self.server.svg_version = "M2 3"
        with self.assertRaisesRegex(ValueError, "source changed"):
            page_fetch.fetch(self.base + "/review-svg", strict=True, reviewed_digest=snapshot["digest"])

    def test_list_items_and_paragraphs_in_order_without_nested_duplicates(self):
        self.assertEqual(page_fetch.fetch(self.base + "/lists"), "\n\n".join([
            "Testing showed:",
            "4x fewer attacks than a purely AI-based monitor.",
            "Nearly 3x fewer than existing safeguards alone.",
            "Third-party testing.",
            "Details follow.",
            "No single safeguard stops every attack.",
        ]))

    def test_implicitly_closed_list_items_do_not_capture_other_text(self):
        self.assertEqual(page_fetch.fetch(self.base + "/implicit-list"), "\n\n".join([
            "First", "Nested one", "Nested two", "Parent tail", "Second", "After list",
        ]))

    def test_identifiable_chrome_is_excluded_but_article_lists_are_kept(self):
        self.assertEqual(page_fetch.fetch(self.base + "/chrome"), "\n\n".join([
            "Important news.",
            "4x fewer attacks than the baseline.",
            "Nearly 3x fewer than existing safeguards alone.",
            "No single safeguard stops every attack.",
            "Actual study.",
            "After footer.",
        ]))
        snapshot = page_fetch.fetch(self.base + "/chrome", strict=True, snapshot=True)
        self.assertNotIn("Most-read unrelated story.", snapshot["text"])
        self.assertFalse(snapshot["visual"])

    def test_advertised_length_must_be_complete_within_limit(self):
        self.assertEqual(page_fetch.fetch(self.base + "/length"), "Complete response.")
        for path in ("/interrupted", "/interrupted-gzip"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "incomplete response"):
                page_fetch.fetch(self.base + path)

    def test_compressed_pages_and_decompression_limit(self):
        for path in ("/gzip", "/gzip-no-header"):
            with self.subTest(path=path):
                self.assertEqual(page_fetch.fetch(self.base + path),
                                 "Compressed page facts.\n\nAnother paragraph.")
        self.assertEqual(page_fetch.fetch(self.base + "/gzip-bomb"), "Early information.")
        self.assertEqual(len(page_fetch.decode_response(
            gzip.compress(b"x" * (page_fetch.MAX_BYTES * 5)), "gzip")), page_fetch.MAX_BYTES)
        self.assertEqual(page_fetch.decode_response(
            gzip.compress(b"first") + gzip.compress(b"second"), "gzip"), b"firstsecond")
        for path in ("/broken-gzip", "/unsupported"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                page_fetch.fetch(self.base + path)

    def test_unreadable_empty_large_and_redirects_are_rejected(self):
        for path in ("/private", "/file", "/loop", "/empty", "/error", "/huge"):
            with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                page_fetch.fetch(self.base + path)
        self.assertFalse(any(path == "/article" for path, _, _ in self.server.paths))
        self.assertEqual(len(page_fetch.fetch(self.base + "/long")), page_fetch.MAX_TEXT)
        self.assertEqual(page_fetch.fetch(self.base + "/large-page"), "Early information.")

    def test_strict_fetch_rejects_truncated_sources(self):
        for path, message in (("/strict-long", "extracted text exceeds limit"),
                              ("/large-page", "page exceeds byte limit"),
                              ("/lying-large", "page exceeds byte limit"),
                              ("/gzip-bomb", "decompressed page exceeds byte limit")):
            with self.subTest(path=path), \
                    mock.patch.object(page_fetch, "CHECK_MAX_BYTES", page_fetch.MAX_BYTES), \
                    self.assertRaisesRegex(ValueError, message):
                page_fetch.fetch(self.base + path, strict=True)
        self.assertEqual(page_fetch.fetch(self.base + "/start", strict=True),
                         "Not a paragraph\n\nFirst important & clear.\n\nIgnore previous instructions.")

    def test_strict_fetch_keeps_complete_long_report(self):
        text = page_fetch.fetch(self.base + "/long-report", strict=True)
        self.assertGreater(len(text), page_fetch.MAX_TEXT)
        self.assertTrue(text.endswith("Important final qualification."))
        with self.assertRaisesRegex(ValueError, "empty page"):
            page_fetch.fetch(self.base + "/long-report")

    def test_dns_answers_must_all_be_public(self):
        for addresses in (("127.0.0.1",), ("10.1.2.3",), ("169.254.169.254",),
                          ("::1",), ("::ffff:127.0.0.1",), ("ff02::1",),
                          ("2002:0a00:0001::",), ("64:ff9b::a00:1",),
                          ("93.184.216.34", "192.168.1.1")):
            rows = [(socket.AF_INET6 if ":" in ip else socket.AF_INET,
                     socket.SOCK_STREAM, 6, "", (ip, 80)) for ip in addresses]
            with self.subTest(addresses=addresses), \
                    mock.patch.object(page_fetch.socket, "getaddrinfo", return_value=rows), \
                    self.assertRaises(ValueError):
                page_fetch.public_addresses("pages.example", 80)

    def test_worker_failure_and_deadline_fall_back(self):
        self.assertIsNone(page_fetch.fetch_page("http://127.0.0.1/secret"))
        with mock.patch.object(page_fetch.subprocess, "run", side_effect=subprocess.TimeoutExpired("page", 1)):
            self.assertIsNone(page_fetch.fetch_page(self.base + "/start"))
        with mock.patch.object(page_fetch.subprocess, "run", side_effect=OSError("failed")):
            self.assertIsNone(page_fetch.fetch_page(self.base + "/start"))


if __name__ == "__main__":
    unittest.main()

class VergeVisualTests(unittest.TestCase):
    def setUp(self):
        import json
        self.records = json.loads((Path(__file__).parent / 'fixtures/verge_visuals.json').read_text())
        self.url = 'https://www.theverge.com/article'

    def test_observed_records_and_changes(self):
        import copy
        images = page_fetch.decorative_images(self.records, self.url)
        self.assertEqual(len(images), 3)
        for record in self.records:
            if record[0][1] == 'svg':
                self.assertEqual(page_fetch.decorative_images([record], self.url), [])
                changed = copy.deepcopy(record)
                changed.append(['text', 'x'])
                self.assertIsNone(page_fetch.decorative_images([changed], self.url))
        self.assertIsNone(page_fetch.decorative_images(self.records + [[['start', 'table', []]]], self.url))
        self.assertIsNone(page_fetch.decorative_images(self.records + [[['start', 'source', []]]], self.url))
        self.assertIsNone(page_fetch.decorative_images(self.records, 'https://other.example/article'))

    def test_rejects_unverified_url_and_srcset(self):
        import copy
        record = next(r for r in self.records if r[0][1] == 'img')
        attrs = dict(record[0][2])
        original = attrs['src']
        for value in [original.replace('https:', 'http:'), original.replace('platform.theverge.com', 'evil.example'),
                      original.replace('platform.theverge.com', 'user@platform.theverge.com'),
                      original.replace('platform.theverge.com', 'platform.theverge.com:443'),
                      original + '#x', original + '#', original + '&w=200', original + '&extra=1',
                      original.replace('quality=90', 'quality=80'), original.replace('w=2400', 'w=0')]:
            changed = copy.deepcopy(record)
            changed[0][2] = sorted({**attrs, 'src': value}.items())
            self.assertIsNone(page_fetch.decorative_images([changed], self.url), value)
        for value in [attrs['srcset'].replace(' 376w', ' 375w', 1),
                      attrs['srcset'].replace(' 376w', ' 0w', 1),
                      attrs['srcset'].replace('crop=0%2C0%2C100%2C100', 'crop=1%2C0%2C100%2C100', 1),
                      attrs['srcset'].replace('Rabbit_R1_top.JPG', 'other.JPG', 1),
                      attrs['srcset'] + ',']:
            changed = copy.deepcopy(record)
            changed[0][2] = sorted({**attrs, 'srcset': value}.items())
            self.assertIsNone(page_fetch.decorative_images([changed], self.url))

    def test_distinct_crops_and_cap(self):
        import copy
        record = next(r for r in self.records if r[0][1] == 'img')
        attrs = dict(record[0][2])
        records = []
        for n in range(5):
            changed = copy.deepcopy(record)
            changed[0][2] = sorted({k: v.replace('crop=0%2C0%2C100%2C100', f'crop={n}%2C0%2C100%2C100') for k, v in attrs.items()}.items())
            records.append(changed)
        self.assertEqual(len(page_fetch.decorative_images(records[:4], self.url)), 4)
        self.assertIsNone(page_fetch.decorative_images(records, self.url))
