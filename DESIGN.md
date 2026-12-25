---
name: News
description: A quiet research bulletin for checked news.
colors:
  ground: "#f3f6f5"
  ink: "#182a31"
  muted: "#475e65"
  link: "#075c5c"
  link-hover: "#003f40"
  rule: "#c3d0ce"
  selection: "#c8e4df"
typography:
  body:
    fontFamily: 'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif'
    fontSize: "1.0625rem"
    lineHeight: 1.7
  headline:
    fontSize: "1.75rem"
    lineHeight: 1.25
    letterSpacing: "-0.02em"
  headline-mobile:
    fontSize: "1.5rem"
  sources-heading:
    fontSize: "1rem"
    lineHeight: 1.4
  masthead:
    fontSize: "1.25rem"
    fontWeight: 700
    lineHeight: 1.3
  metadata:
    fontSize: "0.875rem"
    lineHeight: 1.5
spacing:
  phone-gutter: "1rem"
  desktop-gutter: "1.5rem"
---

# Design System: News

## Overview

A quiet research bulletin for readers scanning checked news in ordinary indoor
light. The news is the interface: show each complete article once, immediately
after a compact masthead, with its sources at the end. Both the stream and
individual articles use the same reading frame.

## Colors

- Cool off-white `#f3f6f5` ground, blue-black `#182a31` text, slate `#475e65`
  metadata, and dark teal `#075c5c` links. Hover uses `#003f40`; fine separators
  use `#c3d0ce`. Text and link colors meet at least 4.5:1 against the ground.
- Selection uses `#c8e4df` with the ink color.

## Typography

One system sans stack, 17px body text and 1.7 line height. Headlines are 28px,
24px on narrow screens; the masthead is 20px and metadata 14px. Headlines
balance across lines and paragraphs use pretty wrapping where supported.

## Layout

The centered column is capped at 60ch (roughly 65–75 characters of proportional
prose). At 480px and below the single column has 16px side padding and reduced
story spacing. Long titles and URLs wrap rather than widening the page.

## Components

The masthead and stories have fine horizontal rules; stories have generous
vertical separation, not cards. Paragraphs, quotes, lists and the final Sources
section have distinct spacing. Metadata describes source publication time, not
the date of the event.

Links remain underlined, darken on hover, and have a 3px offset focus outline
for keyboard navigation. The article masthead's News link returns to the actual
index filename; headline links open individual articles.

With no qualifying articles the masthead remains and the page says
“No checked articles yet.” Pages have no scripted loading state; build and
unavailable-page errors remain terminal and browser errors respectively.

## Do's and Don'ts

`styles.css` is the editable source of these rules; the builder embeds it in
each generated page so the design also works directly from disk.
Keep complete articles in reading order and sources last; avoid cards,
decorative images, tracking labels and motion.
