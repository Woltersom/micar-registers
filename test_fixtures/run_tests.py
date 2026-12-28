#!/usr/bin/env python3
"""
Local test harness for scraper/fetch_esma.py — validates the parsing/grouping/diff
logic against real ESMA CSV excerpts, without making any network calls.

Runs in CI (.github/workflows/tests.yml) and locally:

    python test_fixtures/run_tests.py

Writes the fixture data after the first runs to $SITE_TEST_DATA (default: a
temp dir) so the jsdom front-end tests (test_site.mjs) can render it.
"""
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scraper"))
FIXTURES = Path(__file__).resolve().parent

import fetch_esma as fe  # noqa: E402

# IMPORTANT: redirect the module's data dirs to a throwaway tmp location so this
# test run never touches the real repo's data/ folder (which should stay pristine
# until the first real GitHub Actions run).
_TMP = Path(tempfile.mkdtemp(prefix="esma-tracker-test-"))
fe.DATA_DIR = _TMP / "data"
fe.HISTORY_DIR = fe.DATA_DIR / "history"

FILES = {
    "OTHER": FIXTURES / "OTHER_sample.csv",
    "ARTZZ": FIXTURES / "ARTZZ_sample.csv",
    "EMTWP": FIXTURES / "EMTWP_sample.csv",
    "CASPS": FIXTURES / "CASPS_sample.csv",
    "NCASP": FIXTURES / "NCASP_sample.csv",
}


def fake_fetcher(register_code: str):
    text = FILES[register_code].read_text(encoding="utf-8")
    return fe.parse_csv_text(text)


# A minimal AFM register export (the rows after the "Entity name" header -
# see fetch_afm_rows()). The fictional "Voorbeeld Crypto B.V." is AFM-only (not in the ESMA CASPS
# fixture), so it gets merged into casps.json with source "afm".
AFM_ROWS = [
    (
        "Voorbeeld Crypto B.V.", "99999999", "Authorisation (art. 63 MiCAR)", "The Netherlands",
        None, None, None,
        "(c) exchange of crypto-assets for funds;\n(d) exchange of crypto-assets for other crypto-assets;\n"
        "(j) providing transfer services for crypto-assets on behalf of clients",
        "Voorbeeld Crypto", "724500EXAMPLECASP001", "Voorbeeldstraat 1, Utrecht",
        "https://example.com", "Outgoing to: BE, DE, FR", None,
    ),
]


def fake_afm_fetcher():
    return list(AFM_ROWS)


def failing_afm_fetcher():
    raise ConnectionError("AFM unreachable (simulated)")


def no_gleif(name, country):
    return None


def run_scrape(fetcher, afm_fetcher=fake_afm_fetcher):
    return fe.run(fetcher=fetcher, afm_fetcher=afm_fetcher, gleif_lookup=no_gleif)


def reset_data_dir():
    if fe.DATA_DIR.exists():
        shutil.rmtree(fe.DATA_DIR)


def load(register):
    with (fe.DATA_DIR / f"{register}.json").open(encoding="utf-8") as f:
        return json.load(f)["records"]


def find(records, name):
    matches = [r for r in records if r.get("name") == name]
    assert len(matches) == 1, f"expected exactly one record named {name!r}, found {len(matches)}"
    return matches[0]


def check(label, condition):
    status = "OK  " if condition else "FAIL"
    print(f"[{status}] {label}")
    if not condition:
        global failures
        failures += 1


def read_output_block(github_output_path: Path, name: str) -> list[str]:
    text = github_output_path.read_text(encoding="utf-8")
    block = text.split(f"{name}<<EOF\n", 1)[1].split("\nEOF\n", 1)[0]
    return block.split("\n")


def read_change_summary(github_output_path: Path) -> list[str]:
    """Parses the change_summary<<EOF ... EOF heredoc block run() writes to
    $GITHUB_OUTPUT (the same format GitHub Actions itself expects) back into
    a plain list of lines, so tests can assert on the actual Slack summary
    ordering rather than just re-deriving it from all_changes directly."""
    text = github_output_path.read_text(encoding="utf-8")
    block = text.split("change_summary<<EOF\n", 1)[1].split("\nEOF\n", 1)[0]
    return block.split("\n")


failures = 0

print("=== Run 1: first scrape (empty data dir) ===")
reset_data_dir()
github_output_1 = _TMP / "github_output_run1.txt"
os.environ["GITHUB_OUTPUT"] = str(github_output_1)
rc = run_scrape(fake_fetcher)
check("exit code 0", rc == 0)

casps = load("casps")
emt = load("emt")
whitepapers = load("whitepapers")
ncasp = load("non_compliant")
art = load("art")

bitpanda = find(casps, "Bitpanda GmbH")
check("Bitpanda GmbH: pipe-joined single-row services split into 3 items", len(bitpanda["services"]) == 3)
check("Bitpanda GmbH: each split service is a clean single label (no stray '|')", all("|" not in s["service"] for s in bitpanda["services"]))
check("Bitpanda GmbH status active (no end date)", bitpanda["status"] == "active")

trade_republic = find(casps, "Trade Republic Bank GmbH")
check("Trade Republic Bank grouped to 4 services", len(trade_republic["services"]) == 4)

stratos = find(casps, "Stratos Europe Ltd")
check("Stratos Europe Ltd status withdrawn (has end date)", stratos["status"] == "withdrawn")

