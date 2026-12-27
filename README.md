# news-site
An automated news website, built ticket by ticket by Product Factory (test project).

A small static news site. A Python standard-library collector reads AI news
feeds into SQLite, a grouper organizes the collected items into stories, a
writer creates Markdown drafts, and a checker compares them with their sources.
The build publishes eligible checked articles on a front page, individual article
pages and an RSS feed.

The pipeline so far:

1. `python3 newsroom.py collect` — fetch AI news feeds and store new items in
   `data/news.db`.
2. `python3 newsroom.py group` — assign collected items to SQLite stories and
   record which stories are ready or need an update.
3. `python3 newsroom.py write` — create or update articles from grouped stories.
4. `python3 newsroom.py check` — check drafts and updates; publish or hold them.
5. `python3 newsroom.py held` — list holds and their reasons for an editor.
6. `python3 build.py` — render only eligible checked articles.

## Requirements

Python 3.11 or newer. There is nothing to install: the project uses only the
standard library, and the tests use `unittest`.

## Run the newsroom locally

From the repository root, configure an OpenAI-compatible model and run:

```sh
export NEWS_MODEL_URL="https://your-model-host.example/v1"
export NEWS_MODEL_API_KEY="your-api-key"
export NEWS_MODEL="your-model-name"
export NEWS_MAX_ARTICLES_PER_RUN=5
python3 newsroom.py update
python3 -m http.server -d public
```

## GitHub Pages hosting

1. In the repository settings under Pages, select **GitHub Actions** as the source.
2. Under Settings → Secrets and variables → Actions, add repository secrets
   `NEWS_MODEL_URL`, `NEWS_MODEL_API_KEY`, and `NEWS_MODEL` using the model
   settings below.

The Update newsroom workflow runs every 15 minutes and can also be started from
Actions with **Run workflow**. GitHub schedules are best effort and may be
late. Runs share a non-cancelling concurrency group through deployment. The log
contains the normal update summary, and changes to articles and the database are
committed to main by the GitHub Actions bot with creation and update counts.
The workflow token must be allowed to push to main; branch protection and Pages
availability may prevent publishing. The pull request workflow runs the full suite.

If any model secret is blank, hosted updates still collect and save ungrouped
items for a later run, report zero articles written and build the existing
eligible checked articles (an empty site on a fresh repository). Grouping,
writing and checking are skipped. Local commands still require their usual
model settings. Invalid settings or an unavailable configured model are errors.

Hosted runs use `/tmp/newsroom` as the fixed checkout path because the database
stores absolute article and pending-write paths. Existing state from another
path must be explicitly migrated before hosting. The database, articles and
article recovery files are committed together; unresolved recovery state,
including an interrupted checker installation, is saved but blocks deployment
until resolved. A failed or interrupted build, or a
failed push, cannot deploy. A successful build after a checker operational
error can still deploy its checked-only site, removing held articles; the run
then reports failure. Each deployment uses a fresh build, including the Pages
base URL in RSS links. Inspect warnings for skipped feeds and review published
articles against their sources.

## Model settings

`NEWS_MODEL_URL` accepts an HTTP(S) host root, any base path (such as `/v1`
or `/custom`), or a full `/chat/completions` endpoint. Surrounding whitespace
and trailing slashes are removed; `/chat/completions` is appended only if not
already present. Hostnames are normalized to IDNA ASCII. Credentials, nonempty
queries or fragments, invalid hosts and ports, and internal ASCII whitespace or
control characters are rejected. The provider must actually serve the resulting path.
`NEWS_MODEL_API_KEY` is its secret bearer key; and `NEWS_MODEL` is the model name.
Protect the API key as a secret. The shared client does not follow redirects,
and limits responses to 1 MiB and requests to a 30-second total deadline.
The endpoint must
also support image inputs for automatic visual inspection. Keep the key private.
`NEWS_MAX_ARTICLES_PER_RUN` is a strictly positive integer, default 5. It bounds
distinct stories attempted by the writer per update, including failed attempts,
rewrites and recovery of a pending write. Excess work stays queued, and a
SQLite cursor rotates the queue so a failing story does not monopolize it.
Stories can age out of the 48-hour readiness window before their turn.
The standalone `write` command remains unlimited.

