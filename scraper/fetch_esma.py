#!/usr/bin/env python3
"""
ESMA MiCAR Register Tracker - scraper.

Downloads the 5 official ESMA "Interim MiCA Register" CSV files, normalises
each into a JSON file per register, diffs the result against the previous
snapshot committed in /data, and writes a changelog + meta file. The CASPs
register additionally folds in entities from AFM's own crypto register that
aren't in ESMA's export yet (see merge_esma_and_afm_casps) - AFM tends to
list a Dutch CASP's new service/authorisation before ESMA's slower, EU-wide
export catches up, so there's no separate "AFM register" on the site.

Designed to run once a day via GitHub Actions (see .github/workflows/scrape.yml).
ESMA itself only republishes the interim register on a weekly basis, so most
runs will find "no change" - that is expected, not a bug.

Safety guards (see validate_register_rows and _carry_over_afm_records): a
download that doesn't look like the real register (missing columns, or far
fewer records than last time) is rejected and the previous snapshot is kept,
so a WAF/proxy error page can never wipe a register and trigger a flood of
spurious "removed" + "added" notifications.

Source:
https://www.esma.europa.eu/esmas-activities/digital-finance-and-innovation/markets-crypto-assets-regulation-mica
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

import openpyxl
import requests

BASE_URL = "https://www.esma.europa.eu/sites/default/files/2024-12/{}.csv"

# register key (used for filenames / URLs in the site) -> ESMA CSV file stem
SOURCES = {
    "whitepapers": "OTHER",
    "art": "ARTZZ",
    "emt": "EMTWP",
    "casps": "CASPS",
    "non_compliant": "NCASP",
}

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
HISTORY_DIR = DATA_DIR / "history"

TIMEOUT = 30
# A descriptive custom User-Agent ("BTCDirect-ESMA-MiCAR-Tracker/1.0 ...")
# worked fine for ESMA's CSV endpoints for the life of this project, until
# every run from 2026-10-22 onward started getting "403 Client Error:
# Forbidden" for all 5 registers at once - while the exact same URLs loaded
# fine (200 OK, real CSV content) from a plain browser request the same day.
# That points at europa.eu's bot-mitigation WAF starting to block traffic
# that doesn't look like a browser, not the files having moved or ESMA's
# register changing - so this now sends a standard Chrome User-Agent, the
# way any browser opening this public, non-authenticated file would.
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"

# fetch_csv_text() additionally sends these - the Accept/Accept-Language/
# Referer a browser would normally carry after landing on ESMA's MiCA
# register page and clicking through to one of its CSV exports. Kept
# separate from AFM's fetch (still just USER_AGENT) since AFM's xlsx
# endpoint isn't the one that started blocking requests.
ESMA_CSV_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/csv,application/csv,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9,nl;q=0.8",
    "Referer": "https://www.esma.europa.eu/esmas-activities/digital-finance-and-innovation/markets-crypto-assets-regulation-mica",
}

# 2026-10-22 incident, part 2: swapping to a browser-style User-Agent above
# didn't help - a plain `curl` with the exact same headers, run from the
# same GitHub Actions job, got the identical 403 straight from ESMA's
# CloudFront/WAF (confirmed via a one-off debug step in scrape.yml). That
# rules out anything about the request's *content* and points at the
# runner's IP itself being blocked (GitHub-hosted runners live in well-known
# Azure datacenter ranges) - no header or client-library change can fix an
# IP-level block. SCRAPINGANT_API_KEY (optional repo secret) routes the
# request through ScrapingAnt's residential proxy pool instead, which isn't
# in that blocked range. Falls back to the direct request above when the
# secret isn't set (local runs, tests, or if the block ever lifts).
SCRAPINGANT_ENDPOINT = "https://api.scrapingant.com/v2/general"


# --------------------------------------------------------------------------
# Fetch + raw CSV parsing
# --------------------------------------------------------------------------

# Attempts through ScrapingAnt before falling back to a direct request. Each
# ScrapingAnt request goes out through a different residential proxy, and
# ESMA's CDN doesn't answer every proxy the same way: since 2026-12-16 the ART
# file (ARTZZ.csv) came back 404 through ScrapingAnt on every daily run, while
# the same URL downloaded fine in a browser and the other 4 files in the same
# folder kept working. Retrying with fresh proxies (and finally a direct
# request) rides out that kind of per-proxy hiccup.
SCRAPINGANT_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 5


def _fetch_via_scrapingant(url: str, api_key: str, http_get=requests.get) -> requests.Response:
    # browser=false: a plain HTTP fetch through ScrapingAnt's proxy, not
    # their headless-Chrome rendering path - this is a CSV file, not a
    # page to render, and it keeps the response byte-for-byte what
    # ESMA's server sent (Chrome's own CSV viewer would otherwise wrap
    # it in an HTML <pre> document). proxy_type=residential: their
    # default "datacenter" pool is the same class of IP ESMA is already
    # blocking (see the comment above SCRAPINGANT_ENDPOINT), so this has
    # to be explicit. ~25 credits/request x 5 registers x 1 run/day is
    # ~3,750/month - well inside ScrapingAnt's free monthly allowance;
    # retries only cost extra on the rare failing request.
    resp = http_get(
        SCRAPINGANT_ENDPOINT,
        params={"url": url, "x-api-key": api_key, "browser": "false", "proxy_type": "residential"},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp


def _fetch_direct(url: str, http_get=requests.get) -> requests.Response:
    resp = http_get(url, timeout=TIMEOUT, headers=ESMA_CSV_HEADERS)
    resp.raise_for_status()
    return resp


def fetch_csv_text(register_code: str, http_get=requests.get, sleep=None) -> str:
    """Downloads one ESMA CSV. With SCRAPINGANT_API_KEY set: up to
    SCRAPINGANT_ATTEMPTS tries through ScrapingAnt, then one direct request;
    if everything fails, raises the first ScrapingAnt error (the direct
    request is usually blocked, so its 403 would hide the real cause).
    `http_get` and `sleep` are injectable for tests."""
    import time
    sleep = sleep or time.sleep
    url = BASE_URL.format(register_code)
    api_key = os.environ.get("SCRAPINGANT_API_KEY")
    if not api_key:
        return _fetch_direct(url, http_get).content.decode("utf-8-sig")

    first_error: Exception | None = None
    for attempt in range(1, SCRAPINGANT_ATTEMPTS + 1):
        try:
            resp = _fetch_via_scrapingant(url, api_key, http_get)
            # ESMA files are UTF-8 with a leading BOM
            return resp.content.decode("utf-8-sig")
        except requests.RequestException as exc:
            first_error = first_error or exc
            print(f"[warn] {register_code}: ScrapingAnt attempt {attempt}/{SCRAPINGANT_ATTEMPTS} failed: {_short_error(exc)}",
                  file=sys.stderr)
            if attempt < SCRAPINGANT_ATTEMPTS:
                sleep(RETRY_DELAY_SECONDS)
    try:
        return _fetch_direct(url, http_get).content.decode("utf-8-sig")
    except requests.RequestException as exc:
        print(f"[warn] {register_code}: direct request failed too: {_short_error(exc)}", file=sys.stderr)
    raise first_error


def parse_csv_text(text: str) -> list[dict]:
    """Parse ESMA's CSV text into a list of dicts, tolerant of their export quirks
    (trailing empty/unnamed columns, blank trailing rows, stray whitespace)."""
    reader = csv.DictReader(io.StringIO(text))
    rows: list[dict] = []
    for raw_row in reader:
        clean = {}
        for key, value in raw_row.items():
            if not key or not key.strip():
                continue  # drop ESMA's trailing unnamed columns
            clean[key.strip()] = value.strip() if isinstance(value, str) else value
        if any(clean.values()):
            rows.append(clean)
    return rows


def fetch_csv(register_code: str) -> list[dict]:
    return parse_csv_text(fetch_csv_text(register_code))


# --------------------------------------------------------------------------
# Download sanity checks
# --------------------------------------------------------------------------

# Columns every real export of a register carries. If a download parses into
# rows that lack these, it isn't the register (e.g. an HTML error page from
# ESMA's WAF or the ScrapingAnt proxy that still came back as HTTP 200).
REQUIRED_COLUMNS = {
    "whitepapers": {"ae_lei_name", "ae_competentAuthority", "wp_url"},
    "art": {"ae_lei_name", "ae_competentAuthority", "wp_url"},
    "emt": {"ae_lei_name", "ae_competentAuthority", "wp_url"},
    "casps": {"ae_lei_name", "ae_competentAuthority", "ac_serviceCode"},
    "non_compliant": {"ae_lei_name", "ae_competentAuthority", "ae_decision_date"},
}

# A register that shrinks by more than this fraction in one run is treated as
# a broken download rather than real removals - registers only ever lose a
# handful of entries at a time. Only applies once a register has at least
# MIN_RECORDS_FOR_DROP_CHECK records, so tiny registers can still shrink
# normally. Set ALLOW_LARGE_DROP=1 (a manual workflow_dispatch input) to
# accept a genuine large drop once.
MAX_DROP_FRACTION = 0.5
MIN_RECORDS_FOR_DROP_CHECK = 20


class SuspiciousDataError(ValueError):
    """Raised when downloaded data doesn't look like the real register."""