check("CASPs: 6 unique ESMA entities from 11 sample rows", len([c for c in casps if c["source"] == "esma"]) == 6)
example_afm = find(casps, "Voorbeeld Crypto B.V.")
check("AFM-only Voorbeeld Crypto merged into CASPs with source 'afm'", example_afm["source"] == "afm")
check("AFM services rewritten to ESMA's 'x. desc' shape", [s_["service"][:2] for s_ in example_afm["services"]] == ["c.", "d.", "j."])

allunity = find(emt, "AllUnity GmbH")
check("AllUnity GmbH grouped to 3 whitepapers", len(allunity["whitepapers"]) == 3)

circle = find(emt, "Circle Internet Financial Europe SAS")
check("Circle grouped to 2 whitepapers", len(circle["whitepapers"]) == 2)

quantoz = find(emt, "Quantoz Payments B.V")
check("Quantoz grouped to 3 whitepapers", len(quantoz["whitepapers"]) == 3)

check("ART register empty (0 issuers, matches real state)", len(art) == 0)

crm = find(whitepapers, "Crypto Risk Metrics GmbH")
check("Crypto Risk Metrics GmbH grouped to 5 whitepapers", len(crm["whitepapers"]) == 5)

biogena = find(whitepapers, "Biogena GmbH & Co KG")
check("Biogena whitepaper carries linked CASP name", biogena["whitepapers"][0]["casp_name"] == "Tangany GmbH")

check("NCASP: exact duplicate row (DFG789) deduped", len(ncasp) == 5)
dobibo_entries = [r for r in ncasp if r["name"] == "Dobibo"]
check("NCASP: two distinct Dobibo incidents kept (different decision dates)", len(dobibo_entries) == 2)

meta = json.loads((fe.DATA_DIR / "meta.json").read_text(encoding="utf-8"))
check("meta.json has record_counts for all 5 registers", set(meta["record_counts"]) == set(fe.SOURCES))

changelog = json.loads((fe.DATA_DIR / "history" / "changelog.json").read_text(encoding="utf-8"))
total_records = len(casps) + len(emt) + len(art) + len(whitepapers) + len(ncasp)
added = [c for c in changelog if c["type"] == "added"]
check(f"changelog: {total_records} 'added' entries on first run", len(added) == total_records)

# Slack summary: per-register counts, CASPs first, then EMT, Whitepapers,
# Non-compliant (ART has 0 records in the fixture, so no ART line).
summary_1 = read_change_summary(github_output_1)
check("Slack summary run 1: one count line per register with activity, in priority order",
      summary_1 == ["🆕 7 nieuwe CASPs", "🆕 7 nieuwe EMT-uitgevers", "🆕 5 nieuwe whitepapers",
                    "🆕 5 nieuwe non-compliant entiteiten"])
check("No error summary when every source worked", read_output_block(github_output_1, "error_summary") == [""])

print("\n=== Run 2: identical data again (should report zero changes) ===")
rc = run_scrape(fake_fetcher)
check("exit code 0", rc == 0)
changelog2 = json.loads((fe.DATA_DIR / "history" / "changelog.json").read_text(encoding="utf-8"))
check("changelog unchanged after identical re-run", len(changelog2) == len(changelog))

# Snapshot for the jsdom front-end tests (test_site.mjs), which expect the
# fixture state as it is after the first runs.
SITE_TEST_DATA = Path(os.environ.get("SITE_TEST_DATA") or (_TMP / "site_test_data"))
if SITE_TEST_DATA.exists():
    shutil.rmtree(SITE_TEST_DATA)
shutil.copytree(fe.DATA_DIR, SITE_TEST_DATA / "data")
print(f"[info] fixture data for test_site.mjs written to {SITE_TEST_DATA}")

print("\n=== Run 3: mutate one CASP (new service added) + remove one CASP row + add a brand-new CASP ===")
casps_text = FILES["CASPS"].read_text(encoding="utf-8")
# Give Bitpanda a 4th service line (a change), drop the Cryptonow GmbH row
# entirely (a removal), and add a brand-new CASP (an addition) - all three
# change types within the same register in the same run, so this run also
# tests that a new CASP floats above the *other* CASP changes, not just
# above other registers (which have zero changes this run either way).
mutated = casps_text + (
    'Austrian Financial Market Authority (FMA),AT,Bitpanda GmbH,5493007WZ7IFULIL8G21,AT,Bitpanda,'
    '"Stella-Klein-Löw-Weg 17, 1020 Vienna, Austria",https://www.bitpanda.com,,09/04/2025,,'
    'j. providing transfer services for crypto-assets on behalf of clients,AT|BE|BG,,18/06/2026,\n'
    'Netherlands Authority for the Financial Markets (AFM),NL,NewCryptoCasp B.V.,724500ABCDEFGH12345,NL,NewCryptoCasp,'
    '"Meent 106, 3011 JS Rotterdam",https://newcryptocasp.example,,01/07/2026,,'
    'a. providing custody and administration of crypto-assets on behalf of clients,NL,,01/07/2026,\n'
)
mutated = "\n".join(line for line in mutated.splitlines() if "Cryptonow GmbH" not in line)
mutated_path = FIXTURES / "_CASPS_mutated.csv"
mutated_path.write_text(mutated, encoding="utf-8")


