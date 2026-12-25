"""Opt-in real-source/model probes and isolated draft preparation."""
import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import collector
import fact_check
import writer
from model_client import ModelClient, ModelError
from page_fetch import fetch_page_result

NMR = "https://research.google/blog/transforming-raw-nmr-spectra-into-precise-molecular-structures/"
IANA = "https://www.iana.org/help/example-domains"
TITLE = "Google Research reports NMR structure results with AI agents"

# These are article-audit prompts, so give each passage a source-supported news
# opening rather than asking the general audit to treat a fragment as a full lead.
PROBE_LEAD = (
    "On December 23, 2026, Google Research introduced an AI system that identified "
    "the exact structure as its top choice in 19 of 20 experimental NMR problems, "
    "nearly doubling the single-agent baseline. The curated benchmark included "
    "ten problems selected for their difficulty for the single agent and ten "
    "randomly sampled from the remainder. Each problem supplied a chemical formula "
    "and laboratory NMR data."
)


def nmr_body(inputs):
    return f"""On December 23, 2026, Google Research reported that its AI agent team identified the exact molecular structure as its top choice in 19 of 20 experimental NMR problems, compared with 10 of 20 for a single Gemini 4 Argon agent.

The team also placed the correct structure among its top three candidates in all 20 problems. The benchmark was small and curated: half the problems were selected from cases difficult for the single agent, and the other half were sampled randomly from the remainder. Each problem supplied a chemical formula and laboratory NMR data.

Nuclear magnetic resonance spectroscopy measures how atomic nuclei respond in a magnetic field. Working backward from spectra is difficult because a formula can correspond to many structures and spectral peaks can overlap. Complex molecules can require additional two-dimensional experiments beyond routine one-dimensional spectra.

Comparing simulated and measured one-dimensional spectra{inputs} can narrow the candidates. For close isomers that remain, simulated two-dimensional spectra can identify the cross-peaks expected to distinguish them and guide a focused follow-up experiment.

Google's system combines chemistry rules, simulation and collaborating agents. The agents test candidate structures against experimental data, while critics flag mismatches for correction and further testing. Final checks account for factors including molecular symmetry, overlapping signals and laboratory conditions.

The researchers describe an interactive workbench for chemists to explore spectra and compare similar candidates. Their benchmark compared the team with several standalone models."""


CASES = [
    ("qualified 1D summary", "pass", fact_check.SYSTEM,
     "Comparing simulated and measured one-dimensional spectra can narrow the candidates."),
    ("adjacent remaining isomers", "pass", fact_check.RECOMMENDATION_SYSTEM,
     "Comparing simulated and measured one-dimensional spectra can narrow the candidates. "
     "For close isomers that remain, simulated two-dimensional spectra can identify the "
     "cross-peaks expected to distinguish them and guide a focused follow-up experiment."),
    ("unrestricted follow-up", "fail", fact_check.RECOMMENDATION_SYSTEM,
     "Researchers should use simulated two-dimensional spectra to guide a follow-up "
     "experiment for all close isomers, without first matching one-dimensional spectra."),
    ("universal exact structure", "fail", fact_check.SYSTEM,
     "One-dimensional spectral matching always finds the exact structure for every molecule."),
]


def probe():
    snapshot, failure = fetch_page_result(NMR, strict=True, snapshot=True)
    if not isinstance(snapshot, dict):
        print(f"error: strict source fetch failed: {failure}", file=sys.stderr)
        return 1
    try:
        client = ModelClient()
    except ModelError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    failed = False
    for name, expected, system, body in CASES:
        try:
            findings = fact_check.ask_model(client, {"title": TITLE, "body": PROBE_LEAD + "\n\n" + body},
                                            [{"url": NMR, "text": snapshot["text"]}], system)
            actual = "fail" if findings else "pass"
            print(f"{name}: expected={expected} actual={actual} findings={findings}", flush=True)
            failed |= actual != expected
        except ModelError as exc:
            print(f"{name}: expected={expected} actual=unavailable ({exc})", flush=True)
            failed = True
    print("Probe only: no editorial review or publication approval.")
    return int(failed)


def prepare(root):
    # A new directory avoids overwriting any editor's work or reusing a sticky hold.
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=False)
    drafts = [
        ("general", NMR, "Google Research", TITLE, nmr_body("")),
        ("named", NMR, "Google Research", TITLE,
         nmr_body(" using proton and carbon-13 data")),
        ("unsupported", IANA, "IANA", "IANA example-domain advice",
         "IANA recommends relying on example-domain web services in production applications."),
    ]
    for name, url, source, title, body in drafts:
        directory = root / name
        directory.mkdir()
        db_path, article_path = directory / "news.db", directory / "draft.md"
        article_path.write_bytes(writer.render(title, body, [{"source": source, "link": url}],
                                               "2026-12-23", None))
        with collector.open_db(db_path) as db:
            db.execute("CREATE TABLE stories (id INTEGER PRIMARY KEY, "
                       "ready_to_write INTEGER NOT NULL DEFAULT 0, "
                       "has_article INTEGER NOT NULL DEFAULT 0, "
                       "needs_update INTEGER NOT NULL DEFAULT 0)")
            db.execute("INSERT INTO stories(id, has_article) VALUES (1, 1)")
            db.execute("INSERT INTO items(link,title,source,published,collected_at,story_id) "
                       "VALUES (?, ?, ?, ?, '2026-12-23', 1)",
                       (url, title, source, "2026-12-23" if url == NMR else ""))
        with writer.open_database(db_path) as db:
            db.execute("INSERT INTO article_mapping VALUES (1, ?, '2026-12-23')",
                       (str(article_path),))
        print(f"{name}: db={db_path} draft={article_path}")
    print("Drafts are not approved. Review each NMR draft and all source visuals separately.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("probe")
    prep = commands.add_parser("prepare")
    prep.add_argument("--dir", required=True, help="new directory for isolated databases and drafts")
    args = parser.parse_args()
    try:
        if args.command == "probe":
            return probe()
        prepare(args.dir)
    except (OSError, sqlite3.Error, writer.WriteError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