def validate_register_rows(register: str, rows: list[dict]) -> None:
    """Rejects rows that can't be a real export of `register` (raises
    SuspiciousDataError). An empty result is allowed here; the record-count
    check in validate_record_count() catches a register that suddenly went
    empty."""
    if not rows:
        return
    missing = REQUIRED_COLUMNS.get(register, set()) - set(rows[0].keys())
    if missing:
        raise SuspiciousDataError(
            f"download is missing expected column(s) {sorted(missing)} - probably an error page, not the register"
        )


def validate_record_count(register: str, previous_count: int, current_count: int) -> None:
    """Rejects a sudden large drop in record count (raises SuspiciousDataError)."""
    if os.environ.get("ALLOW_LARGE_DROP") == "1":
        return
    if previous_count < MIN_RECORDS_FOR_DROP_CHECK:
        return
    if current_count < previous_count * (1 - MAX_DROP_FRACTION):
        raise SuspiciousDataError(
            f"record count dropped from {previous_count} to {current_count} - refusing to overwrite "
            f"(re-run with ALLOW_LARGE_DROP=1 if this drop is real)"
        )


# --------------------------------------------------------------------------
# Normalisation helpers
# --------------------------------------------------------------------------

def record_id(*parts) -> str:
    key = "|".join((p or "").strip() for p in parts)
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def clean_lei(raw: str | None) -> str | None:
    """Normalises a raw LEI for use as both a display value and an identity
    key. Real-world ESMA/AFM exports occasionally carry a malformed LEI for
    the same entity between pulls - a stray trailing period, extra
    whitespace, or an off-by-one truncated character - which, left as-is,
    makes record_id() and _casps_match_keys()'s LEI match treat the SAME
    company as a different identity from one run to the next (observed in
    production: "Ramp Swaps (Ireland) Limited" with LEI
    "89450036UW3ID72T1M84." vs "89450036UW3ID72T1M84", and "WEB3 Technology
    B.V." with a 19-character LEI missing its last character - both caused
    duplicate rows and repeated spurious added/removed Slack notifications
    for the same real entity).

    Strips anything that isn't a letter or digit and uppercases (LEIs are
    always uppercase alphanumeric per ISO 17442), then validates the result
    is exactly 20 characters - the fixed length every real LEI has. Anything
    that doesn't clean up to that shape is treated as "no LEI" (record_id()/
    _casps_match_keys() then fall back to name-based identity/matching)
    rather than silently keeping a corrupt value that would never match
    anything anyway.

    Note: this can't fix every case - if a source genuinely replaces one
    valid-looking LEI with a different valid-looking one for the same entity
    (rather than just mangling the same LEI's formatting), that still reads
    as a LEI change; there's no way to tell that apart from an actual
    re-registration without also weighing the (also-fallible) entity name."""
    if not raw:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    return cleaned if len(cleaned) == 20 else None


def split_pipe(value: str | None) -> list[str]:
    if not value:
        return []
    return [v.strip() for v in value.split("|") if v.strip()]


def clean_commercial_name(value: str | None) -> str | None:
    """ESMA occasionally pipe-joins several trade names/aliases into a single
    ae_commercial_name cell instead of picking one - real-world example: "EU
    Internet Ventures |EUIV|BNXA" for the entity that trades as Banxa,
    complete with a stray leading space before the first pipe. Left as-is
    this showed up verbatim (pipes and all) as the site's "Handelsnaam"
    value. Same fix idiom already used for ESMA's pipe-joined services/
    countries (split_pipe()): split on "|", trim each part, drop empties, and
    rejoin as a clean comma-separated list so every alias is kept but
    displayed properly instead of as a raw delimiter dump."""
    parts = split_pipe(value)
    return ", ".join(parts) if parts else None


def status_from(end_date: str | None) -> str:
    return "withdrawn" if end_date else "active"


def group_rows(rows: Iterable[dict], key_fn: Callable[[dict], object],
               item_field: str, item_fn: Callable[[dict], dict | list[dict] | None]) -> list[dict]:
    """Group repeated ESMA rows (one row per service / whitepaper) into one
    record per entity, with the repeated bit collected into an array field.
    The first row seen for a key supplies the entity-level fields.

    `item_fn` may return a single dict, a list of dicts, or None/empty - some
    ESMA exports pack several values into one row (e.g. multiple services
    pipe-joined in a single `ac_serviceCode` cell) rather than repeating the
    row per value, so a single input row can expand into several items."""
    grouped: dict[object, dict] = {}
    order: list[object] = []
    for row in rows:
        key = key_fn(row)
        if key not in grouped:
            grouped[key] = {"_base": row, item_field: []}
            order.append(key)
        item = item_fn(row)
        if item:
            if isinstance(item, list):
                grouped[key][item_field].extend(item)
            else:
                grouped[key][item_field].append(item)
    result = []
    for key in order:
        bucket = grouped[key]
        record = dict(bucket["_base"])
        record[item_field] = bucket[item_field]
        result.append(record)
    return result


# --------------------------------------------------------------------------
# Per-register normalisers
# --------------------------------------------------------------------------

def normalize_casps(rows: list[dict]) -> list[dict]:
    def key_fn(r):
        return clean_lei(r.get("ae_lei")) or (r.get("ae_lei_name", ""), r.get("ae_competentAuthority", ""))

    def item_fn(r):
        code = r.get("ac_serviceCode")
        if not code:
            return None
        # ESMA sometimes pipe-joins ALL of a CASP's services into this one
        # field on a single row, instead of repeating the row per service -
        # split defensively so each service becomes its own list item.
        countries = split_pipe(r.get("ac_serviceCode_cou"))
        comments = r.get("ac_comments") or None
        last_update = r.get("ac_lastupdate") or None
        return [
            {
                "service": part.strip(),
                "countries": countries,
                "comments": comments,
                "last_update": last_update,
            }
            for part in code.split("|") if part.strip()
        ]

    grouped = group_rows(rows, key_fn, "services", item_fn)
    records = []
    for r in grouped:
        end_date = r.get("ac_authorisationEndDate")
        lei = clean_lei(r.get("ae_lei"))
        records.append({
            "id": record_id("casps", lei, r.get("ae_lei_name"), r.get("ae_competentAuthority")),
            "competent_authority": r.get("ae_competentAuthority") or None,
            "home_member_state": r.get("ae_homeMemberState") or None,
            "name": r.get("ae_lei_name") or None,
            "lei": lei,
            # Kept only for merge_esma_and_afm_casps()'s LEI reconciliation
            # (comparing ESMA's raw cell against AFM's raw cell even when one
            # or both fail clean_lei()) - stripped from every record before
            # it's written to disk, never part of the public data shape.
            "_raw_lei": r.get("ae_lei"),
            "head_office_country": r.get("ae_lei_cou_code") or None,
            "commercial_name": clean_commercial_name(r.get("ae_commercial_name")),
            "address": r.get("ae_address") or None,
            "website": r.get("ae_website") or None,
            "platform_website": r.get("ae_website_platform") or None,
            "authorisation_date": r.get("ac_authorisationNotificationDate") or None,
            "withdrawal_date": end_date or None,
            "status": status_from(end_date),
            "services": r["services"],
        })
    return records