def fake_fetcher_mutated(register_code: str):
    if register_code == "CASPS":
        return fe.parse_csv_text(mutated_path.read_text(encoding="utf-8"))
    return fake_fetcher(register_code)


github_output_3 = _TMP / "github_output_run3.txt"
os.environ["GITHUB_OUTPUT"] = str(github_output_3)
rc = run_scrape(fake_fetcher_mutated)
check("exit code 0", rc == 0)
changelog3 = json.loads((fe.DATA_DIR / "history" / "changelog.json").read_text(encoding="utf-8"))
new_entries = changelog3[len(changelog2):]
change_types = {(c["type"], c["name"]) for c in new_entries}
check("diff detected Bitpanda GmbH as 'changed'", ("changed", "Bitpanda GmbH") in change_types)
check("diff detected Cryptonow GmbH as 'removed'", ("removed", "Cryptonow GmbH") in change_types)
check("diff detected NewCryptoCasp B.V. as 'added'", ("added", "NewCryptoCasp B.V.") in change_types)
check("exactly 3 changes detected in run 3", len(new_entries) == 3)

# The "removed" entry has no record left in data/casps.json to look its
# registration date up from afterwards - it must be snapshotted into the
# changelog entry itself at the moment of removal (see REGISTRATION_DATE_FIELD
# / registered_on in fetch_esma.py, and openRemovedDetail() in app.js which
# displays it). Cryptonow's ac_authorisationNotificationDate in the CSV
# fixture is 15/10/2025.
cryptonow_entry = next(c for c in new_entries if c["type"] == "removed" and c["name"] == "Cryptonow GmbH")
check("removed Cryptonow GmbH entry captured its registered_on date", cryptonow_entry.get("registered_on") == "15/10/2025")

# describe_service_changes() stores a language-neutral {kind, code} dict (the
# site renders it in the visitor's language), not a pre-baked Dutch string.
bitpanda_entry = next(c for c in new_entries if c["type"] == "changed" and c["name"] == "Bitpanda GmbH")
check("Bitpanda's service-added change is stored as a structured dict, not a pre-baked Dutch string",
      {"kind": "service_added", "code": "j"} in bitpanda_entry.get("detail", []))

summary_3 = read_change_summary(github_output_3)
check("Slack summary run 3: one line per change type within CASPs (added, changed, removed)",
      summary_3 == ["🆕 1 nieuwe CASP", "✏️ 1 gewijzigde CASP", "❌ 1 verwijderde CASP"])

print("\n=== field_changed: list/dict-valued field diffs (e.g. a register's own 'whitepapers' list changing shape) ===")

old_rec = {"id": "x1", "name": "Test EMT BV", "whitepapers": [{"url": "https://a"}], "status": "active"}
new_rec = {"id": "x1", "name": "Test EMT BV", "whitepapers": [{"url": "https://a"}, {"url": "https://b"}], "status": "active"}
field_changed_detail = fe.describe_record_change(old_rec, new_rec)
check("describe_record_change() marks a list-valued field diff as a structured {kind: field_changed} dict, not a pre-baked Dutch string",
      {"kind": "field_changed", "field": "whitepapers"} in field_changed_detail)

print("\n=== no_meaningful_change: a record flagged 'changed' with nothing worth describing ===")

# Reproduces a real case (TRIA BRIDGE LIMITED, 2026-09-07): ESMA's own export
# briefly carried duplicate service rows for the same codes - one stale row
# scoped to just the home country, one current row already covering the full
# EU/EEA passport list - and then deduplicated them, dropping the stale rows.
# _index_services_by_code() merges duplicate rows for the same code into one
# countries set regardless, so the *effective* code -> countries mapping
# (and thus describe_service_changes()'s output) is identical before and
# after, even though old.get("services") != new.get("services") as raw lists
# (different item count) - which is exactly what makes diff_records() call
# describe_record_change() in the first place. Every other field is
# identical too, so without a fallback this would return [] entirely.
dedup_old_services = [
    {"service": "a. providing custody and administration of crypto-assets on behalf of clients",
     "countries": ["CY"], "comments": None, "last_update": "15/07/2026"},
    {"service": "a. providing custody and administration of crypto-assets on behalf of clients",
     "countries": ["AT", "CY", "DE"], "comments": None, "last_update": "31/07/2026"},
]
dedup_new_services = [
    {"service": "a. providing custody and administration of crypto-assets on behalf of clients",
     "countries": ["AT", "CY", "DE"], "comments": None, "last_update": "31/07/2026"},
]
dedup_old_rec = {"id": "y1", "name": "Test CASP Ltd", "services": dedup_old_services, "status": "active"}
dedup_new_rec = {"id": "y1", "name": "Test CASP Ltd", "services": dedup_new_services, "status": "active"}
check("Sanity check: the raw records are NOT equal (stale duplicate row dropped)",
      dedup_old_rec != dedup_new_rec)
no_meaningful_detail = fe.describe_record_change(dedup_old_rec, dedup_new_rec)
check("describe_record_change() never returns an empty list - falls back to a 'no_meaningful_change' marker",
      no_meaningful_detail == [{"kind": "no_meaningful_change"}])

print("\n=== clean_lei(): normalising malformed LEI values so identity/matching is stable across runs ===")