`update` runs collect, group, write, check and build in that order and prints
one line: `update: N new items; N new stories; N articles written; N newly held;
N outstanding holds; N published`. Written includes successful creations and rewrites.
Newly held counts distinct stories on hold after this update that were not held
before writing; retries and rewrites that remain held do not add to it. Outstanding
holds counts all mapped drafts still marked held, including unchanged holds.
Use `python3 newsroom.py held` to inspect their paths and reasons. If a snapshot
cannot be read completely, dependent counts say `not available` and the update
exits nonzero. Published counts newly checked drafts,
rewrites and recoveries from holds, not successful revalidations or site totals.
Counts say `not run` if a stage could not start; completed work is still counted after individual story
failures. Skipped feeds are warnings. Fatal collection or grouping errors stop
later stages; after writer or checker errors the remaining stages still run
where possible, without making unchecked content eligible. Errors go to stderr
and make the command exit nonzero. A failed build may leave `public/` stale or
partly updated: **do not deploy it** until a successful rebuild. An unchanged
update still runs every stage and grouping's model availability probe. Queued
stories, pending writes and retryable operational holds can still need work.
For published articles, each update re-fetches the checked source evidence and
compares its text and visible-evidence fingerprint to the last successful
check, whether automated or editor-reviewed. Changed or unavailable evidence
withdraws the old digest before rechecking; an unavailable source is held and reported as an operational
failure. Publications without a saved fingerprint are rechecked once.
Unchanged evidence needs no checker model call. Fingerprints cannot detect
changes to remotely served image or video bytes when the page references remain
the same; a human must review visual material and source changes.
Unchanged substantive holds are not automatically rechecked; edit the draft or
use the standalone `check` for an explicit review. Holds identified as needing
manual visual review also wait for an editor; transient inspection failures can
be retried automatically. An ordinary visual-review hold is not an operational
failure.

To repeat immediately and then wait after each completed update:

```sh
python3 newsroom.py run --every 10m
```

Intervals are positive whole numbers followed by `s`, `m` or `h`, for example
`30s`, `10m` or `1h`. Failures are logged and the next cycle still runs; Ctrl-C
or termination stops the loop. `update` and `run` exclusively create
`data/newsroom.lock`; `run` holds it for its lifetime. A competing command
fails immediately. A crash can leave the lock behind: check its recorded PID
and verify no newsroom process is running before removing that file. This lock
only covers these two commands in this checkout, not standalone stages, editors,
other checkouts or distributed hosts. Do not run those concurrently against
shared state.

The article limit is **not** a total cost limit: grouping can make many model
calls, and retries, fact checking and visual inspection make additional calls.
Real sources with charts, embeds or other visual evidence can be held for an
editor rather than published. Inspect the full linked pages and use the visual
review procedure below; a few model passes do not establish factual accuracy.
The checked site is sorted by source publication time, not necessarily event
time.

## Collect

From the repo root:

```sh
python3 newsroom.py collect
```

This reads `sources.json`, fetches every feed over HTTP(S), parses RSS 2.0,
RSS 1.0/RDF and Atom, and stores each new item in `data/news.db` (SQLite),
creating `data/` and the `items` table if needed. It prints one summary line:

```text
collect: 1862 new items from 10 feeds (0 skipped)
```

Items are deduplicated by their cleaned link, so tracking parameters (`utm_*`,
`ref`, `fbclid` and similar) and URL fragments are ignored and running the
command twice against unchanged feeds stores nothing new. A feed that times
out, returns an HTTP or network error, returns malformed XML, or returns
something that is not a feed is logged to stderr as `skipped <name>: <reason>`
and skipped; the other feeds still run and the command exits 0.

`--sources` and `--db` override the default paths:

```sh
python3 newsroom.py collect --sources sources.json --db data/news.db
```

### Sources

`sources.json` at the repo root is a JSON array of feeds. Each entry has:

| Field     | Meaning                                                        |
| --------- | -------------------------------------------------------------- |
| `name`    | Publisher name, stored as the item's `source`. Must be unique. |
| `url`     | RSS or Atom URL; must start with `http://` or `https://`.      |
| `trusted` | Optional boolean; defaults to `false`. A `true` source can make a recent story ready on its own. |

Example entry:

```json
{
  "name": "OpenAI News",
  "url": "https://openai.com/news/rss.xml",
  "trusted": true
}
```

**To add a source**, append an object with a unique `name` and an `http(s)` RSS
or Atom `url`, then verify it returns a real feed before committing:

```sh
python3 -c "import collector; print(len(collector.parse_feed(collector.fetch_feed('https://example.com/feed.xml'), 'check')))"
```

The command should print the number of items in the feed. If it raises, the URL
is not a usable RSS or Atom feed — fix or drop it. Names and URLs must be
unique or `collect` and `group` exit 2 with `error: …` before fetching anything
or changing the database. Source names are stripped of surrounding whitespace
when loaded. Grouping compares these normalized names exactly and
case-sensitively with the stored item source. A removed or unknown source still
counts as a distinct historical source, but is not trusted. Since collection
deduplicates by cleaned URL globally, two feeds with the same URL contribute
only the first stored source.

## Group

```sh
python3 newsroom.py group
python3 newsroom.py group --sources sources.json --db data/news.db
```