def normalize_art_or_emt(rows: list[dict], register: str) -> list[dict]:
    is_emt = register == "emt"

    def key_fn(r):
        return clean_lei(r.get("ae_lei")) or (r.get("ae_lei_name", ""), r.get("ae_competentAuthority", ""))

    def item_fn(r):
        url = r.get("wp_url")
        if not url:
            return None
        item = {
            "url": url,
            "start_date": r.get("wp_authorisationNotificationDate") or None,
            "dti": r.get("ae_DTI") or None,
            "dti_ffg": r.get("ae_DTI_FFG") or None,
            "comments": r.get("wp_comments") or None,
            "last_update": r.get("wp_lastupdate") or None,
        }
        if not is_emt:
            item["offer_countries"] = split_pipe(r.get("wp_url_cou"))
        return item

    grouped = group_rows(rows, key_fn, "whitepapers", item_fn)
    records = []
    for r in grouped:
        end_date = r.get("ac_authorisationEndDate")
        lei = clean_lei(r.get("ae_lei"))
        rec = {
            "id": record_id(register, lei, r.get("ae_lei_name"), r.get("ae_competentAuthority")),
            "competent_authority": r.get("ae_competentAuthority") or None,
            "home_member_state": r.get("ae_homeMemberState") or None,
            "name": r.get("ae_lei_name") or None,
            "lei": lei,
            "head_office_country": r.get("ae_lei_cou_code") or None,
            "commercial_name": clean_commercial_name(r.get("ae_commercial_name")),
            "address": r.get("ae_address") or None,
            "website": r.get("ae_website") or None,
            "authorisation_date": r.get("ac_authorisationNotificationDate") or None,
            "withdrawal_date": end_date or None,
            "status": status_from(end_date),
            "whitepapers": r["whitepapers"],
        }
        if is_emt:
            rec["institution_type"] = r.get("ae_authorisation_other_emt") or None
            rec["exemption_48_4"] = r.get("ae_exemption48_4") or None
            rec["exemption_48_5"] = r.get("ae_exemption48_5") or None
        else:
            rec["credit_institution"] = r.get("ae_credit_institution") or None
        records.append(rec)
    return records


def normalize_whitepapers(rows: list[dict]) -> list[dict]:
    def key_fn(r):
        return clean_lei(r.get("ae_lei")) or r.get("ae_lei_name", "")

    def item_fn(r):
        url = r.get("wp_url")
        if not url:
            return None
        return {
            "url": url,
            "casp_name": r.get("ae_lei_name_casp") or None,
            "casp_lei": r.get("ae_lei_casp") or None,
            "offer_countries": split_pipe(r.get("ae_offerCode_cou")),
            "dti": r.get("ae_DTI") or None,
            "dti_ffg": r.get("ae_DTI_FFG") or None,
            "comments": r.get("wp_comments") or None,
            "last_update": r.get("wp_lastupdate") or None,
        }

    grouped = group_rows(rows, key_fn, "whitepapers", item_fn)
    records = []
    for r in grouped:
        lei = clean_lei(r.get("ae_lei"))
        records.append({
            "id": record_id("whitepapers", lei, r.get("ae_lei_name")),
            "competent_authority": r.get("ae_competentAuthority") or None,
            "home_member_state": r.get("ae_homeMemberState") or None,
            "name": r.get("ae_lei_name") or None,
            "lei": lei,
            "head_office_country": r.get("ae_lei_cou_code") or None,
            "whitepapers": r["whitepapers"],
        })
    return records


def normalize_non_compliant(rows: list[dict]) -> list[dict]:
    seen: set[str] = set()
    records = []
    for r in rows:
        lei = clean_lei(r.get("ae_lei"))
        rid = record_id("ncasp", lei, r.get("ae_lei_name"),
                         r.get("ae_decision_date"), r.get("ae_website"))
        if rid in seen:
            continue  # exact duplicate row present in ESMA's own export
        seen.add(rid)
        records.append({
            "id": rid,
            "competent_authority": r.get("ae_competentAuthority") or None,
            "home_member_state": r.get("ae_homeMemberState") or None,
            "name": r.get("ae_lei_name") or None,
            "lei": lei,
            "head_office_country": r.get("ae_lei_cou_code") or None,
            "website": r.get("ae_website") or None,
            "article_17_infringement": r.get("ae_infrigment") or None,
            "reason": r.get("ae_reason") or None,
            "decision_date": r.get("ae_decision_date") or None,
            "comments": r.get("ae_comments") or None,
            "last_update": r.get("ae_lastupdate") or None,
        })
    return records


# --------------------------------------------------------------------------
# AFM's own crypto register (CASPs authorised/notified in the Netherlands).
#
# Unlike the 5 registers above (ESMA CSV exports), the AFM publishes theirs
# as a single .xlsx download - this is the register that matters most for a
# Dutch-licensed CASP, and AFM republishes it more often than ESMA's
# EU-wide consolidated register. Fetched and parsed separately, but feeds
# into the exact same diff_records()/Slack pipeline as the other 5 - see
# the "AFM register" block in run() below.
# --------------------------------------------------------------------------

# Since 2026-12 AFM puts the publication date in the file name
# ("register-cryptopartijen-20261222.xlsx"), and the old fixed name redirects
# to AFM's "page not found" page (served with HTTP 200, which then failed in
# openpyxl as "File is not a zip file"). So the current link is read from the
# register page itself (find_afm_xlsx_url); the fixed name is only a fallback.
AFM_REGISTER_PAGE_URL = "https://www.afm.nl/en/sector/registers/vergunningenregisters/cryptopartijen"
AFM_XLSX_URL = "https://www.afm.nl/~/profmedia/files/registers/register-cryptopartijen.xlsx"
_AFM_XLSX_LINK_RE = re.compile(r'href="([^"]*register-cryptopartijen[^"]*\.xlsx)"', re.I)

# AFM writes the home member state / passport countries as full English
# names / codes in free text rather than ESMA's consistent ISO codes -
# normalise to the same 2-letter codes used everywhere else on the site
# (assets/js/i18n.js's `countries` dict) so country flags/filters just work.
AFM_COUNTRY_NAME_TO_CODE = {
    "austria": "AT", "belgium": "BE", "bulgaria": "BG", "croatia": "HR",
    "cyprus": "CY", "czechia": "CZ", "czech republic": "CZ", "denmark": "DK",
    "estonia": "EE", "finland": "FI", "france": "FR", "germany": "DE",
    "greece": "EL", "hungary": "HU", "iceland": "IS", "ireland": "IE",
    "italy": "IT", "latvia": "LV", "liechtenstein": "LI", "lithuania": "LT",
    "luxembourg": "LU", "malta": "MT", "the netherlands": "NL", "netherlands": "NL",
    "norway": "NO", "poland": "PL", "portugal": "PT", "romania": "RO",
    "slovakia": "SK", "slovenia": "SI", "spain": "ES", "sweden": "SE",
    "united kingdom": "GB", "switzerland": "CH",
}
_AFM_KNOWN_EEA_CODES = set(AFM_COUNTRY_NAME_TO_CODE.values())
_AFM_SERVICE_LINE_RE = re.compile(r"^\(([a-j])\)\s*(.*)$", re.I)