check("A clean 20-char LEI passes through unchanged (just uppercased)",
      fe.clean_lei("89450036uw3id72t1m84") == "89450036UW3ID72T1M84")
check("A trailing period (real-world 'Ramp Swaps (Ireland) Limited' case) is stripped and the LEI validates",
      fe.clean_lei("89450036UW3ID72T1M84.") == "89450036UW3ID72T1M84")
check("Surrounding whitespace is stripped",
      fe.clean_lei("  89450036UW3ID72T1M84  ") == "89450036UW3ID72T1M84")
check("A 19-char truncated LEI (real-world 'WEB3 Technology B.V.' case) is invalid, not silently kept",
      fe.clean_lei("724500YJVIN0Q94ZZG5") is None)
check("A 21-char LEI (too long) is also invalid",
      fe.clean_lei("89450036UW3ID72T1M845") is None)
check("Empty/None input returns None", fe.clean_lei(None) is None and fe.clean_lei("") is None)

print("\n=== clean_commercial_name(): ESMA's pipe-joined trade-name cells ===")

# Real-world production example: ESMA's ae_commercial_name cell for the
# entity trading as Banxa was "EU Internet Ventures |EUIV|BNXA" (note the
# stray leading space before the first pipe too) - shown verbatim as the
# site's "Handelsnaam" value instead of a clean, readable list of aliases.
check("A pipe-joined multi-alias cell is cleaned into a comma-separated list",
      fe.clean_commercial_name("EU Internet Ventures |EUIV|BNXA") == "EU Internet Ventures, EUIV, BNXA")
check("A single, ordinary commercial name (the common case) passes through unchanged",
      fe.clean_commercial_name("Bitpanda") == "Bitpanda")
check("Empty/None input returns None", fe.clean_commercial_name(None) is None and fe.clean_commercial_name("") is None)

print("\n=== merge_esma_and_afm_casps(): a malformed LEI must not split one real CASP into two rows ===")

# Reproduces the exact production bug: ESMA's own export and AFM's register
# disagree on the LEI's exact formatting for the same real entity (a stray
# trailing period on ESMA's side here) - before clean_lei(), _casps_match_key()
# compared these two strings as different LEIs, so the AFM row wasn't
# recognised as "already covered by ESMA" and was added as a spurious
# duplicate second row with a different competent authority.
esma_ramp_swaps = {
    "id": "esma-id-1", "name": "Ramp Swaps (Ireland) Limited", "lei": "89450036UW3ID72T1M84.",
    "competent_authority": "Central Bank of Ireland (CBI)", "home_member_state": "IE",
    "services": [], "status": "active",
}
afm_ramp_swaps = {
    "id": "afm-id-1", "name": "Ramp Swaps (Ireland) Limited", "lei": "89450036UW3ID72T1M84",
    "home_member_state": "NL", "services": [], "status": "active",
    "commercial_name": None, "address": None, "website": None, "platform_website": None,
    "authorisation_date": None, "withdrawal_date": None, "authorisation_number": None,
    "authorisation_type": None, "suspension_periods": None, "eu_passport_direction": None,
    "eu_passport_countries": [], "eu_passport_raw": None, "equivalent_services": None,
}
merged = fe.merge_esma_and_afm_casps([esma_ramp_swaps], [afm_ramp_swaps], {})
check("A malformed-vs-clean LEI for the same entity merges into exactly 1 row, not 2",
      len(merged) == 1)
check("...and the surviving row is ESMA's own (source: esma), not a duplicate AFM stand-in",
      merged[0]["source"] == "esma" and merged[0]["id"] == "esma-id-1")

# A genuinely truncated LEI on one side (WEB3 Technology-style: 19 chars, not
# a valid LEI at all) can't be "cleaned" back into the real one - clean_lei()
# correctly refuses to guess the missing character and returns None instead,
# so this must fall back to the normalised-name match instead of staying
# unmatched.
esma_web3 = {
    "id": "esma-id-2", "name": "WEB3 Technology B.V.", "lei": "724500YJVIN0Q94ZZG5",  # 19 chars - invalid
    "competent_authority": "Some Other Authority", "home_member_state": "DE",
    "services": [], "status": "active",
}
afm_web3 = {
    "id": "afm-id-2", "name": "WEB3 Technology B.V.", "lei": "724500YJVIN0Q94ZZG58",  # valid 20 chars
    "home_member_state": "NL", "services": [], "status": "active",
    "commercial_name": None, "address": None, "website": None, "platform_website": None,
    "authorisation_date": None, "withdrawal_date": None, "authorisation_number": None,
    "authorisation_type": None, "suspension_periods": None, "eu_passport_direction": None,
    "eu_passport_countries": [], "eu_passport_raw": None, "equivalent_services": None,
}
merged_web3 = fe.merge_esma_and_afm_casps([esma_web3], [afm_web3], {})
check("An invalid (truncated) LEI on one side still merges via the normalised-name fallback, not 2 rows",
      len(merged_web3) == 1)