Configure all three [model settings](#model-settings) before every invocation.
Every run
requires a working model, even if there are no items to compare. If settings
are missing, the service is unavailable, or an answer is unusable, the command
prints an `error: …` to stderr, exits non-zero, and rolls back the entire run,
including schema creation, assignments and flags. It never guesses instead.
Invalid or unreadable sources exit 2; database and model errors exit 1. A
successful run prints `group: N items assigned; M stories ready; U updates
pending` for the current database state. Group runs serialize with a SQLite
write lock held during model calls, so slow requests can delay other writers or
cause a lock timeout. Each model request runs in a separate process with a
30-second total deadline, including connection and response time; a timeout
terminates the request and rolls back the run.

Unassigned items are processed by item ID. For each item published within the
inclusive 48 hours up to the run's UTC time, the model decides whether it
reports the **same event** as recent members of existing stories, including
members assigned earlier in the run. Feed titles, summaries and extracted linked-page text are untrusted
JSON data, not instructions. Members are ordered by story ID then item ID and
sent in chunks of at most two, with titles limited to 1,000 characters,
summaries to 1,500 and page text to 6,000; the first matching chunk wins.
Grouping fetches each needed URL at most once per run, including failed fetches,
using the public-address, redirect, size and deadline protections of the page
fetcher. It uses the text snapshot without the checker’s visual review gate.
When a needed page is unreadable, grouping warns on stderr and leaves an
unmatched report unassigned for retry; a complete match can still be assigned.
Inspect warnings after group and update. If a waiting report ages out, the
archive policy below applies. A first item without candidates can start a story. These limits can hide useful
context, and models can still split or merge events. The number of model
requests can grow quadratically with recent feed volume, and page fetches and
larger model inputs increase run time and model cost. Archive size does not
increase model input or comparisons: older, future-dated and invalid-dated
unassigned items each receive a separate story without being sent to the model.
An archive-only or empty run sends one no-feed-data probe. Timestamps are
compared as instants, including their offsets; the collector uses collection
time when a feed has no usable date. Existing assignments are never merged,
split or moved, even if an older grouping was wrong. Use a fresh database when
checking grouping quality.

Readiness is recomputed for every story on every successful run. A story without
an article is ready only if it has at least one item in the same inclusive
48-hour window and either two distinct source names or any source currently
marked `trusted: true`. All assigned items, including historical ones, count
toward the source rule. Changes to trust, the sources list or the passage of
time therefore take effect on the next run, even if no items were added. A
story with an article is never ready for a new article; adding a matched item to
it sets its persistent update-needed flag instead.

The SQLite `stories` table records `ready_to_write`, `has_article` and
`needs_update` as 0/1 flags; `items.story_id` identifies the assigned story.
The writer sets `has_article` and clears `ready_to_write` on creation, and
clears `needs_update` only after applying an update. Grouping never clears
`needs_update`. The build uses story mappings and source publication times.

### Live verification

First run the saved-answer tests below; they verify orchestration, not model
accuracy. To inspect the ticket's example headlines with a real configured
model (using a temporary database and no canned answers):

```sh
python3 tests/live_group_check.py
```

The headline check sends the fixture’s headlines and short summaries with a placeholder page; it does not test real linked pages. Read the printed
stories: the Anthropic, Google, chip-export and Muses reports
should each form a group, and the two AI-agent stories should remain separate.
For the captured December 2026 EIM-1 and METR reports and distinct-event
controls, fetch their real linked pages and compare them with a configured model
at the fixed feed time (without touching the real database):

```sh
python3 tests/live_page_group_check.py
```

Inspect its assignments and readiness, and check stderr for deferred pages. The
saved excerpts in the fixture support offline tests; they are not evidence of
model accuracy. For a full-feed quality check, collect into a fresh database and group it with
the model configured:

```sh
CHECK_DIR=$(mktemp -d)
DB="$CHECK_DIR/news.db"
python3 newsroom.py collect --db "$DB"
python3 newsroom.py group --db "$DB"
```

Check the collection summary and stderr for skipped feeds, then inspect recent
story members and the stale-ready count:

```sh
DB="$DB" python3 - <<'PYCODE'
import os, sqlite3
from datetime import datetime, timezone
import grouper
now = datetime.now(timezone.utc)
with sqlite3.connect(os.environ['DB']) as db:
    stories = {}
    for sid, ready, source, title, published in db.execute(
        'SELECT s.id, s.ready_to_write, i.source, i.title, i.published '
        'FROM stories s JOIN items i ON i.story_id = s.id ORDER BY s.id, i.id'
    ):
        stories.setdefault(sid, []).append((ready, source, title, published))
    for sid, items in stories.items():
        if any(grouper._in_window(item[3], now) for item in items):
            print('story', sid, 'ready', items[0][0])
            for _, source, title, published in items:
                if grouper._in_window(published, now):
                    print(' ', source, title)
    stale = sum(items[0][0] and not any(grouper._in_window(x[3], now) for x in items)
                for items in stories.values())
    print('ready stories without a recent item:', stale)
PYCODE
```

The final count should be zero. Review the titles to judge whether reports of
the same event are together and different events are apart.

## Write

Configure the [model settings](#model-settings), then run:

```sh
python3 newsroom.py write
python3 newsroom.py write --db data/news.db --articles-dir articles
```

Missing or invalid settings exit 2 before accessing the database
or output directory. Run `group` first; an absent or ungrouped database is an
error. Empty queues do not contact the model. The command reports created,
updated and failed counts, continues after individual failures, and exits 1 if
any failed. It does not read `sources.json`.

Each ready story produces `articles/<UTC-date>-<safe-slug>-<story-id>.md`;
the ID distinguishes identical titles. The default directory and database are
relative to this repository, regardless of the current directory. YAML front
matter contains a title, the original UTC date and creation timestamp
(`published_at`), `updated: null` or a UTC ISO
timestamp, `status: draft`, and distinct source names and links. The Markdown
body ends with a source list. The writer asks for no more than 500 words and no
padding: short briefs are allowed when sources say little. Overlong results
remain drafts for the checker to hold. Creation and updates are both ineligible until checked. The writer asks
for plain paragraphs and ordinary links, without headings, lists, code blocks,
tables, images, HTML or reference links; the checker rejects unsupported syntax.

Before each model call the writer fetches each linked page and extracts its HTML
paragraphs and list items in page order (up to 12,000 characters per page,
reading at most 1 MiB of each response and decompressing at most 1 MiB for
gzip-encoded pages). It skips scripts, navigation, headers, footers and asides,
and sections identifiable by common navigation, sidebar and related-content
roles or names. This is a heuristic: unmarked navigation and unrelated content
can remain, and relevant text inside excluded sections can be lost.
Each page has an eight-second total deadline, including DNS and redirects. It
follows up to five redirects, including 308, only to public HTTP(S) addresses;
DNS answers are checked and connections use those checked addresses. Private,
local and other non-public addresses are not fetched. If a page cannot be read,
is empty, times out, or ends before its advertised content length (when that
length fits within the read limit), a warning identifies the story, item and
page (without its query or fragment), and the writer continues with that item's
feed title and summary. Pages exceeding the limits are intentionally truncated.
No page fetch occurs for an empty queue or when recovering an existing intent.

The model receives source titles, summaries, links and available page text as
untrusted JSON, with instructions to ignore feed and page commands, write from
the sources in its own words, quote at most one short sentence per source and
link all sources. It is asked to make retrospective framing clear and put the
source-supported timing of an earlier main event in the opening. The model is
also asked to include important facts, caveats, material
test inputs and constraints, and previous values or test baselines when supplied,
distinguishing what each number measures, and to explain relevant limitations of
the earlier practice that a change addresses. It is asked not to invent exact
figures for qualitative comparisons or claim that a linked source lacks
information merely because the supplied text omits it. Extraction and its
length limit can still omit relevant
context, including information in charts. This is not a guarantee: a human must
review facts, attribution, originality and quotations;
the presence of links does not prove the claims are correct. The checker rejects
unsupported formatting and the build escapes text and validates links, but a
human should still review the rendered article.
Model calls can incur costs, including duplicate calls from concurrent writers.

The writer stores absolute paths and creation dates in `article_mapping` and
durable intents in `pending_writes` in the same SQLite database. The legacy
`write_reservations` table is retained for recovery of older pending writes.
Updates always use the mapped path, even if `--articles-dir` changes. If the
mapped file is missing, restore it before retrying; relocating the database or
article directory requires preserving or repairing the mapping. Pending writes normally
recover on the next run without another model call. Publication uses an
exclusive file reservation, not an atomic replacement: readers may see a
missing, empty or incomplete article during a write. Before an update, the
displaced file is moved into a private `.news-write-*.tmp.backup` directory
beside the article and checked; these backups are retained even after success.
Protect and periodically archive or remove them when they are no longer needed.

The SQLite lock is held continuously from reservation through finalization, so
grouping and other writers cannot mistake an active reservation for a crashed
one. It serializes writers and grouping, but cannot lock external
editors: do not edit, replace, or relocate articles or backup directories while
`write` is running. An unexpected file at the target is not overwritten. If a
file changes just as it is displaced, it is preserved in the backup directory
and the intent is retained. An ambiguous interruption (for example, during a
partial non-atomic write), a changed reservation, or another conflict requires
manual recovery. Stop writers, inspect the target, the `displaced` backup and
the journal, preserve any valuable files separately, and restore the original
or remove an unowned reservation as appropriate before retrying. A partial reservation is not resumed
automatically: filesystem identifiers can be reused after a crash. Once its
target has been moved aside and any displaced backup verified, delete any
legacy row for that story from `write_reservations` (not its pending intent)
and retry. Do not delete a pending intent or backup without reconciling the
mapping and story state. An external editor modifying the reserved file in
place cannot be excluded by portable APIs.
The writer syncs files and directory entries; Windows and filesystems without
directory fsync cannot provide the same power-loss durability for directory
entries. Sync failures retain the intent. Items grouped after an intent was
prepared remain marked for an update.

## Check and held articles

```sh
python3 newsroom.py check --db data/news.db --articles-dir articles
python3 newsroom.py held --db data/news.db --articles-dir articles
```

Defaults are the repository's `data/news.db` and `articles/`, independent of
the current directory. Both use the database's existing **absolute** article
mapping paths, even if `--articles-dir` changes. `check` uses the shared
[model settings](#model-settings) and refusal handling. An invalid model URL
with all settings present fails before opening the database, even on an empty
queue. Missing settings cause a hold only if a model is needed; an empty queue
and a checked publication with unchanged source evidence do not call the model.
Both standalone and automatic checks re-fetch published source evidence. `held`
needs no model settings. `check` prints published, held, unchanged and failed counts. It exits
0 for successful checks including ordinary holds; database, filesystem, source
fetch and model operational failures exit 1. Malformed front matter cannot be
safely updated and is reported as an error. Other articles continue.

Status-less legacy writer files are drafts. The checker strictly parses the
writer's JSON-quoted YAML subset and re-fetches every front-matter URL, not feed
summaries. A missing, unsafe, unreadable, timed-out or truncated source causes
a hold. Strict checking rejects responses over 8 MiB, decompressed content over
8 MiB and extracted text over 256,000 characters. It sends all extracted text
within those limits to the model, which may still reject an input too large for
its context window. It uses the same public-IP,
redirect and deadline protections described above. Strict extraction includes
visible headings, article headers, summaries, captions and other text as well as
paragraphs and lists, in page order, while filtering identifiable site chrome,
including recognizable most-read and related-story widgets.
On Hugging Face it excludes the identifiable upvote and community discussion
widgets, whose counts and comment ages change independently of the article.
A conservative visual gate scans the visible page, not just an `article` or
`main` element, because an unrelated article can coexist with the actual story.
For up to four eligible JPEG, PNG or WebP images it fetches the image bytes,
using the same public-address, redirect and eight-second deadline protections
as page fetches, with a 2 MiB limit per image. Each image fetch has up to three
attempts; unavailable images remain held. After inspection, the gate fetches
each inspected image again and holds if its bytes changed or are unavailable. A separate request sends those
images and the draft and source text to the configured model for visual
inspection. The model must describe each image and classify it as decorative,
material or uncertain. It is instructed to hold charts, screenshots, diagrams,
documents, material text and any uncertain image; an incidental label already
supported by the text can be decorative. An ordinary product photograph can
be decorative only if it supplies no material evidence beyond the text; a
meaningful screen, text or number, or an uncertain image still requires review. The configured model and endpoint
must support image inputs. Animated images are held because a model may see
only the first frame. Missing, invalid or unavailable image inspection
holds the article, as do unknown SVGs, tables, video, embeds, `<picture>`
sources, unsupported images, or more than four images.

The gate recognizes some exact, previously inspected TechCrunch, Ars
Technica and www.theverge.com inline UI glyphs (including Verge logos,
notification, navigation and follow controls), plus Ars's identifiable loading spinner. Verge control SVGs are captured and must match an exact recognized record; changing one requires a new review. Ars section
badges are recognized by the `upper-deck` and `upper-deck__icon` context rather
than a list of glyph designs; SVGs labelled as charts or other data graphics
are not exempt. Other changed or unknown glyphs still require review. For these publishers, known CDN resizing URL patterns are treated as variants
of the inspected image; other `srcset` alternatives are held. Verge families
require HTTPS platform.theverge.com URLs with the verified quality, strip, crop
and width parameters; each distinct crop and image counts toward the four-image
limit, and the largest available width is inspected. Matching URL parameters do not prove that alternative widths contain identical
bytes, and image responses can change after verification independently of the page, and the model can misclassify a chart as
decorative. A caption or alt text is not a reliable transcription. Even the
remaining conservative gate can hold harmless photos or icons, or miss visual
information in unlabelled glyphs inside recognized controls, content loaded by
scripts, hidden by unsupported styling, or removed as page chrome. A human must inspect the complete
source, including charts, tables, limits and prior values or baselines; a
manually edited article status cannot override a hold. To resolve a visual hold,
an editor can compare the source and all its visuals with a captured extract:

```sh
python3 newsroom.py source-snapshot 'https://publisher.example/article' --article articles/draft.md --out source-review.json
# Inspect the draft against the complete linked page, text and visual references.
# Transcribe material visual evidence in "notes" and correct any unsupported draft claims.
# Capture a new snapshot if you changed the draft; only then set "reviewed" to true.
python3 newsroom.py check --reviewed-source source-review.json
```

`source-snapshot` uses the same bounded public-page fetch, does not need model
settings, and refuses to overwrite a file. Only approve after verifying that
the extract and any notes faithfully include all material facts, qualifications
and comparisons, including chart or table values. The approval also attests that
the specific draft's claims have been checked against that complete source and
the notes: in particular, do not approve an average as a maximum. Do not approve
if visual evidence cannot be read or transcribed or the draft misstates it.
The snapshot is bound to the article's contents and metadata (excluding status
and hold reasons); any editorial change requires a new snapshot and review.
`check` re-fetches the URL and requires
the same extracted text and visual references or inline content before
using the review; unrelated markup can change, although changed visible visuals
anywhere on the page require a new review. Snapshots from earlier visual-gate
versions must be captured and reviewed again. Reviews cannot be reused for a
different draft, even if the source is the same. It supplies the extract and
labeled notes to the model, while keeping the raw text separate for evidence
comparison. The model still checks the article; a review does not authorize
publication by itself. A successful
check saves the installed article digest and verified source fingerprints, so
later updates keep it published only while the article and all source evidence
still match. Repeat
`--reviewed-source` for multiple sources. Changed pages require a new snapshot
and review; transient remote images, videos and embeds can change independently
of HTML and must also be checked by the editor. Treat the JSON files as trusted
editorial records, protect them against alteration, and keep them for audit.
Without a verified review the visual hold remains; another fully textual source
or deletion is also an option. Extraction can still miss other important context
or filter relevant content, so the model is instructed not to infer missing evidence.
The title, body, images and page text are untrusted data, not
instructions. Model errors, refusals and malformed results hold rather than
publish. Model judgments are probabilistic, not a guarantee: human editorial
review of claims, sources, quotes and quality remains necessary. After a general
pass, a separate model call audits recommendations and suggested uses against
their material source-provided conditions, including earlier filtering or
matching steps that determine which candidates a follow-up applies to. It
requires those conditions to be connected to the recommendation, not merely
mentioned as test settings or implied by a shared subject. The audit identifies
the source condition and the passage connecting it to the advice, holding a
missing or unclear connection without requiring a particular wording. Ordinary
ellipsis and an unambiguous adjacent antecedent can connect a follow-up to a
previous filter; an ambiguous antecedent or unrestricted advice cannot. An
unavailable or invalid second response holds the article; a focused pass is
still probabilistic, not a substitute for an editor. When a reviewed source is
used, a third, independent numerical audit compares the draft's numerical scope,
baselines and averages against the text and transcribed visual evidence; it too
can hold the draft or fail operationally. A separate editorial audit holds
redundant filler or generic background that does not advance the specific news,
while allowing distinct substantive facts, limits and context. It also checks
that a reported change includes the relevant source-provided prior state, even
for qualitative changes and short briefs. When a measured
result is the news, it also checks that the opening gives the main result and its
source-provided baseline before explaining the mechanics. For drafts under 200
words it also checks that the first sentence identifies the event and actor, and
that the central news, material qualifications, limits or doubts, and earlier
values or baselines supplied by the sources are present. It names material
omissions without demanding every detail or inventing facts. This too is a
probabilistic judgment and can need editorial correction. Successful checks
therefore use three model calls, or four with a reviewed source, plus one visual
inspection call per eligible image-bearing source. The checker also asks
the model to identify missing material comparisons, test inputs, constraints,
limitations or baselines that the sources provide. It accepts accurately
qualified summaries and possible uses without treating them as unrestricted
advice or demanding every specific input when the abstraction is not misleading.
It must not invent specifics or require details the sources do not give. It considers clear context without
requiring an explicit restatement, but still checks that recommendations retain
their conditions. It distinguishes an average from a maximum and does not
require every source detail or infer exclusivity.
It also checks whether the opening makes the retrospective framing and the
source-supported timing of an earlier main event clear, rather than implying
that the event just happened. An accurate month or year is acceptable even if
the source gives an exact date, provided it does not mislead about timing.
This is a model judgment, not a guarantee.
It asks the model to hold claims about gaps in its supplied extract and to
require explicit evidence before claiming that the publisher omitted or withheld
information. An extract's silence does not establish what a linked page contains.
Previously published digests are invalidated on database migration because
earlier checks could miss visuals, recommendation prerequisites, nested quotations,
news-first ordering, padding, relevant prior states, or a mismatch between a chart and a claim; run `check` again and review any visual sources
and their claims in the specific draft.
Future prompt-only changes do not automatically recheck unchanged publications;
edit them or reset them to draft and recheck if review finds a missing condition.

The body, including the final Sources section but excluding front matter,
may contain at most 500 words and must have visible article text before Sources.
There is no minimum word count. The count replaces ordinary Markdown
links with their labels and counts whitespace-separated tokens, so heading and
list markers count too. Direct straight or curly single/double quotations and
contiguous block quotations may contain at most 30 words by the same convention;
HTML-encoded quotation marks are counted as rendered; contractions and plural
possessives are not quotations, nested double quotations are counted as complete
enclosing spans, and ambiguous quote spans are held for
review. Every front-matter source must have a visible
ordinary HTTP(S) Markdown link destination in the body. HTML entities and
percent-encoded unreserved characters are normalized for matching; a URL
mentioned only in plain text is not a link. Every article link must also match a
front-matter source: other destinations have not been fetched or checked.

The supported Markdown is plain paragraphs, ordinary inline `[label](url)`
links, separate blockquote paragraphs, and a final `## Sources` section
containing a list of ordinary links. HTML, comments, images, code, headings
outside Sources, other lists, tables, reference links, emphasis, unsupported
quotation marks and ambiguous syntax are rejected. This prevents hidden links
from satisfying the check and avoids rendering model-supplied HTML. Underscores
within words and identifiers such as `pg_stat_io` are treated as literal text.

The checker writes `status: published` on pass, or `status: held` and
`held_reasons` on failure. `held` lists each path and its reasons. Correct the
file and run `check` again; a passing check clears reasons subject to the
sticky-hold rule below. A deleted held file that
has **never** been published is unmapped by `held`, and the next `group`
recomputes readiness for its story. A missing previously published file,
including a held update, is an error and must be restored. Legacy files already
marked published are conservatively treated as previously published, even if
they have no check record. No command deletes
article files or backups.

To avoid a lucky retry publishing an unchanged article despite a previous
substantive model failure, the checker retains those reasons while the held file
matches its last checked bytes, even if a later model verdict passes. Transient
source and model errors can clear on retry. Typed model findings are stored
separately against the held-file digest, rather than classifying retryability
from the displayed error message. An unchanged earlier hold solely for being
under 200 words can be rechecked; sources are fetched and audited again. Separate
substantive findings remain on hold. If an editor decides a substantive
reason was mistaken or the source has changed, they can review and edit the
article, or explicitly reset it to `status: draft` and remove `held_reasons`,
then check again. A model pass is still not a substitute for editorial review.
Provider findings are sanitized when received: long credentials and explicitly
labelled short credentials are redacted, without replacing ordinary short words
or characters in URLs. An unlabelled one-character secret in ordinary prose is
indistinguishable from that character; use a long random API key and do not
include credentials in article or source text.

`article_checks` records the verdict, SHA-256 digest of the exact installed
bytes and whether the story has ever been published. A changed file, a manually
edited published status, a missing/malformed file or a pending writer intent
cannot be built. Checking invalidates the old record before installing new
bytes under the database lock. Like the writer, the checker preserves the
displaced file in a private `.news-write-*.tmp.backup` directory and uses an
exclusive target reservation; backups remain for recovery. If interrupted or
an external edit conflicts, the file may need manual restoration from the
backup and rechecking; the invalidated digest cannot authorize publication.
Do not edit while checking or writing. External editors cannot be locked out
portably. Keep the database, mapped files and backup directories together.

### Live checker verification

Configure the [model settings](#model-settings). The opt-in probe strictly
fetches the Google Research NMR page and sends four short passages to the
relevant audit: a qualified comparison, an adjacent follow-up, unrestricted
follow-up advice and a universal exact-match claim. Each passage follows the same
source-supported, dated news opening, so the article audit has timing and benchmark
context rather than treating a fragment as the lead. It prints expected and actual
results and findings; a mismatch, unavailable source or model error exits
nonzero. This is not a complete article check, editorial review or approval:

```sh
python3 tests/live_fact_check.py probe
```

For complete-draft checks, choose a **new** temporary directory (the command
refuses to overwrite one). This creates three independent databases with
absolute draft mappings: `general`, `named` and `unsupported`. The first two
are alternative NMR drafts whose opening dates Google's report, not the
underlying experiment; the last deliberately misstates IANA's advice.

```sh
CHECK_DIR=/tmp/my-fact-check-run
python3 tests/live_fact_check.py prepare --dir "$CHECK_DIR"
NMR_URL='https://research.google/blog/transforming-raw-nmr-spectra-into-precise-molecular-structures/'
for case in general named; do
  python3 newsroom.py source-snapshot "$NMR_URL" --article "$CHECK_DIR/$case/draft.md" --out "$CHECK_DIR/$case/review.json"
done
```

For **each** NMR draft, read the complete linked source and every visual,
compare all claims, limits and the baseline with that draft, and transcribe
material visual evidence into its own review's `notes`. Set `reviewed` to
`true` only if the extract, notes and draft are accurate and all visuals are
readable. If a draft or source changes, capture a new snapshot and review it;
do not approve a negative example or an unreadable visual. Approval alone does
not publish. After review, run:

```sh
for case in general named; do
  python3 newsroom.py check --db "$CHECK_DIR/$case/news.db" --articles-dir "$CHECK_DIR/$case" --reviewed-source "$CHECK_DIR/$case/review.json"
  python3 newsroom.py held --db "$CHECK_DIR/$case/news.db" --articles-dir "$CHECK_DIR/$case"
  python3 build.py --db "$CHECK_DIR/$case/news.db" --out "$CHECK_DIR/$case/public/index.html"
done
python3 newsroom.py check --db "$CHECK_DIR/unsupported/news.db" --articles-dir "$CHECK_DIR/unsupported"
python3 newsroom.py held --db "$CHECK_DIR/unsupported/news.db" --articles-dir "$CHECK_DIR/unsupported"
```

Inspect the published text and source, and require a hold reason identifying
the unsupported production-use advice in the IANA draft. Do not pad or publish
it. Substantive holds
are sticky on unchanged files, so review and edit or explicitly reset to draft
before rechecking. A few live trials do not establish model accuracy, and
unavailability, refusal or a spending-limit error is not a pass.

## Build

From the repo root:

```sh
python3 build.py
```

This reads mapped Markdown plus the SQLite check records, and writes
`public/index.html`, `public/articles/<filename-stem>.html`, and
`public/feed.xml`, creating `public/` if needed. Only `status: published`
articles with a matching successful digest and no pending write are rendered.
Malformed or changed files are skipped. The front page places the newest complete
article as the lead beside grouped secondary stories on wide screens, stacking
them in the same order on narrow screens. Secondary stories show their opening
sentence and can be expanded in place to read the rest and their sources without
JavaScript. On narrow screens a shortcut above the lead headline jumps to the
first secondary story. Each headline links to its individual page. Articles and
source lists are rendered with escaped text and validated links, one per mapped story,
newest valid source publication time first (story ID breaks ties). If none are
eligible, the page shows an empty state. The index includes every eligible
article; the feed includes the newest 30, and every eligible article has its
own page. It prints `wrote N published articles to …` and
exits 0 on success; database or output errors exit 1.
Only sources in the checked article contribute dates; newly grouped sources
affect ordering after the article is updated and checked.
The index and individual page both label that same timestamp “Source published”;
it is not necessarily the event date or this site's publication date. The RSS
`pubDate` uses the same source timestamp. When no checked source has a usable
publication time, both pages say it is unavailable and the feed omits `pubDate`.
An article's optional updated timestamp is labeled “Draft updated.”

`styles.css` is the shared source for the page design described in `DESIGN.md`.
The builder reads it before replacing output and embeds it in each HTML page, so
pages work when opened directly from disk as well as when hosted under a project
path. A missing or unreadable stylesheet fails the build without replacing output.

`--db` and `--out` override the default paths; `--site-url` sets the public
base URL used in RSS links (the default is `http://localhost:8000/`). Set it
to the real deployment URL, including any project path:

```sh
python3 build.py --db data/news.db --out public/index.html --site-url https://example.com/project/
```

The old `--data` and `--articles-dir` build options are removed; `data/stories.json` remains
an unused example. A build updates only local static output: deployments must
run check before build and redeploy, including when an article is held or
removed. The hosted workflow automates this deployment.

The builder stages output outside the site and keeps `.news-site-manifest.json`
to remove only its own stale article pages. An invalid manifest, unsafe symlink
or conflicting unmanaged page fails the build. Replacement of the index, feed
and pages is not atomic: do not deploy a failed or interrupted build; rerun it
successfully first. Interrupted `.news-build-*` staging directories beside the
site can contain article copies: protect them and remove them when no build is
running. Do not modify output or run concurrent builds during a build.

View the site by opening `public/index.html` in a browser, or serve it locally:

```sh
python3 -m http.server -d public
```

## Tests

```sh
python3 tests/run_suite.py
```

The runner discovers the same `test*.py` tests as `unittest discover -s tests`
and runs discovered files in separate processes. It uses at most two file
workers, limited further by available CPUs, affinity and Linux cgroup CPU
quota. The coordinator and subprocesses started by tests are additional
processes. It streams test progress with the file name and prints the total
actually run. Scenario stdout and stderr are suppressed on success; the complete
output through teardown and cleanup is labelled with the failed test or fixture.
Coordinator discovery output and output that bypasses the scenario buffers
(including inherited child-process output) are labelled separately. If a worker
ends without a result, its saved scenario output is shown. The runner exits nonzero on a test or discovery
failure, a crashed worker or missing tests.
The separate `tests/live_group_check.py` is a manual model-quality check, not
part of unittest discovery.

The collector, grouper and writer tests use local feed fixtures and temporary
databases and source files; they do not use external services. The grouper
tests also exercise the real CLI (including a local test server), model
request and response handling, readiness, update state and rollback with saved
responses; the writer exercises the CLI, a local fake model and recovery.
Checker tests cover passing and unsupported claims, missing links, quotation
and length boundaries, malformed results and holds with a fake model; build
tests cover checked digests, escaping and ordering. Update tests run the CLI
with saved RSS and Atom feeds and a local fake model, including a settled
second update, editor approval and evidence changes, capped creations and
rewrites, partial-failure withdrawal, unavailable counts and locking. No model
key is needed.

## Layout

- `newsroom.py` — pipeline CLI with `update`, `run`, `collect`, `group`, `write`, `check`, `held` and `source-snapshot`.
- `collector.py` — feed collection: load sources, fetch, parse RSS/Atom,
  clean links and write to SQLite.
- `grouper.py` — group SQLite items into stories and maintain their state.
- `model_client.py` — reusable client for the shared model settings.
- `page_fetch.py` — bounded public-page fetch and visible text extraction.
- `writer.py` — journaled article creation and updates.
- `fact_check.py` — source verification, holds and publication eligibility.
- `articles/` — generated Markdown articles.
- `sources.json` — the list of AI news feeds to collect.
- `build.py` — build script (load, validate, sort, render).
- `styles.css` and `DESIGN.md` — shared page styles and design decisions.
- `data/` — `stories.json` (unused example) and `news.db` (SQLite, generated).
- `public/` — generated index, article pages, RSS feed and build manifest.
- `tests/` — `unittest` tests for the collector, grouper, writer, checker and build, with
  saved feed fixtures in `tests/fixtures/`.
