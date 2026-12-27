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
light. The news is the interface: show each article once after a compact
masthead, with its sources at the end. The homepage leads with the complete
newest story beside a group of compact secondary stories on wide screens.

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

Individual article pages use a centered 60ch reading frame. The homepage uses a
wider 110ch frame, with a prominent lead and secondary stories in adjacent
columns when there is room; a single story keeps the 60ch measure. Prose remains
capped at 60ch. Below 900px the homepage stacks in reading order, lead first.
When secondary stories exist, a shortcut above the lead headline jumps to the
first one at these narrower widths.
At 480px and below pages have 16px side padding and reduced story spacing;
otherwise they have 24px gutters. Long titles and URLs wrap rather than widening
the page.

## Components

The masthead and stories have fine horizontal rules; stories have generous
vertical separation, not cards. Paragraphs, quotes, lists and the final Sources
section have distinct spacing. Metadata describes source publication time, not
the date of the event.

Secondary stories show their headline, date and opening sentence initially. A
native, keyboard-operable disclosure reveals the remaining text and final
Sources list in place, without JavaScript. Its teal, underlined control shares
the links' visible focus treatment. The lead remains open.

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