# id continuity: a record previously tracked (e.g. matched by LEI last run)
# must keep the SAME id even if this run's LEI briefly comes through
# malformed/invalid - _casps_match_keys() always includes a name key
# alongside the LEI key, so previous_by_key still finds it via name even
# though the LEI key alone wouldn't match this run's (invalid) LEI.
previous_tracked = {
    "stable-id-1": {"id": "stable-id-1", "name": "Flaky LEI Co", "lei": "89450036UW3ID72T1M84"},
}
esma_now_bad_lei = [{
    "id": "freshly-computed-id", "name": "Flaky LEI Co", "lei": "89450036UW3ID72T1M8",  # 19 chars - invalid this run
    "competent_authority": "Some Authority", "home_member_state": "DE", "services": [], "status": "active",
}]
# No AFM reading this run either, so there's nothing valid on either side -
# stub gleif_lookup to a no-op (returns None) so this test never makes a real
# network call; id continuity here comes entirely from the name-key fallback
# in previous_by_key, not from whatever the LEI resolves to.
merged_continuity = fe.merge_esma_and_afm_casps(esma_now_bad_lei, [], previous_tracked, gleif_lookup=lambda name, country: None)
check("A record whose LEI is temporarily invalid keeps its previously-tracked id via the name fallback",
      merged_continuity[0]["id"] == "stable-id-1")

print("\n=== _reconcile_lei() / merge_esma_and_afm_casps(gleif_lookup=...): GLEIF-backed LEI reconciliation ===")

# The exact production bug that motivated this feature: ESMA's own export had
# a malformed LEI (one stray extra "0") for EU Internet Ventures B.V., while
# AFM's own register had the correct, valid one for the same entity - before
# this feature, ESMA's (invalid) reading always won once ESMA had its own row
# at all, so the record showed "unknown" even though a usable LEI was sitting
# right there in AFM's data.
esma_bad_afm_good = {
    "id": "esma-id-3", "name": "EU Internet Ventures B.V.", "lei": None,
    "_raw_lei": "69940000HAL9ODW3IMO22",  # 21 chars - invalid
    "competent_authority": "AFM", "home_member_state": "NL", "head_office_country": "NL",
    "services": [], "status": "active",
}
afm_good = {
    "id": "afm-id-3", "name": "EU Internet Ventures B.V.", "lei": "6994000HAL9ODW3IMO22",
    "_raw_lei": "6994000HAL9ODW3IMO22",  # 20 chars - valid
    "home_member_state": "NL", "services": [], "status": "active",
    "commercial_name": None, "address": None, "website": None, "platform_website": None,
    "authorisation_date": None, "withdrawal_date": None, "authorisation_number": None,
    "authorisation_type": None, "suspension_periods": None, "eu_passport_direction": None,
    "eu_passport_countries": [], "eu_passport_raw": None, "equivalent_services": None,
}
merged_lei_fix = fe.merge_esma_and_afm_casps(
    [esma_bad_afm_good], [afm_good], {}, gleif_lookup=lambda name, country: (_ for _ in ()).throw(AssertionError("should not need GLEIF - AFM side already valid"))
)
check("ESMA invalid + AFM valid: the merged record uses AFM's valid LEI instead of showing 'unknown'",
      merged_lei_fix[0]["lei"] == "6994000HAL9ODW3IMO22")
check("The merged record's internal '_raw_lei' scratch field never leaks into the final record",
      "_raw_lei" not in merged_lei_fix[0])

# Mirror case: ESMA's side is fine, AFM's is the malformed one - ESMA should
# win without needing GLEIF either.
esma_good = {
    "id": "esma-id-4", "name": "Mirror Case B.V.", "lei": "5493001KJTIIGC8Y1R12",
    "_raw_lei": "5493001KJTIIGC8Y1R12", "competent_authority": "AFM", "home_member_state": "NL",
    "head_office_country": "NL", "services": [], "status": "active",
}
afm_bad = {
    "id": "afm-id-4", "name": "Mirror Case B.V.", "lei": None,
    "_raw_lei": "5493001KJTIIGC8Y1R12X",  # 21 chars - invalid
    "home_member_state": "NL", "services": [], "status": "active",
    "commercial_name": None, "address": None, "website": None, "platform_website": None,
    "authorisation_date": None, "withdrawal_date": None, "authorisation_number": None,
    "authorisation_type": None, "suspension_periods": None, "eu_passport_direction": None,
    "eu_passport_countries": [], "eu_passport_raw": None, "equivalent_services": None,
}
merged_mirror = fe.merge_esma_and_afm_casps(
    [esma_good], [afm_bad], {}, gleif_lookup=lambda name, country: (_ for _ in ()).throw(AssertionError("should not need GLEIF - ESMA side already valid"))
)
check("ESMA valid + AFM invalid: the merged record keeps ESMA's valid LEI",
      merged_mirror[0]["lei"] == "5493001KJTIIGC8Y1R12")

# Both sides malformed - only GLEIF (by legal name) can resolve this one.
esma_both_bad = {
    "id": "esma-id-5", "name": "Both Sides Broken Ltd", "lei": None,
    "_raw_lei": "5299000WZ7IFULIL8G2",  # 19 chars - invalid
    "competent_authority": "AFM", "home_member_state": "NL", "head_office_country": "NL",
    "services": [], "status": "active",
}
afm_both_bad = {
    "id": "afm-id-5", "name": "Both Sides Broken Ltd", "lei": None,
    "_raw_lei": "5299000WZ7IFULIL8G2..",  # trailing junk, still invalid after cleaning (22 chars)
    "home_member_state": "NL", "services": [], "status": "active",
    "commercial_name": None, "address": None, "website": None, "platform_website": None,
    "authorisation_date": None, "withdrawal_date": None, "authorisation_number": None,
    "authorisation_type": None, "suspension_periods": None, "eu_passport_direction": None,
    "eu_passport_countries": [], "eu_passport_raw": None, "equivalent_services": None,
}
gleif_calls = []
def fake_gleif_found(name, country):
    gleif_calls.append((name, country))
    return "5299000WZ7IFULIL8G21"
