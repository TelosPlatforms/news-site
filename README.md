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

Grouping uses the same model settings as the article writer. Configure all
three before every invocation:

```sh
export NEWS_MODEL_URL="https://your-model-host.example/v1"
export NEWS_MODEL_API_KEY="your-api-key"
export NEWS_MODEL="your-model-name"
python3 newsroom.py group
```

The URL is an OpenAI-compatible HTTP(S) base URL ending in `/v1`; requests go
to its `/chat/completions` endpoint. Redirects are not followed, to avoid
forwarding credentials. Protect the API key as a secret. Every run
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
members assigned earlier in the run. Feed titles and summaries are untrusted
JSON data, not instructions. Members are ordered by story ID then item ID and
sent in chunks of at most 16, with titles limited to 1,000 characters and
summaries to 1,500; the first matching chunk wins. These limits can hide useful
context, and models can still split or merge events. The number of model
requests can grow quadratically with recent feed volume. Archive size does not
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

The check sends the fixture's headlines and short summaries. Read the printed
stories: the Anthropic, Google, chip-export and Muses reports
should each form a group, and the two AI-agent stories should remain separate.
For a full-feed quality check, collect into a fresh database and group it with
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

Configure `NEWS_MODEL_URL`, `NEWS_MODEL_API_KEY` and `NEWS_MODEL` as above,
then run:

```sh
python3 newsroom.py write
python3 newsroom.py write --db data/news.db --articles-dir articles
```

Unlike `group`, `write` accepts any HTTP(S) API base URL (for example
`https://host/v1` or `https://host/custom`) or the full
`https://host/v1/chat/completions` endpoint. It appends `/chat/completions`
only to a base URL. Internationalized hostnames are sent in IDNA ASCII form.
URLs cannot include credentials, a query or a fragment.
Both commands use the shared client, which rejects redirects and bounds model
requests and responses. Missing settings exit 2 before accessing the database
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
body ends with a source list. The writer asks for 200–500 words when supported
but never padding: short and overlong results remain drafts for the checker to
hold. Creation and updates are both ineligible until checked. The writer asks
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
mapping paths, even if `--articles-dir` changes. `check` uses exactly the
writer's `NEWS_MODEL_URL`, `NEWS_MODEL_API_KEY` and `NEWS_MODEL` settings,
endpoint forms, bounded transport and refusal handling. An empty queue and an
unchanged checked publication do not call the model; `held` needs no model
settings. `check` prints published, held, unchanged and failed counts. It exits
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
as page fetches, with a 2 MiB limit per image. A separate request sends those
images and the draft and source text to the configured model for visual
inspection. The model must describe each image and classify it as decorative,
material or uncertain. It is instructed to hold charts, screenshots, diagrams,
documents, material text and any uncertain image; an incidental label already
supported by the text can be decorative. The configured model and endpoint
must support image inputs. Animated images are held because a model may see
only the first frame. Missing, invalid or unavailable image inspection
holds the article, as do unknown SVGs, tables, video, embeds, `<picture>`
sources, unsupported images, or more than four images.

The gate recognizes some exact, previously inspected TechCrunch and Ars
Technica inline UI glyphs, plus Ars's identifiable loading spinner. Ars section
badges are recognized by the `upper-deck` and `upper-deck__icon` context rather
than a list of glyph designs; SVGs labelled as charts or other data graphics
are not exempt. Other changed or unknown glyphs still require review. For those two publishers only, known
CDN resizing URL patterns are treated as variants of the inspected image; other
`srcset` alternatives are held. The image responses and their alternatives can
change independently of the page, and the model can misclassify a chart as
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
different draft, even if the source is the same. It supplies the extract
and notes to the model, which still
checks the article; a review does not authorize publication by itself. Repeat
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
missing or unclear connection without requiring a particular wording. An
unavailable or invalid second response holds the article; a focused pass is
still probabilistic, not a substitute for an editor. When a reviewed source is
used, a third, independent numerical audit compares the draft's numerical scope,
baselines and averages against the text and transcribed visual evidence; it too
can hold the draft or fail operationally. A separate editorial audit holds
redundant filler or generic background that does not advance the specific news,
while allowing distinct substantive facts, limits and context. When a measured
result is the news, it also checks that the opening gives the main result and its
source-provided baseline before explaining the mechanics. This too is a
probabilistic judgment and can need editorial correction. Successful checks
therefore use three model calls, or four with a reviewed source, plus one visual
inspection call per eligible image-bearing source. The checker also asks
the model to identify missing material comparisons, test inputs, constraints,
limitations or baselines that the sources provide. It accepts accurately
qualified results at the source's level of detail and must not invent specifics
or require details the sources do not give. It considers clear context without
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
news-first ordering, padding, or a mismatch between a chart and a claim; run `check` again and review any visual sources
and their claims in the specific draft.
Future prompt-only changes do not automatically recheck unchanged publications;
edit them or reset them to draft and recheck if review finds a missing condition.

The body, including the final Sources section but excluding front matter,
must contain 200–500 words inclusive. The count replaces ordinary Markdown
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
file and run `check` again; passing clears the reasons. A deleted held file that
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
from the displayed error message. If an editor decides a substantive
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

For a live evaluation, configure a real model and run collect, group, write and
check on a temporary database and article directory. Read the resulting article
and linked source pages, including limits and baselines; deliberately introduce
an unsupported claim into a draft and check that it is named. A few successful
trials do not establish model accuracy. Review no-padding and mobile rendering
by hand.

## Build

From the repo root:

```sh
python3 build.py
```

This reads mapped Markdown plus the SQLite check records, and writes
`public/index.html`, `public/articles/<filename-stem>.html`, and
`public/feed.xml`, creating `public/` if needed. Only `status: published`
articles with a matching successful digest and no pending write are rendered.
Malformed or changed files are skipped. The front page is a single stream of
complete articles, each headed by a link to its individual page. Articles and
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
removed. There is no automated update or deployment command yet.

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
processes. It prints each file's output and the total actually run, and exits
nonzero on a test or discovery failure, a crashed worker or missing tests.
The separate `tests/live_group_check.py` is a manual model-quality check, not
part of unittest discovery.

The collector, grouper and writer tests use local feed fixtures and temporary
databases and source files; they do not use external services. The grouper
tests also exercise the real CLI (including a local test server), model
request and response handling, readiness, update state and rollback with saved
responses; the writer exercises the CLI, a local fake model and recovery.
Checker tests cover passing and unsupported claims, missing links, quotation
and length boundaries, malformed results and holds with a fake model; build
tests cover checked digests, escaping and ordering. No model key is needed.

## Layout

- `newsroom.py` — pipeline CLI with `collect`, `group`, `write`, `check`, `held` and `source-snapshot`.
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