def find_afm_xlsx_url(http_get=requests.get) -> str:
    """Returns the current download link of AFM's crypto register, read from
    the register page. With several links, the one with the latest date in
    its name wins. Falls back to the old fixed AFM_XLSX_URL if the page can't
    be read or has no matching link."""
    try:
        resp = http_get(AFM_REGISTER_PAGE_URL, timeout=TIMEOUT, headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
        links = _AFM_XLSX_LINK_RE.findall(resp.text)
    except Exception as exc:
        print(f"[warn] couldn't read AFM's register page, using the fixed file name: {_short_error(exc)}", file=sys.stderr)
        return AFM_XLSX_URL
    if not links:
        print("[warn] no register-cryptopartijen*.xlsx link on AFM's register page, using the fixed file name", file=sys.stderr)
        return AFM_XLSX_URL
    link = max(links, key=lambda l: re.sub(r"\D", "", l.rsplit("/", 1)[-1]))
    return requests.compat.urljoin(AFM_REGISTER_PAGE_URL, link)


def fetch_afm_rows(http_get=requests.get) -> list[tuple]:
    """Downloads and parses the AFM crypto register (.xlsx). AFM's export has
    a few title/blank rows before the real header, and has reformatted this
    file before - rather than hardcoding a row offset, scan for the row
    whose first cell is literally "Entity name" and take everything after it."""
    url = find_afm_xlsx_url(http_get)
    resp = http_get(url, timeout=TIMEOUT, headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    if not resp.content.startswith(b"PK"):
        # An .xlsx is a zip file. Anything else is a web page, e.g. AFM's
        # "page not found" after the file moved.
        raise SuspiciousDataError(f"AFM returned a web page instead of the Excel file ({url})")
    wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True, read_only=True)
    ws = wb[wb.sheetnames[0]]
    all_rows = list(ws.iter_rows(values_only=True))
    header_idx = next(
        (i for i, r in enumerate(all_rows) if r and isinstance(r[0], str) and r[0].strip() == "Entity name"),
        None,
    )
    if header_idx is None:
        raise ValueError("couldn't locate the header row (looked for a first cell reading 'Entity name')")
    return all_rows[header_idx + 1:]


def _afm_text(value) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s or s.upper() == "N/A":
        return None
    return s


def _afm_date_str(value) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    return _afm_text(value)


def _afm_auth_type(raw) -> str | None:
    text = _afm_text(raw)
    if not text:
        return None
    low = text.lower()
    if "notification" in low:
        return "notification"
    if "cross-border" in low or "cross border" in low:
        return "cross_border"
    if "authorisation" in low or "authorization" in low:
        return "authorisation"
    return "other"


def _parse_afm_services(raw) -> list[dict]:
    """AFM writes services as newline-separated "(x) description" lines
    (e.g. "(c) exchange of crypto-assets for funds"). Converted to the same
    "x. description" shape ESMA's CASPS register uses, with no per-service
    country breakdown (AFM only tracks passport countries at the entity
    level, see _parse_eu_passport) - this lets the front-end's existing
    CASP_SERVICES/extractServiceCode machinery render these with zero
    changes, since diff_records()'s service-level diffing also keys off
    this same leading-letter format."""
    text = _afm_text(raw)
    if not text:
        return []
    services = []
    for line in re.split(r"[\r\n]+", text):
        line = line.strip().rstrip(";").strip()
        if not line:
            continue
        m = _AFM_SERVICE_LINE_RE.match(line)
        if m:
            code, rest = m.group(1).lower(), m.group(2).strip()
            services.append({"service": f"{code}. {rest}", "countries": []})
        else:
            services.append({"service": line, "countries": []})
    return services


def _parse_websites(raw) -> tuple[str | None, str | None]:
    text = _afm_text(raw)
    if not text:
        return None, None
    parts = [p.strip() for p in re.split(r"[\r\n]+", text) if p.strip()]
    return (parts[0] if parts else None), (parts[1] if len(parts) > 1 else None)


def _parse_eu_passport(raw) -> tuple[str | None, list[str]]:
    text = _afm_text(raw)
    if not text:
        return None, []
    low = text.lower()
    direction = "outgoing" if low.startswith("outgoing") else "incoming" if low.startswith("incoming") else None
    codes: list[str] = []
    for tok in re.findall(r"\b[A-Za-z]{2}\b", text):
        up = "EL" if tok.upper() == "GR" else tok.upper()
        if up in _AFM_KNOWN_EEA_CODES and up not in codes:
            codes.append(up)
    return direction, codes


def normalize_afm(rows: list[tuple]) -> list[dict]:
    records = []
    for row in rows:
        if not row or not row[0] or not str(row[0]).strip():
            continue
        name = str(row[0]).strip()
        auth_number = _afm_text(row[1])
        home_state_raw = _afm_text(row[3])
        withdrawal_date = _afm_date_str(row[5])
        website, platform_website = _parse_websites(row[11] if len(row) > 11 else None)
        eu_passport_raw = _afm_text(row[12] if len(row) > 12 else None)
        eu_passport_direction, eu_passport_countries = _parse_eu_passport(row[12] if len(row) > 12 else None)

        raw_lei = _afm_text(row[9] if len(row) > 9 else None)
        records.append({
            "id": record_id("afm_casps", auth_number, name, home_state_raw),
            "name": name,
            "commercial_name": _afm_text(row[8] if len(row) > 8 else None),
            "lei": clean_lei(raw_lei),
            # See the matching comment in normalize_casps() - scratch data for
            # merge_esma_and_afm_casps()'s LEI reconciliation only.
            "_raw_lei": raw_lei,
            "authorisation_number": auth_number,
            "authorisation_type": _afm_auth_type(row[2] if len(row) > 2 else None),
            "home_member_state": AFM_COUNTRY_NAME_TO_CODE.get((home_state_raw or "").lower()),
            "authorisation_date": _afm_date_str(row[4] if len(row) > 4 else None),
            "withdrawal_date": withdrawal_date,
            "suspension_periods": _afm_text(row[6] if len(row) > 6 else None),
            "services": _parse_afm_services(row[7] if len(row) > 7 else None),
            "address": _afm_text(row[10] if len(row) > 10 else None),
            "website": website,
            "platform_website": platform_website,
            "eu_passport_direction": eu_passport_direction,
            "eu_passport_countries": eu_passport_countries,
            "eu_passport_raw": eu_passport_raw,
            "equivalent_services": _afm_text(row[13] if len(row) > 13 else None),
            "status": status_from(withdrawal_date),
        })
    return records


# --------------------------------------------------------------------------
# Merging AFM into the CASPs register.
#
# AFM's own crypto register only ever contains CASPs (there's no separate
# "AFM register" concept on the site) - AFM just tends to list a Dutch-
# licensed CASP's new service/authorisation *before* it shows up in ESMA's
# slower, EU-wide consolidated CASPS export. So instead of a 6th register,
# we fold AFM's entities straight into data/casps.json: an AFM entity is
# only added if it isn't already covered by ESMA's own export (matched by
# LEI, falling back to a normalised name match when a LEI is missing on
# either side) - once ESMA's own export catches up with the same entity,
# the AFM-derived stand-in is dropped and ESMA's version takes over, with
# no duplicate row and no spurious extra "added" notification (see the id
# continuity handling in merge_esma_and_afm_casps below).
# --------------------------------------------------------------------------

def _normalize_name(name: str | None) -> str:
    if not name:
        return ""
    n = name.lower().strip()
    n = re.sub(r"[^a-z0-9]+", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def _casps_match_keys(rec: dict) -> list[tuple[str, str]]:
    """Every key that could recognise "the same real-world CASP" as this
    record, in priority order - not just "LEI if present, else name".

    A normalised-name key is always included alongside the LEI key (when
    there is one), because a single preferred-key-per-record scheme breaks
    the moment only ONE side of an ESMA/AFM pair has a usable LEI: that side
    matches on ("lei", ...), the other falls back to ("name", ...), and the
    two keys can never meet even though every _casps_match_keys() call is
    trying to recognise the exact same entity. This is exactly what happened
    with "WEB3 Technology B.V." in production - ESMA's LEI was truncated to
    19 characters (invalid per clean_lei()), AFM's was the real 20-character
    one, so the old single-key version put them in different buckets and
    the AFM row showed up as a spurious duplicate instead of being merged.
    Checking every key finds the match via name in that situation, while
    still preferring an actual LEI hit (listed first) when both records have
    one - LEI is the more reliable identifier when it's usable at all."""
    keys: list[tuple[str, str]] = []
    lei = clean_lei(rec.get("lei"))
    if lei:
        keys.append(("lei", lei))
    name = _normalize_name(rec.get("name"))
    if name:
        keys.append(("name", name))
    return keys


def _match_lookup(index: dict[tuple, object], keys: list[tuple[str, str]]):
    """Returns the first index hit across `keys`, in priority order, or None
    if none of them match - used to look a record up in a match-key index
    built by _casps_match_keys() without caring which specific key hit."""
    for key in keys:
        if key in index:
            return index[key]
    return None


GLEIF_API_URL = "https://api.gleif.org/api/v1/lei-records"


def _gleif_lookup_lei(name: str | None, country: str | None, fetcher=requests.get) -> str | None:
    """Last-resort LEI lookup against GLEIF's free, public LEI database, used
    only when neither ESMA's nor AFM's raw LEI for an entity passes
    clean_lei() - i.e. both sides are malformed/missing, so there's nothing
    left to cross-check between our own two sources. Searches by legal name
    (optionally narrowed by country) and only trusts the result if it's a
    single, unambiguous, ACTIVE match - anything else (no match, several
    candidates, a wrong/expired entity) returns None rather than guessing.

    Network failures, timeouts, and unexpected response shapes are swallowed
    here and turned into None: a GLEIF outage should never fail the daily
    scrape or block the rest of the CASPs merge, it just means this one
    entity's LEI stays "unknown" a bit longer, same as before this feature
    existed. `fetcher` is injectable so tests never hit the real network."""
    if not name:
        return None
    params = {"filter[entity.legalName]": name, "page[size]": "5"}
    if country:
        params["filter[entity.legalAddress.country]"] = country
    try:
        resp = fetcher(GLEIF_API_URL, params=params, timeout=10, headers={"Accept": "application/vnd.api+json"})
        resp.raise_for_status()
        results = resp.json().get("data", [])
    except Exception as exc:
        print(f"[warn] GLEIF lookup failed for '{name}': {exc}", file=sys.stderr)
        return None

    active = [r for r in results if r.get("attributes", {}).get("entity", {}).get("status") == "ACTIVE"]
    if len(active) != 1:
        return None  # no match, or too ambiguous to trust automatically
    return clean_lei(active[0].get("attributes", {}).get("lei"))


def _reconcile_lei(
    esma_raw: str | None,
    afm_raw: str | None,
    name: str | None,
    country: str | None,
    gleif_lookup=_gleif_lookup_lei,
) -> str | None:
    """Decides the final LEI for a CASP that (potentially) has readings from
    both ESMA and AFM this run, instead of always trusting whichever source
    merge_esma_and_afm_casps() otherwise prefers (ESMA). Real-world example
    that motivated this: ESMA's raw cell for EU Internet Ventures B.V. was
    "69940000HAL9ODW3IMO22" (21 characters, one stray extra "0" - invalid per
    clean_lei()), while the entity's real, GLEIF-verified LEI is
    "6994000HAL9ODW3IMO22" - correctly rejecting the malformed value used to
    mean the record just showed "unknown" even though a usable LEI was sat
    right there in AFM's own export.

    Priority: an entity that cleans up fine on exactly one side wins outright
    (no need to consult GLEIF at all - the other side is simply wrong or
    missing). Only when both sides are invalid, or both are valid but
    disagree, is GLEIF consulted as an independent third opinion; if it can't
    resolve things either, this falls back to ESMA's raw value's cleaned form
    (which, in the both-disagree case, matches the existing pre-reconciliation
    behaviour - never worse than before)."""
    esma_clean = clean_lei(esma_raw)
    afm_clean = clean_lei(afm_raw)

    if esma_clean and afm_clean:
        if esma_clean == afm_clean:
            return esma_clean
        gleif_pick = gleif_lookup(name, country)
        if gleif_pick in (esma_clean, afm_clean):
            return gleif_pick
        return esma_clean  # unresolved conflict - keep the existing ESMA-first default

    if esma_clean:
        return esma_clean
    if afm_clean:
        return afm_clean
    return gleif_lookup(name, country)


def _map_afm_to_casps_shape(afm_rec: dict) -> dict:
    """Reshapes an AFM record into the same field shape ESMA's own CASPS
    records use, so the site's existing CASPs table/detail-view code needs
    no changes. AFM-only extras (authorisation number/type, EU-passport,
    equivalent services) are kept too - the front-end shows them in the
    detail view only for records tagged source == "afm"."""
    return {
        "competent_authority": "Netherlands Authority for the Financial Markets (AFM)",
        "home_member_state": afm_rec.get("home_member_state"),
        "name": afm_rec.get("name"),
        "lei": afm_rec.get("lei"),
        "_raw_lei": afm_rec.get("_raw_lei"),
        "head_office_country": None,
        "commercial_name": afm_rec.get("commercial_name"),
        "address": afm_rec.get("address"),
        "website": afm_rec.get("website"),
        "platform_website": afm_rec.get("platform_website"),
        "authorisation_date": afm_rec.get("authorisation_date"),
        "withdrawal_date": afm_rec.get("withdrawal_date"),
        "status": afm_rec.get("status"),
        "services": afm_rec.get("services"),
        "authorisation_number": afm_rec.get("authorisation_number"),
        "authorisation_type": afm_rec.get("authorisation_type"),
        "suspension_periods": afm_rec.get("suspension_periods"),
        "eu_passport_direction": afm_rec.get("eu_passport_direction"),
        "eu_passport_countries": afm_rec.get("eu_passport_countries"),
        "eu_passport_raw": afm_rec.get("eu_passport_raw"),
        "equivalent_services": afm_rec.get("equivalent_services"),
    }


def _raw_lei_of(rec: dict) -> str | None:
    """Returns the pre-clean_lei() LEI text a normalize_casps()/normalize_afm()
    record carries in its internal "_raw_lei" field, for _reconcile_lei() to
    compare. Falls back to the already-cleaned "lei" field when "_raw_lei" is
    absent entirely (e.g. handcrafted test fixtures, or any caller that only
    ever populates "lei") - clean_lei() is idempotent, so re-validating an
    already-clean value inside _reconcile_lei() is harmless."""
    return rec.get("_raw_lei", rec.get("lei"))


def merge_esma_and_afm_casps(
    esma_current: list[dict],
    afm_current: list[dict],
    previous_merged: dict[str, dict],
    gleif_lookup=_gleif_lookup_lei,
) -> list[dict]:
    # gleif_lookup is threaded through to every _reconcile_lei() call below
    # and is injectable purely so tests can stub GLEIF's response instead of
    # making a real network call - production callers should never need to
    # pass it explicitly (the default already is the real GLEIF lookup).
    #
    # previous_merged is {id: record} from load_previous("casps") - the last
    # committed, already-merged data/casps.json. Index it by EVERY match key
    # each record has (see _casps_match_keys()) so we can recognise "we've
    # tracked this exact entity before" regardless of which source
    # (co)produced it that time, and regardless of which key (LEI or name)
    # happens to be usable on either side this run.
    previous_by_key: dict[tuple, str] = {}
    for rec in previous_merged.values():
        for key in _casps_match_keys(rec):
            previous_by_key[key] = rec["id"]

    esma_by_key: dict[tuple, dict] = {}
    for rec in esma_current:
        for key in _casps_match_keys(rec):
            esma_by_key[key] = rec

    # Indexed the same way so an ESMA record can look up "is there an AFM
    # reading of this same entity this run?" for _reconcile_lei() below - see
    # that function's docstring for why comparing both sides' raw LEI (rather
    # than just trusting ESMA's) matters.
    afm_by_key: dict[tuple, dict] = {}
    for afm_rec in afm_current:
        for key in _casps_match_keys(afm_rec):
            afm_by_key[key] = afm_rec

    merged: list[dict] = []
    for rec in esma_current:
        keys = _casps_match_keys(rec)
        # If we've tracked this entity before (via ESMA or a since-superseded
        # AFM stand-in), keep its existing id rather than ESMA's freshly
        # computed one, so the tracked record's identity never changes.
        prev_id = _match_lookup(previous_by_key, keys)
        final_id = prev_id if prev_id is not None else rec["id"]
        afm_match = _match_lookup(afm_by_key, keys)
        reconciled_lei = _reconcile_lei(
            _raw_lei_of(rec),
            _raw_lei_of(afm_match) if afm_match else None,
            rec.get("name"),
            rec.get("head_office_country"),
            gleif_lookup=gleif_lookup,
        )
        merged.append({
            **{k: v for k, v in rec.items() if k != "_raw_lei"},
            "id": final_id,
            "lei": reconciled_lei,
            "source": "esma",
        })

    for afm_rec in afm_current:
        keys = _casps_match_keys(afm_rec)
        if _match_lookup(esma_by_key, keys) is not None:
            continue  # already covered by ESMA's own export this run - skip, no duplicate row
        mapped = _map_afm_to_casps_shape(afm_rec)
        # No ESMA reading to cross-check against this run, but AFM's own raw
        # LEI might still be malformed on its own - same GLEIF-by-name
        # fallback applies (esma_raw=None short-circuits straight past the
        # "both present" branch in _reconcile_lei()).
        afm_raw_lei = _raw_lei_of(mapped)
        mapped.pop("_raw_lei", None)
        mapped["lei"] = _reconcile_lei(None, afm_raw_lei, mapped.get("name"), None, gleif_lookup=gleif_lookup)
        prev_id = _match_lookup(previous_by_key, keys)
        if prev_id is not None:
            mapped["id"] = prev_id
        elif keys:
            mapped["id"] = record_id("casps_afm", keys[0][1])
        else:
            mapped["id"] = afm_rec["id"]
        merged.append({**mapped, "source": "afm"})

    return merged


def _carry_over_afm_records(merged_esma: list[dict], previous_merged: dict[str, dict]) -> list[dict]:
    """Used when AFM's register couldn't be fetched this run. Without it, every
    AFM-only CASP from the previous snapshot would vanish from data/casps.json
    (and be reported as "removed"), only to come back as "added" on the next
    successful run. So keep each previously AFM-sourced record as-is, unless
    ESMA's own export now covers the same entity."""
    esma_keys = {key for rec in merged_esma for key in _casps_match_keys(rec)}
    carried = []
    for rec in previous_merged.values():
        if rec.get("source") != "afm":
            continue
        if any(key in esma_keys for key in _casps_match_keys(rec)):
            continue
        carried.append(rec)
    return carried


NORMALIZERS: dict[str, Callable[[list[dict]], list[dict]]] = {
    "whitepapers": normalize_whitepapers,
    "art": lambda rows: normalize_art_or_emt(rows, "art"),
    "emt": lambda rows: normalize_art_or_emt(rows, "emt"),
    "casps": normalize_casps,
    "non_compliant": normalize_non_compliant,
}


# --------------------------------------------------------------------------
# Diff + persistence
# --------------------------------------------------------------------------

def load_previous(register: str) -> dict[str, dict]:
    path = DATA_DIR / f"{register}.json"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as f:
        data = json.load(f)
    return {rec["id"]: rec for rec in data.get("records", [])}


# Mirrors extractServiceCode() in assets/js/app.js: ESMA rows normally lead
# each service with its MiCAR letter code ("a. providing custody..."), but
# some real-world rows omit the letter - fall back to matching the official
# English service wording so those still resolve to a canonical service.
_SERVICE_CODE_RE = re.compile(r"^\s*([a-j])\s*[.)]", re.I)
_SERVICE_KEYWORDS = [
    ("a", re.compile(r"custody", re.I)),
    ("b", re.compile(r"trading platform", re.I)),
    ("c", re.compile(r"exchange of crypto-assets? for funds", re.I)),
    ("d", re.compile(r"exchange of crypto-assets? for other crypto", re.I)),
    ("e", re.compile(r"execution of orders", re.I)),
    ("f", re.compile(r"placing of crypto-assets", re.I)),
    ("g", re.compile(r"reception and transmission", re.I)),
    ("h", re.compile(r"advice on crypto-assets", re.I)),
    ("i", re.compile(r"portfolio management", re.I)),
    ("j", re.compile(r"transfer services", re.I)),
]


def extract_service_codes(raw: str | None) -> list[str]:
    """Most ESMA rows name exactly one service per segment (after splitting on
    "|"), usually with a leading letter prefix ("a. providing custody...") -
    for those, the prefix is authoritative and wins outright, no need to also
    keyword-scan the rest of the sentence. But some real-world rows (e.g.
    "Ronin EM Ltd") write ALL of a CASP's services as a single unprefixed,
    "/"-joined sentence instead of repeating/pipe-joining per service - a
    plain first-match keyword scan would then silently recognise only
    whichever service happened to be mentioned first and drop the rest. So
    without a prefix, this scans for every keyword that appears anywhere in
    the text and returns all of them, not just the first."""
    if not raw:
        return []
    m = _SERVICE_CODE_RE.match(raw)
    if m:
        return [m.group(1).lower()]
    return [code for code, pattern in _SERVICE_KEYWORDS if pattern.search(raw)]


def extract_service_code(raw: str | None) -> str | None:
    """Back-compat single-code accessor - prefer extract_service_codes()."""
    codes = extract_service_codes(raw)
    return codes[0] if codes else None


def _index_services_by_code(services: list[dict] | None) -> dict[str, set[str]]:
    """code -> set of countries offered, merging pipe-joined/duplicate rows."""
    idx: dict[str, set[str]] = {}
    for s in services or []:
        for part in (s.get("service") or "").split("|"):
            for code in extract_service_codes(part.strip()):
                idx.setdefault(code, set()).update(s.get("countries") or [])
    return idx


def describe_service_changes(old_services: list[dict] | None, new_services: list[dict] | None) -> list[dict]:
    """Structured, language-neutral description of what changed in a CASP's
    services: a new service type added, a service dropped, or - for a service
    offered in both snapshots - countries added/removed.

    This used to return pre-formatted Dutch sentences directly, which baked a
    fixed language into data/history/changelog.json - wrong once the website
    displays the same "what changed" text: a visitor with the EN toggle
    selected would still see Dutch service names like "Wisselen — fiat" inside
    an otherwise-English detail panel. Returning small {kind, code, ...} dicts
    instead lets describeChangeLine() in assets/js/app.js expand them via the
    site's own t() for the viewer's current language. (The Slack notification
    itself no longer renders per-entity detail at all - see run()'s
    github_output block - so there's now only the one consumer.)"""
    old_idx = _index_services_by_code(old_services)
    new_idx = _index_services_by_code(new_services)
    lines: list[dict] = []
    for code in sorted(new_idx.keys() - old_idx.keys()):
        lines.append({"kind": "service_added", "code": code})
    for code in sorted(old_idx.keys() - new_idx.keys()):
        lines.append({"kind": "service_removed", "code": code})
    for code in sorted(old_idx.keys() & new_idx.keys()):
        added = sorted(new_idx[code] - old_idx[code])
        removed = sorted(old_idx[code] - new_idx[code])
        if added:
            lines.append({"kind": "service_countries_added", "code": code, "countries": added})
        if removed:
            lines.append({"kind": "service_countries_removed", "code": code, "countries": removed})
    return lines


def _fmt_value(v) -> str:
    if v is None or v == "":
        return "onbekend"
    return str(v)


def describe_record_change(old: dict, new: dict) -> list[dict | str]:
    """Lines describing what changed between two snapshots of the same
    record - services get the structured (language-neutral) treatment above;
    a plain scalar field ("field: oud -> nieuw") is a language-invariant
    string, since it's just the raw field name plus raw values (fine to pass
    through unchanged on the website in either language - see
    describeChangeLine() in assets/js/app.js). This is stored in
    data/history/changelog.json for the site's own "Wat is gewijzigd" popup;
    the Slack notification itself only shows aggregate per-register counts
    (see run()'s github_output block), not this per-field detail.

    A list/dict-valued field (e.g. a register's "whitepapers" list) is too
    complex to diff into a readable "oud -> nieuw" string, so it gets a
    generic {"kind": "field_changed", "field": key} marker instead of a
    pre-baked "field gewijzigd" string - unlike the scalar case, that word
    itself ("gewijzigd"/"changed") IS language-dependent, so it needs the same
    structured treatment as the service-change kinds above to render correctly
    on an English-language site visit.

    The only caller (diff_records()) only reaches this function once it's
    already established _comparable(old) != _comparable(new) - i.e. the raw
    records genuinely differ. But that doesn't guarantee this function finds
    anything worth describing: services are compared here via
    describe_service_changes()/_index_services_by_code(), which reduces a
    CASP's services to a code -> merged-countries mapping - so if ESMA/AFM's
    source data changes *shape* without changing that effective mapping (e.g.
    deduplicating redundant/stale rows for a service code that duplicated a
    broader, still-current row - confirmed live for TRIA BRIDGE on 2026-09-07,
    where 7 stale single-country rows were dropped in favour of the
    already-present EU-wide rows for the same codes), every per-field/service
    check above finds nothing changed. Without a fallback, the changelog
    entry would end up "changed" with an empty/absent "detail" - the site's
    "Wat is gewijzigd" section (see openDetail() in assets/js/app.js) would
    then silently not appear at all, which reads as a bug even though nothing
    of substance changed. So: if nothing else was found, say that instead of
    saying nothing."""
    lines: list[dict | str] = []
    if old.get("services") != new.get("services"):
        lines.extend(describe_service_changes(old.get("services"), new.get("services")))
    for key, new_val in new.items():
        if key in ("id", "services", "source"):
            # "source" is internal bookkeeping (which upstream feed - ESMA or
            # AFM - most recently supplied this record, see
            # merge_esma_and_afm_casps), not a regulatory fact, so it's never
            # worth a line of its own in a Slack message.
            continue
        old_val = old.get(key)
        if old_val == new_val:
            continue
        if isinstance(old_val, (list, dict)) or isinstance(new_val, (list, dict)):
            lines.append({"kind": "field_changed", "field": key})
        else:
            label = key.replace("_", " ")
            lines.append(f"{label}: {_fmt_value(old_val)} → {_fmt_value(new_val)}")
    if not lines:
        lines.append({"kind": "no_meaningful_change"})
    return lines


def _comparable(rec: dict) -> dict:
    """Strips fields that shouldn't by themselves make two snapshots of a
    record count as "changed" - currently just "source" (internal bookkeeping
    - which upstream feed, ESMA or AFM, most recently supplied this CASP's
    data, see merge_esma_and_afm_casps). Without this, an AFM-sourced CASP
    "graduating" into ESMA's own export - with every real field identical -
    would still register as a changed record (source: afm -> esma) and fire a
    Slack notification about nothing of substance."""
    return {k: v for k, v in rec.items() if k != "source"}


# User-requested importance ranking: CASPs matter most, then EMT, ART,
# Whitepapers, and Non-compliant last. Used both by the site (see
# changelogPriorityKey()/sortChangelogForDisplay() in assets/js/app.js, which
# lists individual changelog entries in this order) and by the Slack
# notification's per-register count summary below (run()'s github_output
# block) - data/history/changelog.json itself still gets each run's changes
# appended in plain per-register order; this only controls *display* order.
REGISTER_PRIORITY = {"casps": 0, "emt": 1, "art": 2, "whitepapers": 3, "non_compliant": 4}

# Singular/plural Dutch labels for the Slack notification's per-register count
# summary (see run()'s github_output block below) - e.g. "3 nieuwe CASPs" vs
# "1 nieuwe CASP". Mirrors the site's nav.*/shortLabel wording closely enough
# to stay recognisable, but isn't shared with i18n.js since Slack messages are
# always Dutch regardless of a visitor's site language preference.
REGISTER_LABEL_SINGULAR_NL = {
    "casps": "CASP",
    "emt": "EMT-uitgever",
    "art": "ART-uitgever",
    "whitepapers": "whitepaper",
    "non_compliant": "non-compliant entiteit",
}
REGISTER_LABEL_PLURAL_NL = {
    "casps": "CASPs",
    "emt": "EMT-uitgevers",
    "art": "ART-uitgevers",
    "whitepapers": "whitepapers",
    "non_compliant": "non-compliant entiteiten",
}

# The adjective doesn't inflect by count in Dutch ("1 nieuwe CASP" / "3 nieuwe
# CASPs" - only the noun changes), so this is a flat type -> word mapping,
# unlike the register labels above.
CHANGE_TYPE_ADJECTIVE_NL = {"added": "nieuwe", "changed": "gewijzigde", "removed": "verwijderde"}


# Once a record is removed, data/<register>.json no longer has it - there's
# nothing left to look up its original registration date from. So a
# "removed" changelog entry snapshots it from the last-known record right
# here, at the moment of removal, into the entry itself (see the site's
# openRemovedDetail() in assets/js/app.js, which shows this alongside the
# entry's own timestamp as the removal date). Non-compliant has no
# authorisation date (it was never authorised) - its decision_date is the
# closest equivalent "when this was first recorded" fact. Whitepapers has no
# suitable entity-level date field at all, so it's intentionally omitted.
REGISTRATION_DATE_FIELD = {
    "casps": "authorisation_date",
    "art": "authorisation_date",
    "emt": "authorisation_date",
    "non_compliant": "decision_date",
}


def diff_records(register: str, previous: dict[str, dict], current: list[dict]) -> list[dict]:
    changes = []
    current_ids = set()
    for rec in current:
        current_ids.add(rec["id"])
        old = previous.get(rec["id"])
        if old is None:
            changes.append({"type": "added", "register": register, "id": rec["id"], "name": rec.get("name")})
        elif _comparable(old) != _comparable(rec):
            entry = {"type": "changed", "register": register, "id": rec["id"], "name": rec.get("name")}
            detail = describe_record_change(old, rec)
            if detail:
                entry["detail"] = detail
            changes.append(entry)
    for old_id, old_rec in previous.items():
        if old_id not in current_ids:
            entry = {"type": "removed", "register": register, "id": old_id, "name": old_rec.get("name")}
            date_field = REGISTRATION_DATE_FIELD.get(register)
            if date_field and old_rec.get(date_field):
                entry["registered_on"] = old_rec[date_field]
            changes.append(entry)
    return changes


# Display names for the error/recovery Slack message (see run()). "afm" is the
# AFM crypto register, which feeds into CASPs rather than being a register of
# its own.
SOURCE_LABEL_NL = {**REGISTER_LABEL_PLURAL_NL, "afm": "AFM-cryptoregister"}


def _load_json(path: Path, default):
    if not path.exists():
        return default
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def _write_json(path: Path, data) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _short_error(exc: Exception) -> str:
    """One-line error text for meta.json / Slack - ScrapingAnt/requests errors
    can otherwise carry the full request URL, including the API key."""
    text = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
    text = re.sub(r"x-api-key=[^&\s]+", "x-api-key=***", text)
    # requests appends " for url: <the whole ScrapingAnt request URL>" - long,
    # and useless in a Slack message. The register is named separately.
    text = re.sub(r"\s+for url:\s*\S+", "", text)
    return text[:300]


def run(
    fetcher: Callable[[str], list[dict]] = fetch_csv,
    afm_fetcher: Callable[[], list[tuple]] = fetch_afm_rows,
    gleif_lookup=_gleif_lookup_lei,
) -> int:
    """Runs one full scrape cycle. `fetcher`, `afm_fetcher` and `gleif_lookup`
    are injectable so tests never touch the network."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    meta_path = DATA_DIR / "meta.json"
    meta = _load_json(meta_path, {})
    previous_errors: dict[str, str] = meta.get("last_errors") or {}

    all_changes: list[dict] = []
    # Start from the last known counts, so a register that fails this run
    # keeps showing its last known size instead of disappearing from meta.json.
    counts: dict[str, int] = dict(meta.get("record_counts") or {})
    register_status: dict[str, dict] = dict(meta.get("register_status") or {})
    errors: dict[str, str] = {}

    for register, code in SOURCES.items():
        status = dict(register_status.get(register) or {})
        try:
            rows = fetcher(code)
            validate_register_rows(register, rows)
            previous = load_previous(register)
            current = NORMALIZERS[register](rows)
            validate_record_count(register, len(previous), len(current))
        except Exception as exc:  # one register failing shouldn't kill the whole run
            errors[register] = _short_error(exc)
            status["error"] = errors[register]
            register_status[register] = status
            print(f"[warn] {register} ({code}) not updated, keeping previous snapshot: {errors[register]}", file=sys.stderr)
            continue

        if register == "casps":
            # AFM's own crypto register tends to list a Dutch CASP's new
            # service/authorisation before ESMA's slower, EU-wide export
            # does - fold it in here rather than as a separate register
            # (see merge_esma_and_afm_casps). AFM being unreachable
            # shouldn't fail the run - fall back to ESMA's data plus the
            # AFM-only records from the previous snapshot.
            try:
                afm_current = normalize_afm(afm_fetcher())
                if not afm_current:
                    raise SuspiciousDataError("AFM register parsed to 0 entities")
                current = merge_esma_and_afm_casps(current, afm_current, previous, gleif_lookup=gleif_lookup)
            except Exception as exc:
                errors["afm"] = _short_error(exc)
                print(f"[warn] failed to fetch/merge AFM register, keeping previous AFM-only records: {errors['afm']}", file=sys.stderr)
                # Still worth a GLEIF-by-name fallback for an ESMA LEI that's
                # malformed on its own - and "_raw_lei" must be stripped here
                # too, since it's scratch data that never reaches casps.json.
                current = [
                    {
                        **{k: v for k, v in rec.items() if k != "_raw_lei"},
                        "lei": _reconcile_lei(_raw_lei_of(rec), None, rec.get("name"),
                                              rec.get("head_office_country"), gleif_lookup=gleif_lookup),
                        "source": "esma",
                    }
                    for rec in current
                ]
                current += _carry_over_afm_records(current, previous)

        changes = diff_records(register, previous, current)
        all_changes.extend(changes)
        counts[register] = len(current)
        register_status[register] = {"last_success": now, "error": None}

        _write_json(DATA_DIR / f"{register}.json", {"register": register, "generated_at": now, "records": current})

        if changes:
            print(f"[info] {register}: {len(changes)} change(s), {len(current)} total record(s)")
        else:
            print(f"[info] {register}: no change ({len(current)} records)")

    if "casps" in errors and "afm" in previous_errors:
        # AFM is only fetched when ESMA's CASPs download worked, so it wasn't
        # tried this run - keep its earlier error rather than reporting it
        # as recovered.
        errors["afm"] = previous_errors["afm"]

    meta["last_checked"] = now
    meta["record_counts"] = {register: counts[register] for register in SOURCES if register in counts}
    meta["register_status"] = register_status
    if errors:
        meta["last_errors"] = errors
    else:
        meta.pop("last_errors", None)
    if all_changes:
        meta["last_change_at"] = now
    _write_json(meta_path, meta)

    changelog_path = HISTORY_DIR / "changelog.json"
    changelog = _load_json(changelog_path, [])
    for change in all_changes:
        changelog.append({**change, "timestamp": now})
    _write_json(changelog_path, changelog)

    print(f"[info] done - {len(all_changes)} total change(s) across all registers")

    # Every run rewrites each register's `generated_at` to "now", so a git
    # diff on data/ is never empty even when ESMA's actual content didn't
    # change - that's just freshness bookkeeping, not "new data". Expose the
    # real, record-level change count as GitHub Actions step outputs, so the
    # workflow only sends a Slack message for genuinely new results.
    #
    # The summary shows per-register COUNTS ("🆕 3 nieuwe CASPs"), not one line
    # per entity, so the message stays short however many records changed.
    # Which entities changed is one click away via the "Changelog"
    # button on the Slack message (see README.md's "Slack-meldingen" section).
    #
    # error_summary is only non-empty when the set of failing sources CHANGED
    # since the previous run (a new failure, or a recovery) - so a source that
    # stays broken for days gives one alert, not one every day.
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        summary_lines = summarize_changes_nl(all_changes)
        error_lines = summarize_error_changes_nl(previous_errors, errors)
        with open(github_output, "a", encoding="utf-8") as f:
            f.write(f"real_changes={len(all_changes)}\n")
            f.write("change_summary<<EOF\n")
            f.write("\n".join(summary_lines) + "\n")
            f.write("EOF\n")
            f.write("error_summary<<EOF\n")
            f.write("\n".join(error_lines) + "\n")
            f.write("EOF\n")

    esma_failures = [register for register in SOURCES if register in errors]
    if len(esma_failures) == len(SOURCES):
        return 1  # every single register failed - a real failure, not "no change"
    return 0


def summarize_changes_nl(all_changes: list[dict]) -> list[str]:
    """Per-register count lines for the Slack message, in REGISTER_PRIORITY
    order, e.g. "🆕 3 nieuwe CASPs". Registers without activity get no line."""
    type_emoji = {"added": "🆕", "changed": "✏️", "removed": "❌"}
    per_register = {register: {"added": 0, "changed": 0, "removed": 0} for register in REGISTER_PRIORITY}
    for c in all_changes:
        per_register[c["register"]][c["type"]] += 1

    lines = []
    for register in sorted(REGISTER_PRIORITY, key=REGISTER_PRIORITY.get):
        for change_type in ("added", "changed", "removed"):
            n = per_register[register][change_type]
            if n == 0:
                continue
            label = REGISTER_LABEL_SINGULAR_NL[register] if n == 1 else REGISTER_LABEL_PLURAL_NL[register]
            lines.append(f"{type_emoji[change_type]} {n} {CHANGE_TYPE_ADJECTIVE_NL[change_type]} {label}")
    return lines


def summarize_error_changes_nl(previous_errors: dict[str, str], errors: dict[str, str]) -> list[str]:
    """Slack lines for sources that started failing or recovered this run.
    Empty when nothing changed, so an ongoing failure is reported only once."""
    lines = []
    for source in sorted(errors.keys() - previous_errors.keys()):
        lines.append(f"⚠️ {SOURCE_LABEL_NL.get(source, source)} niet bijgewerkt: {errors[source]}")
    for source in sorted(previous_errors.keys() - errors.keys()):
        lines.append(f"✅ {SOURCE_LABEL_NL.get(source, source)} weer bijgewerkt")
    return lines


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