merged_both_bad = fe.merge_esma_and_afm_casps([esma_both_bad], [afm_both_bad], {}, gleif_lookup=fake_gleif_found)
check("Both sides malformed: GLEIF is consulted by name and its result is used",
      merged_both_bad[0]["lei"] == "5299000WZ7IFULIL8G21" and gleif_calls == [("Both Sides Broken Ltd", "NL")])

merged_both_bad_no_match = fe.merge_esma_and_afm_casps([esma_both_bad], [afm_both_bad], {}, gleif_lookup=lambda name, country: None)
check("Both sides malformed and GLEIF has no confident match either: falls back to 'unknown' (None), not a guess",
      merged_both_bad_no_match[0]["lei"] is None)

# Both sides individually valid but genuinely disagree (rare) - GLEIF acts as
# tie-breaker; if it picks neither, the existing ESMA-first default applies.
esma_conflict = {
    "id": "esma-id-6", "name": "Conflicting LEI Co", "lei": "AAAAAAAAAAAAAAAAAAAA",
    "_raw_lei": "AAAAAAAAAAAAAAAAAAAA", "competent_authority": "AFM", "home_member_state": "NL",
    "head_office_country": "NL", "services": [], "status": "active",
}
afm_conflict = {
    "id": "afm-id-6", "name": "Conflicting LEI Co", "lei": "BBBBBBBBBBBBBBBBBBBB",
    "_raw_lei": "BBBBBBBBBBBBBBBBBBBB", "home_member_state": "NL", "services": [], "status": "active",
    "commercial_name": None, "address": None, "website": None, "platform_website": None,
    "authorisation_date": None, "withdrawal_date": None, "authorisation_number": None,
    "authorisation_type": None, "suspension_periods": None, "eu_passport_direction": None,
    "eu_passport_countries": [], "eu_passport_raw": None, "equivalent_services": None,
}
merged_conflict_gleif_picks_afm = fe.merge_esma_and_afm_casps(
    [esma_conflict], [afm_conflict], {}, gleif_lookup=lambda name, country: "BBBBBBBBBBBBBBBBBBBB"
)
check("Both valid but disagree: GLEIF's pick (matching AFM's side here) wins as tie-breaker",
      merged_conflict_gleif_picks_afm[0]["lei"] == "BBBBBBBBBBBBBBBBBBBB")

merged_conflict_gleif_undecided = fe.merge_esma_and_afm_casps(
    [esma_conflict], [afm_conflict], {}, gleif_lookup=lambda name, country: None
)
check("Both valid but disagree: if GLEIF can't confirm either, falls back to ESMA's value (unchanged default behaviour)",
      merged_conflict_gleif_undecided[0]["lei"] == "AAAAAAAAAAAAAAAAAAAA")

print("\n=== Safety guards: broken downloads must never wipe a register ===")

# Fresh, known state: runs 1-2 data again.
reset_data_dir()
os.environ["GITHUB_OUTPUT"] = str(_TMP / "github_output_guard0.txt")
run_scrape(fake_fetcher)
baseline_changelog = json.loads((fe.DATA_DIR / "history" / "changelog.json").read_text(encoding="utf-8"))
baseline_casps = load("casps")

# 1) The WAF/proxy returns an HTML page with HTTP 200 instead of the CSV.
html_page = "<!DOCTYPE html>\n<html><head><title>Access denied</title></head><body>Blocked</body></html>\n"


def fetcher_html_for_casps(register_code):
    if register_code == "CASPS":
        return fe.parse_csv_text(html_page)
    return fake_fetcher(register_code)


github_output_guard1 = _TMP / "github_output_guard1.txt"
os.environ["GITHUB_OUTPUT"] = str(github_output_guard1)
rc = run_scrape(fetcher_html_for_casps)
check("HTML error page instead of CSV: run still exits 0 (other registers fine)", rc == 0)
check("HTML error page: casps.json is left untouched", load("casps") == baseline_casps)
changelog_g1 = json.loads((fe.DATA_DIR / "history" / "changelog.json").read_text(encoding="utf-8"))
check("HTML error page: no 'removed' entries written to the changelog", len(changelog_g1) == len(baseline_changelog))
meta_g1 = json.loads((fe.DATA_DIR / "meta.json").read_text(encoding="utf-8"))
check("HTML error page: the error is recorded in meta.json", "casps" in meta_g1.get("last_errors", {}))
check("HTML error page: meta.json keeps the last known CASPs count", meta_g1["record_counts"].get("casps") == len(baseline_casps))
check("HTML error page: register_status marks casps as failed but keeps its last success time",
      meta_g1["register_status"]["casps"]["error"] and meta_g1["register_status"]["casps"].get("last_success"))
error_lines_g1 = read_output_block(github_output_guard1, "error_summary")
check("HTML error page: a Slack error line is produced for the new failure",
      len(error_lines_g1) == 1 and error_lines_g1[0].startswith("⚠️ CASPs niet bijgewerkt"))

# 2) The same failure again the next day: no second alert.
github_output_guard2 = _TMP / "github_output_guard2.txt"
os.environ["GITHUB_OUTPUT"] = str(github_output_guard2)
run_scrape(fetcher_html_for_casps)
check("Same failure on the next run: no repeated Slack error line", read_output_block(github_output_guard2, "error_summary") == [""])

# 3) Recovery: one "weer bijgewerkt" line, error cleared.
github_output_guard3 = _TMP / "github_output_guard3.txt"
os.environ["GITHUB_OUTPUT"] = str(github_output_guard3)
run_scrape(fake_fetcher)
check("Recovery: a single Slack line says CASPs is updated again",
      read_output_block(github_output_guard3, "error_summary") == ["✅ CASPs weer bijgewerkt"])
meta_g3 = json.loads((fe.DATA_DIR / "meta.json").read_text(encoding="utf-8"))
check("Recovery: last_errors is cleared from meta.json", "last_errors" not in meta_g3)

# 4) A register that suddenly shrinks by more than half is rejected...
big_previous = {"records": [{"id": f"id{i}", "name": f"Entity {i}"} for i in range(40)]}
(fe.DATA_DIR / "non_compliant.json").write_text(json.dumps(big_previous), encoding="utf-8")
os.environ["GITHUB_OUTPUT"] = str(_TMP / "github_output_guard4.txt")
run_scrape(fake_fetcher)
check("Large drop (40 -> 5 records): non_compliant.json is left untouched",
      len(load("non_compliant")) == 40)
meta_g4 = json.loads((fe.DATA_DIR / "meta.json").read_text(encoding="utf-8"))
check("Large drop: the error explains how to accept a real drop",
      "ALLOW_LARGE_DROP" in meta_g4.get("last_errors", {}).get("non_compliant", ""))

# ...unless explicitly allowed.
os.environ["ALLOW_LARGE_DROP"] = "1"
run_scrape(fake_fetcher)
del os.environ["ALLOW_LARGE_DROP"]
check("ALLOW_LARGE_DROP=1: the genuine drop is accepted", len(load("non_compliant")) == 5)

check("validate_register_rows() accepts an empty register (ART is genuinely empty)",
      fe.validate_register_rows("art", []) is None)
check("validate_record_count() ignores small registers", fe.validate_record_count("art", 4, 0) is None)

# 5) AFM unreachable: AFM-only CASPs are carried over, not reported as removed.
reset_data_dir()
os.environ["GITHUB_OUTPUT"] = str(_TMP / "github_output_afm0.txt")
run_scrape(fake_fetcher)
changelog_afm0 = json.loads((fe.DATA_DIR / "history" / "changelog.json").read_text(encoding="utf-8"))
github_output_afm1 = _TMP / "github_output_afm1.txt"
os.environ["GITHUB_OUTPUT"] = str(github_output_afm1)
rc = run_scrape(fake_fetcher, afm_fetcher=failing_afm_fetcher)
check("AFM unreachable: run exits 0", rc == 0)
casps_afm1 = load("casps")
check("AFM unreachable: the AFM-only Voorbeeld Crypto record is kept in casps.json",
      any(r["name"] == "Voorbeeld Crypto B.V." and r["source"] == "afm" for r in casps_afm1))
changelog_afm1 = json.loads((fe.DATA_DIR / "history" / "changelog.json").read_text(encoding="utf-8"))
check("AFM unreachable: no changelog entries at all (nothing really changed)", len(changelog_afm1) == len(changelog_afm0))
check("AFM unreachable: a Slack error line names the AFM register",
      read_output_block(github_output_afm1, "error_summary") ==
      ["⚠️ AFM-cryptoregister niet bijgewerkt: AFM unreachable (simulated)"])

# AFM returns an empty export: same treatment.
run_scrape(fake_fetcher, afm_fetcher=lambda: [])
check("AFM export with 0 entities is treated as a failure, Voorbeeld Crypto kept",
      any(r["name"] == "Voorbeeld Crypto B.V." for r in load("casps")))

# A CASP tracked under an id that differs from ESMA's freshly computed one
# (e.g. it was first added via AFM) must keep that id when AFM is down too -
# on 2026-12-19 the fallback lost it and 10 CASPs showed up as removed + added.
casps_now = json.loads((fe.DATA_DIR / "casps.json").read_text(encoding="utf-8"))
for rec in casps_now["records"]:
    if rec["name"] == "Bitpanda GmbH":
        rec["id"] = "tracked-before-id"
(fe.DATA_DIR / "casps.json").write_text(json.dumps(casps_now), encoding="utf-8")
changelog_before_flap = json.loads((fe.DATA_DIR / "history" / "changelog.json").read_text(encoding="utf-8"))
run_scrape(fake_fetcher, afm_fetcher=failing_afm_fetcher)
check("AFM unreachable: an ESMA CASP keeps its previously tracked id",
      find(load("casps"), "Bitpanda GmbH")["id"] == "tracked-before-id")
changelog_after_flap = json.loads((fe.DATA_DIR / "history" / "changelog.json").read_text(encoding="utf-8"))
check("AFM unreachable: no removed + added pair for that CASP",
      len(changelog_after_flap) == len(changelog_before_flap))
check("AFM unreachable: the '_raw_lei' scratch field doesn't reach casps.json",
      all("_raw_lei" not in r for r in load("casps")))

# CASPs itself fails while AFM was already failing: AFM must not be reported as recovered.
github_output_afm3 = _TMP / "github_output_afm3.txt"
os.environ["GITHUB_OUTPUT"] = str(github_output_afm3)
run_scrape(fetcher_html_for_casps)
check("CASPs failing while AFM was failing: AFM isn't reported as recovered",
      not any("AFM-cryptoregister weer bijgewerkt" in l for l in read_output_block(github_output_afm3, "error_summary")))

check("_short_error() hides a ScrapingAnt API key in error text",
      "secret123" not in fe._short_error(ValueError("403 for url: https://api.scrapingant.com/v2/general?url=x&x-api-key=secret123&browser=false")))

print("\n=== fetch_csv_text(): retries through ScrapingAnt, then a direct request ===")

import requests as _requests  # noqa: E402


class FakeResp:
    def __init__(self, status, body=b"", url="https://api.scrapingant.com/v2/general?url=x&x-api-key=secret123"):
        self.status_code, self.content, self.url = status, body, url

    def raise_for_status(self):
        if self.status_code >= 400:
            raise _requests.HTTPError(f"{self.status_code} Client Error: Not Found for url: {self.url}", response=self)


def scripted_get(responses):
    calls = []

    def _get(url, **kwargs):
        calls.append(url)
        return responses[len(calls) - 1]
    return _get, calls


csv_body = "\ufeffae_competentAuthority,ae_lei_name,wp_url\n".encode("utf-8")
os.environ["SCRAPINGANT_API_KEY"] = "secret123"
try:
    get, calls = scripted_get([FakeResp(404), FakeResp(200, csv_body)])
    text = fe.fetch_csv_text("ARTZZ", http_get=get, sleep=lambda s: None)
    check("A 404 through ScrapingAnt is retried, and the second attempt's CSV is used",
          text.startswith("ae_competentAuthority") and len(calls) == 2)

    get, calls = scripted_get([FakeResp(404)] * fe.SCRAPINGANT_ATTEMPTS + [FakeResp(200, csv_body, url="esma")])
    text = fe.fetch_csv_text("ARTZZ", http_get=get, sleep=lambda s: None)
    check("When every ScrapingAnt attempt fails, a direct request to ESMA is tried last",
          text.startswith("ae_competentAuthority") and calls[-1].startswith("https://www.esma.europa.eu/"))

    get, calls = scripted_get([FakeResp(404)] * fe.SCRAPINGANT_ATTEMPTS + [FakeResp(403, url="esma")])
    try:
        fe.fetch_csv_text("ARTZZ", http_get=get, sleep=lambda s: None)
        raised = None
    except _requests.HTTPError as exc:
        raised = exc
    check("When everything fails, the first ScrapingAnt error (404) is raised, not the direct 403",
          raised is not None and str(raised).startswith("404"))
    check("_short_error() drops the long 'for url: ...' part (and so the API key)",
          fe._short_error(raised) == "404 Client Error: Not Found")
finally:
    del os.environ["SCRAPINGANT_API_KEY"]

print("\n=== AFM: the download link is read from the register page ===")


class FakePage:
    def __init__(self, status, text="", content=b""):
        self.status_code, self.text, self.content = status, text, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise _requests.HTTPError(f"{self.status_code} Client Error")


page_html = (
    '<a href="/~/profmedia/files/registers/register-cryptopartijen-20261201.xlsx">old</a>'
    '<a href="/~/profmedia/files/registers/register-cryptopartijen-20261222.xlsx">Download</a>'
)
check("find_afm_xlsx_url() picks the newest dated link from the page, as an absolute URL",
      fe.find_afm_xlsx_url(lambda url, **kw: FakePage(200, page_html)) ==
      "https://www.afm.nl/~/profmedia/files/registers/register-cryptopartijen-20261222.xlsx")
check("find_afm_xlsx_url() falls back to the fixed file name when the page has no link",
      fe.find_afm_xlsx_url(lambda url, **kw: FakePage(200, "<html>no links</html>")) == fe.AFM_XLSX_URL)
check("find_afm_xlsx_url() falls back to the fixed file name when the page can't be loaded",
      fe.find_afm_xlsx_url(lambda url, **kw: FakePage(500)) == fe.AFM_XLSX_URL)


def afm_get_returning_html(url, **kw):
    if url == fe.AFM_REGISTER_PAGE_URL:
        return FakePage(200, page_html)
    return FakePage(200, "<!DOCTYPE html><title>Pagina niet gevonden</title>", b"<!DOCTYPE html><title>Pagina niet gevonden</title>")


try:
    fe.fetch_afm_rows(afm_get_returning_html)
    afm_err = None
except Exception as exc:
    afm_err = exc
check("fetch_afm_rows() reports a web page instead of an .xlsx clearly (not 'File is not a zip file')",
      isinstance(afm_err, fe.SuspiciousDataError) and "web page" in str(afm_err))

print(f"\n{'ALL TESTS PASSED' if failures == 0 else f'{failures} TEST(S) FAILED'}")
sys.exit(1 if failures else 0)
