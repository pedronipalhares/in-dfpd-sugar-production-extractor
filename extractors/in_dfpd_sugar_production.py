"""India official monthly sugar production from DFPD Food Bulletins.

The Department of Food & Public Distribution (DFPD) monthly Foodgrains
Bulletin carries a table titled ``MONTH-WISE PRODUCTION OF SUGAR``.  Values are
incremental monthly production in lakh tonnes, followed by a season total.
This extractor normalizes the table into one row per sugar-season month and
computes cumulative production.  Bulletin revisions are retained as distinct,
content-addressed vintages.

Official archive:
https://dfpd.gov.in/home/FoodGrainArchive?language=1

Output: IN_DFPD_SUGAR_PRODUCTION_MONTHLY_VINTAGES.csv
Operational outputs: IN_DFPD_SUGAR_PRODUCTION_ACQUISITION_STATUS.csv and
IN_DFPD_SUGAR_PRODUCTION_COVERAGE.csv.

DFPD's archive metadata and document storage have periodically fallen out of
sync.  ``DFPD_FOOD_BULLETIN_URL`` and ``DFPD_FOOD_BULLETIN_FILE`` therefore
support pinning an official document without weakening parser validation.
``DFPD_FOOD_BULLETIN_MANIFEST`` supports ordered official URL/file fallbacks.
"""

from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import pandas as pd
import pdfplumber
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from import_utils import get_datasets_dir, save_dataset  # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

ARCHIVE_LIST_URLS = (
    "https://dfpd.gov.in/home/FoodGrainArchive?language=1",
    "https://dfpd.gov.in/Home/FoodGrainArchiveList?language=1",
)
# The legacy FoodGrainArchive views now render their Download cells empty and
# stop at 2014 (plus one stray 2024 row).  Current bulletins are published
# through the Document Repository on /reports, whose listing partial is an
# AJAX POST keyed by report category.  "Food Grain Bulletin" is category 5.
REPORTS_PAGE_URL = "https://dfpd.gov.in/reports/en"
REPORTS_LIST_URL = "https://dfpd.gov.in/Home/SelectCategoryData"
REPORTS_CATEGORY_URL = "https://dfpd.gov.in/Home/BindCategryReport?languageId=1"
FOOD_GRAIN_BULLETIN_CATEGORY = "5"
BULLETIN_DOC_PATH = "foodbulletinuploaddocuments"
# Most recent official document indexed by DFPD/search as of implementation.
KNOWN_BULLETIN = (
    "2026-07",
    "https://dfpd.gov.in/WriteReadData/FoodBulletinUploadDocuments/"
    "de6e88e0-5f63-4878-94f4-9e2941ad4aed_"
    "Foodgrains%20Bulletin%20For%20July,%202026.pdf",
)
OUTPUT = "IN_DFPD_SUGAR_PRODUCTION_MONTHLY_VINTAGES.csv"
OUTPUT_ACQUISITION_STATUS = "IN_DFPD_SUGAR_PRODUCTION_ACQUISITION_STATUS.csv"
OUTPUT_COVERAGE = "IN_DFPD_SUGAR_PRODUCTION_COVERAGE.csv"
SOURCE = "Department of Food & Public Distribution Foodgrains Bulletin"
REQUEST_TIMEOUT = (20, 180)
MAX_DATA_AGE_DAYS = 120
MIN_SEASONS = 5

MONTHS = [10, 11, 12, 1, 2, 3, 4, 5, 6, 7, 8, 9]
MONTH_NAMES = {name.lower(): number for number, name in enumerate(calendar.month_name) if name}


@dataclass(frozen=True)
class Bulletin:
    publication_month: str
    source_url: str
    content: bytes
    retrieved_at_utc: str
    ingestion_method: str = "network"
    source_file_name: Optional[str] = None
    manifest_id: Optional[str] = None

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


def _session() -> requests.Session:
    retry = Retry(
        total=4,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST"),
    )
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.headers["User-Agent"] = "Mozilla/5.0 data-extratos/in_dfpd_sugar_production"
    return session


def _is_official_dfpd_url(url: str) -> bool:
    host = (urljoin(url, "/").split("/")[2] if "://" in url else "").lower()
    return host == "dfpd.gov.in" or host.endswith(".dfpd.gov.in")


def load_bulletin_manifest(path: Path) -> list[dict]:
    path = path.expanduser().resolve()
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = raw.get("bulletins", raw) if isinstance(raw, dict) else raw
    if not isinstance(entries, list) or not entries:
        raise RuntimeError("DFPD manifest must contain a non-empty bulletin list")
    normalized = []
    for index, item in enumerate(entries):
        if not isinstance(item, dict):
            raise RuntimeError(f"DFPD manifest entry {index} is not an object")
        month = str(item.get("publication_month", "")).strip()
        if not re.fullmatch(r"20\d{2}-(?:0[1-9]|1[0-2])", month):
            raise RuntimeError(f"Invalid DFPD publication_month {month!r}")
        source_url = str(item.get("source_url", "")).strip()
        if not source_url or not _is_official_dfpd_url(source_url):
            raise RuntimeError(f"DFPD manifest {month} requires an official dfpd.gov.in URL")
        file_value = str(item.get("file", "")).strip()
        file_path = None
        if file_value:
            candidate = Path(file_value).expanduser()
            file_path = (candidate if candidate.is_absolute() else path.parent / candidate).resolve()
        manifest_id = str(item.get("id", "")).strip() or hashlib.sha256(
            f"{month}|{source_url}|{file_value}".encode("utf-8")
        ).hexdigest()[:20]
        normalized.append({
            "manifest_id": manifest_id, "publication_month": month,
            "source_url": source_url, "file_path": file_path,
        })
    return sorted(normalized, key=lambda item: item["publication_month"], reverse=True)


def _publication_month(value: str) -> Optional[str]:
    lowered = value.lower().replace("%20", " ").replace("%2c", ",")
    for name, month in MONTH_NAMES.items():
        match = re.search(rf"\b{name}\b[^\d]{{0,8}}(20\d{{2}})", lowered)
        if match:
            return f"{int(match.group(1)):04d}-{month:02d}"
    match = re.search(r"(?<!\d)(20\d{2})[-_/](0?[1-9]|1[0-2])(?!\d)", lowered)
    return f"{int(match.group(1)):04d}-{int(match.group(2)):02d}" if match else None


def parse_archive_links(html: str, base_url: str) -> list[tuple[str, str]]:
    """Extract dated Food Bulletin PDF links from either official archive view."""
    soup = BeautifulSoup(html, "html.parser")
    found = {}
    for row in soup.select("tr"):
        text = row.get_text(" ", strip=True)
        link = row.select_one("a[href*='.pdf'], a[href*='.PDF']")
        if link is None:
            continue
        if "foodbulletin" not in text.lower().replace(" ", "") and "foodgrain bulletin" not in text.lower():
            continue
        href = urljoin(base_url, str(link.get("href")))
        if not _is_official_dfpd_url(href):
            continue
        month = _publication_month(f"{text} {href}")
        if month:
            found[href] = month
    return sorted(((month, url) for url, month in found.items()), reverse=True)


def parse_report_links(html: str, base_url: str) -> list[tuple[str, str]]:
    """Extract dated Food Bulletin PDFs from the Document Repository listing.

    Rows look like ``1 | July, 2026 | 13 Aug 2026 | Download`` with the PDF
    href under ``/WriteReadData/FoodBulletinUploadDocuments/``.  The month is
    taken from the title cell first because the upload-date cell carries a
    different (abbreviated) month that must not win.
    """
    soup = BeautifulSoup(html, "html.parser")
    found = {}
    for link in soup.select("a[href]"):
        href_raw = str(link.get("href") or "")
        if BULLETIN_DOC_PATH not in href_raw.lower():
            continue
        href = urljoin(base_url, requests.utils.requote_uri(href_raw))
        if not _is_official_dfpd_url(href) or not href.lower().split("?")[0].endswith(".pdf"):
            continue
        row = link.find_parent("tr")
        cells = [cell.get_text(" ", strip=True) for cell in row.select("td")] if row else []
        title = cells[1] if len(cells) > 1 else ""
        month = (
            _publication_month(title)
            or _publication_month(str(link.get("title") or ""))
            or _publication_month(href_raw)
        )
        if month:
            found[href] = month
    return sorted(((month, url) for url, month in found.items()), reverse=True)


def fetch_report_bulletin_links(session: requests.Session) -> list[tuple[str, str]]:
    """Ask the Document Repository for every published Food Grain Bulletin."""
    response = session.post(
        REPORTS_LIST_URL,
        files={
            "SelectCategory": (None, FOOD_GRAIN_BULLETIN_CATEGORY),
            "languageId": (None, "1"),
            "selectedCategoryID": (None, ""),
        },
        headers={"X-Requested-With": "XMLHttpRequest", "Referer": REPORTS_PAGE_URL},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return parse_report_links(response.text, REPORTS_LIST_URL)


def parse_archive_metadata_months(html: str) -> list[str]:
    """Read advertised bulletin months even when DFPD omits download links."""
    soup = BeautifulSoup(html, "html.parser")
    months = set()
    for row in soup.select("tr"):
        month = _publication_month(row.get_text(" ", strip=True))
        if month:
            months.add(month)
    return sorted(months, reverse=True)


def inspect_archive_status(session: requests.Session) -> dict:
    months, links, errors = set(), set(), []
    try:
        repository = fetch_report_bulletin_links(session)
        links.update(repository)
        months.update(month for month, _ in repository)
    except (requests.RequestException, RuntimeError) as exc:
        errors.append(f"{REPORTS_LIST_URL}: {exc}")
    for url in ARCHIVE_LIST_URLS:
        try:
            response = session.get(url, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            months.update(parse_archive_metadata_months(response.text))
            links.update(parse_archive_links(response.text, url))
        except requests.RequestException as exc:
            errors.append(f"{url}: {exc}")
    return {
        "archive_latest_listed_month": max(months) if months else None,
        "archive_document_link_count": len(links),
        "archive_inspection_error": "; ".join(errors[:3]) or None,
    }


def _publication_age_days(month: str, today: Optional[dt.date] = None) -> Optional[int]:
    if not re.fullmatch(r"20\d{2}-(?:0[1-9]|1[0-2])", str(month)):
        return None
    today = today or dt.date.today()
    year, number = map(int, month.split("-"))
    month_end = dt.date(year, number, calendar.monthrange(year, number)[1])
    return (today - month_end).days


def discover_bulletins(session: requests.Session) -> list[tuple[str, str]]:
    entries = [KNOWN_BULLETIN]
    try:
        entries.extend(fetch_report_bulletin_links(session))
    except (requests.RequestException, RuntimeError) as exc:
        logger.warning("Could not read DFPD document repository %s: %s", REPORTS_LIST_URL, exc)
    for archive_url in ARCHIVE_LIST_URLS:
        try:
            response = session.get(archive_url, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            entries.extend(parse_archive_links(response.text, archive_url))
        except requests.RequestException as exc:
            logger.warning("Could not read DFPD archive %s: %s", archive_url, exc)
    return sorted(set(entries), reverse=True)


def _read_pdf_text(content: bytes) -> str:
    if not content.startswith(b"%PDF"):
        raise RuntimeError("DFPD response is not a PDF")
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    except Exception as exc:
        raise RuntimeError(f"Could not read DFPD Food Bulletin PDF: {exc}") from exc
    if "MONTH-WISE PRODUCTION OF SUGAR" not in text.upper():
        raise RuntimeError("DFPD PDF lacks the month-wise sugar production table")
    return text


def fetch_latest_bulletin(session: Optional[requests.Session] = None) -> tuple[Bulletin, str]:
    session = session or _session()
    retrieved = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    pinned_file = os.getenv("DFPD_FOOD_BULLETIN_FILE", "").strip()
    pinned_text = os.getenv("DFPD_FOOD_BULLETIN_TEXT_FILE", "").strip()
    pinned_month = os.getenv("DFPD_FOOD_BULLETIN_MONTH", "").strip()
    pinned_source_url = os.getenv("DFPD_FOOD_BULLETIN_SOURCE_URL", "").strip()
    if pinned_text:
        path = Path(pinned_text)
        month = pinned_month or _publication_month(path.name)
        if not month:
            raise RuntimeError("DFPD_FOOD_BULLETIN_MONTH is required for a text fixture")
        text = path.read_text(encoding="utf-8")
        pseudo = text.encode("utf-8")
        return Bulletin(
            month, pinned_source_url or path.resolve().as_uri(), pseudo, retrieved,
            ingestion_method="text_fixture", source_file_name=path.name,
        ), text
    if pinned_file:
        path = Path(pinned_file)
        month = pinned_month or _publication_month(path.name)
        if not month:
            raise RuntimeError("Could not infer publication month from pinned DFPD file")
        content = path.read_bytes()
        source_url = pinned_source_url or path.resolve().as_uri()
        bulletin = Bulletin(
            month, source_url, content, retrieved,
            ingestion_method="manual_file", source_file_name=path.name,
        )
        return bulletin, _read_pdf_text(content)

    manifest_value = os.getenv("DFPD_FOOD_BULLETIN_MANIFEST", "").strip()
    if manifest_value:
        failures = []
        for entry in load_bulletin_manifest(Path(manifest_value)):
            try:
                if entry["file_path"] is not None:
                    if not entry["file_path"].is_file():
                        raise RuntimeError(f"manual official PDF is missing: {entry['file_path']}")
                    content = entry["file_path"].read_bytes()
                    method = "manifest_file"
                    file_name = entry["file_path"].name
                else:
                    response = session.get(entry["source_url"], timeout=REQUEST_TIMEOUT)
                    response.raise_for_status()
                    content = response.content
                    method = "manifest_url"
                    file_name = None
                bulletin = Bulletin(
                    entry["publication_month"], entry["source_url"], content, retrieved,
                    ingestion_method=method, source_file_name=file_name,
                    manifest_id=entry["manifest_id"],
                )
                return bulletin, _read_pdf_text(content)
            except (OSError, requests.RequestException, RuntimeError) as exc:
                failures.append(f"{entry['publication_month']} {entry['source_url']}: {exc}")
        raise RuntimeError("No usable DFPD manifest bulletin: " + "; ".join(failures[:8]))

    pinned_url = os.getenv("DFPD_FOOD_BULLETIN_URL", "").strip()
    candidates = []
    if pinned_url:
        month = pinned_month or _publication_month(pinned_url)
        if not month:
            raise RuntimeError("DFPD_FOOD_BULLETIN_MONTH is required for pinned URL")
        candidates.append((month, pinned_url))
    else:
        # A broken archive can retain scores of dead legacy links.  The five
        # newest are sufficient to tolerate a few bad uploads without turning
        # one workflow run into a long 404 crawl.
        candidates = discover_bulletins(session)[:12]
    failures = []
    for month, url in candidates:
        try:
            response = session.get(url, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            bulletin = Bulletin(month, response.url, response.content, retrieved)
            return bulletin, _read_pdf_text(response.content)
        except (requests.RequestException, RuntimeError) as exc:
            failures.append(f"{month} {url}: {exc}")
            if pinned_url:
                break
    raise RuntimeError("No usable DFPD Food Bulletin: " + "; ".join(failures[:4]))


def _month_date(season_start: int, position: int) -> dt.date:
    month = MONTHS[position]
    year = season_start if month >= 10 else season_start + 1
    return dt.date(year, month, calendar.monthrange(year, month)[1])


def parse_sugar_table(
    text: str,
    *,
    publication_month: str,
    source_url: str,
    retrieved_at_utc: str,
    source_sha256: str,
    ingestion_method: str = "network",
    source_file_name: Optional[str] = None,
) -> pd.DataFrame:
    """Normalize the final month-wise sugar table occurrence in a bulletin."""
    upper = text.upper()
    marker = "MONTH-WISE PRODUCTION OF SUGAR"
    start = upper.rfind(marker)
    if start < 0:
        raise RuntimeError("DFPD text lacks MONTH-WISE PRODUCTION OF SUGAR")
    block = text[start:]
    end = re.search(r"SOURCE\s*:\s*SUGAR\s+STAT", block, flags=re.IGNORECASE)
    if end:
        block = block[:end.end()]
    season_matches = list(re.finditer(r"\b(20\d{2})-(\d{2})(\s*\(P\))?", block, flags=re.I))
    if not season_matches:
        raise RuntimeError("No sugar seasons found in DFPD table")
    parsed = []
    for index, match in enumerate(season_matches):
        body_end = season_matches[index + 1].start() if index + 1 < len(season_matches) else len(block)
        body = block[match.end():body_end]
        values = [float(value) for value in re.findall(r"(?<![\d-])\d+(?:\.\d+)?", body)]
        # Ignore season labels accidentally captured from following footnotes;
        # a valid row contains 1-12 month values plus its total.
        if len(values) < 2 or len(values) > 13:
            continue
        season_start = int(match.group(1))
        season = f"{season_start}-{str(season_start + 1)[-2:]}"
        monthly, official_total = values[:-1], values[-1]
        if len(monthly) > 12 or abs(sum(monthly) - official_total) > 0.25:
            raise RuntimeError(
                f"DFPD {season} monthly values do not reconcile to total: "
                f"{sum(monthly):.2f} vs {official_total:.2f} lakh t"
            )
        parsed.append((season_start, season, bool(match.group(3)), monthly, official_total))
    if not parsed:
        raise RuntimeError("No valid DFPD sugar production rows parsed")
    newest_season = max(item[0] for item in parsed)
    bulletin_end = dt.date(
        int(publication_month[:4]), int(publication_month[5:]),
        calendar.monthrange(int(publication_month[:4]), int(publication_month[5:]))[1],
    )
    rows = []
    for season_start, season, provisional_marker, monthly, official_total in parsed:
        cumulative = 0.0
        for position, incremental in enumerate(monthly):
            cumulative += incremental
            month_end = _month_date(season_start, position)
            rows.append({
                "season": season,
                "season_start_year": season_start,
                "season_month": position + 1,
                "production_month": month_end.strftime("%Y-%m"),
                "as_of_date": month_end.isoformat(),
                "sugar_production_incremental_lakh_t": incremental,
                "sugar_production_incremental_mt": incremental / 10.0,
                "sugar_production_cumulative_lakh_t": cumulative,
                "sugar_production_cumulative_mt": cumulative / 10.0,
                "official_reported_total_lakh_t": official_total,
                "official_reported_total_mt": official_total / 10.0,
                "is_provisional": provisional_marker or season_start == newest_season,
                "bulletin_month": publication_month,
                "bulletin_date": bulletin_end.isoformat(),
                "retrieved_at_utc": retrieved_at_utc,
                "vintage_utc": retrieved_at_utc,
                "source": SOURCE,
                "source_url": source_url,
                "source_sha256": source_sha256,
                "ingestion_method": ingestion_method,
                "source_file_name": source_file_name,
            })
    return pd.DataFrame(rows).sort_values(["season_start_year", "season_month"]).reset_index(drop=True)


def validate_monthly(
    frame: pd.DataFrame,
    *,
    today: Optional[dt.date] = None,
    minimum_seasons: int = MIN_SEASONS,
    max_age_days: int = MAX_DATA_AGE_DAYS,
) -> None:
    errors = []
    today = today or dt.date.today()
    if frame["season"].nunique() < minimum_seasons:
        errors.append(f"only {frame['season'].nunique()} seasons parsed")
    if frame.duplicated(["season", "season_month"]).any():
        errors.append("duplicate season-month rows")
    if (frame["sugar_production_incremental_lakh_t"] < 0).any():
        errors.append("negative monthly production")
    for season, group in frame.groupby("season"):
        group = group.sort_values("season_month")
        if group["season_month"].tolist() != list(range(1, len(group) + 1)):
            errors.append(f"{season} has a month gap")
        total = group["sugar_production_incremental_lakh_t"].sum()
        official = group["official_reported_total_lakh_t"].iloc[0]
        if abs(total - official) > 0.25:
            errors.append(f"{season} total does not reconcile")
    newest = frame.loc[frame["season_start_year"] == frame["season_start_year"].max()]
    latest_data = dt.date.fromisoformat(newest["as_of_date"].max())
    age = (today - latest_data).days
    if age < -1 or age > max_age_days:
        errors.append(f"latest DFPD sugar month ends {latest_data}, stale/future by {age} days")
    if errors:
        raise RuntimeError("DFPD sugar validation failed: " + "; ".join(errors))


def append_vintages(new: pd.DataFrame) -> pd.DataFrame:
    path = get_datasets_dir() / OUTPUT
    frames = [new]
    if path.exists():
        old = pd.read_csv(path)
        missing = set(new.columns) - set(old.columns)
        if missing:
            raise RuntimeError(f"Existing {OUTPUT} lacks new columns {sorted(missing)}")
        frames.insert(0, old.reindex(columns=new.columns))
    combined = pd.concat(frames, ignore_index=True)
    keys = ["season", "production_month", "bulletin_month", "source_sha256"]
    return combined.drop_duplicates(keys, keep="last").sort_values(
        ["season_start_year", "season_month", "bulletin_month", "vintage_utc"]
    ).reset_index(drop=True)


def _append_status(row: dict) -> pd.DataFrame:
    new = pd.DataFrame([row])
    path = get_datasets_dir() / OUTPUT_ACQUISITION_STATUS
    frames = [new]
    if path.exists():
        frames.insert(0, pd.read_csv(path).reindex(columns=new.columns))
    return pd.concat(frames, ignore_index=True).drop_duplicates(
        ["attempted_at_utc", "publication_month", "status", "source_url"], keep="last"
    ).sort_values("attempted_at_utc").reset_index(drop=True)


def build_coverage(monthly: pd.DataFrame, status: pd.DataFrame) -> pd.DataFrame:
    """Build calendar-year coverage and manifest/discovery gap indicators."""
    years = set()
    if not monthly.empty:
        years.update(pd.to_numeric(monthly["bulletin_month"].astype(str).str[:4], errors="coerce").dropna().astype(int))
    if not status.empty:
        years.update(pd.to_numeric(status["publication_month"].astype(str).str[:4], errors="coerce").dropna().astype(int))
    rows = []
    for year in sorted(years):
        data = monthly[monthly["bulletin_month"].astype(str).str.startswith(f"{year}-")] if not monthly.empty else pd.DataFrame()
        attempts = status[status["publication_month"].astype(str).str.startswith(f"{year}-")] if not status.empty else pd.DataFrame()
        bulletins = sorted(data["bulletin_month"].dropna().astype(str).unique()) if not data.empty else []
        attempted_months = sorted(attempts["publication_month"].dropna().astype(str).unique()) if not attempts.empty else []
        production_months = sorted(data["production_month"].dropna().astype(str).unique()) if not data.empty else []
        missing = sorted(set(attempted_months) - set(bulletins))
        latest = attempts.sort_values("attempted_at_utc").iloc[-1] if not attempts.empty else None
        rows.append({
            "calendar_year": year,
            "attempted_bulletin_months": len(attempted_months),
            "attempt_count": len(attempts),
            "successful_attempts": int((attempts["status"] == "success").sum()) if not attempts.empty else 0,
            "failed_attempts": int((attempts["status"] == "failed").sum()) if not attempts.empty else 0,
            "dataset_bulletins": len(bulletins),
            "first_bulletin_month": bulletins[0] if bulletins else None,
            "latest_bulletin_month": bulletins[-1] if bulletins else None,
            "production_month_count": len(production_months),
            "first_production_month": production_months[0] if production_months else None,
            "latest_production_month": production_months[-1] if production_months else None,
            "missing_attempted_bulletins": len(missing),
            "missing_bulletin_months": "|".join(missing),
            "latest_acquisition_status": latest["status"] if latest is not None else None,
            "latest_failure_stage": latest.get("failure_stage") if latest is not None else None,
            "latest_publication_status": latest.get("publication_status") if latest is not None else None,
            "archive_latest_listed_month": latest.get("archive_latest_listed_month") if latest is not None else None,
            "latest_attempted_at_utc": latest["attempted_at_utc"] if latest is not None else None,
        })
    return pd.DataFrame(rows)


def main() -> int:
    attempted = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    bulletin = None
    parsed = None
    monthly_path = get_datasets_dir() / OUTPUT
    try:
        bulletin, text = fetch_latest_bulletin()
        parsed = parse_sugar_table(
            text,
            publication_month=bulletin.publication_month,
            source_url=bulletin.source_url,
            retrieved_at_utc=bulletin.retrieved_at_utc,
            source_sha256=bulletin.sha256,
            ingestion_method=bulletin.ingestion_method,
            source_file_name=bulletin.source_file_name,
        )
        validate_monthly(parsed)
        monthly = append_vintages(parsed)
        numeric = monthly.select_dtypes(include="number").columns
        monthly[numeric] = monthly[numeric].round(4)
        save_dataset(monthly, OUTPUT)
        status_row = {
            "attempted_at_utc": attempted, "status": "success", "error": None,
            "failure_stage": None,
            "publication_month": bulletin.publication_month,
            "publication_age_days": _publication_age_days(bulletin.publication_month),
            "publication_status": (
                "current" if (_publication_age_days(bulletin.publication_month) or 0) <= MAX_DATA_AGE_DAYS
                else "stale"
            ),
            "source_url": bulletin.source_url, "source_file_name": bulletin.source_file_name,
            "acquisition_method": bulletin.ingestion_method,
            "manifest_id": bulletin.manifest_id, "source_sha256": bulletin.sha256,
            "parsed_rows": len(parsed), "parsed_seasons": parsed["season"].nunique(),
            "latest_production_month": parsed["production_month"].max(),
            "archive_latest_listed_month": None, "archive_document_link_count": None,
            "archive_inspection_error": None,
        }
        status = _append_status(status_row)
        save_dataset(status, OUTPUT_ACQUISITION_STATUS)
        save_dataset(build_coverage(monthly, status), OUTPUT_COVERAGE)
        logger.info(
            "Saved DFPD monthly sugar through %s from bulletin %s (%d rows)",
            monthly["as_of_date"].max(), bulletin.publication_month, len(monthly),
        )
        return 0
    except Exception as exc:
        publication_month = (
            bulletin.publication_month if bulletin else
            os.getenv("DFPD_FOOD_BULLETIN_MONTH", "").strip() or KNOWN_BULLETIN[0]
        )
        source_url = (
            bulletin.source_url if bulletin else
            os.getenv("DFPD_FOOD_BULLETIN_URL", "").strip() or KNOWN_BULLETIN[1]
        )
        archive = inspect_archive_status(_session())
        candidate_age = _publication_age_days(publication_month)
        failure_stage = (
            "acquisition" if bulletin is None else
            "freshness_validation" if "stale/future" in str(exc) else
            "parse_or_validation"
        )
        status = _append_status({
            "attempted_at_utc": attempted, "status": "failed", "error": str(exc),
            "failure_stage": failure_stage,
            "publication_month": publication_month, "source_url": source_url,
            "publication_age_days": candidate_age,
            "publication_status": (
                "stale_official_candidate_unavailable"
                if bulletin is None and candidate_age is not None and candidate_age > MAX_DATA_AGE_DAYS
                else "official_candidate_unavailable" if bulletin is None
                else "stale_official_document" if candidate_age is not None and candidate_age > MAX_DATA_AGE_DAYS
                else "document_rejected"
            ),
            "source_file_name": bulletin.source_file_name if bulletin else None,
            "acquisition_method": bulletin.ingestion_method if bulletin else "official_discovery",
            "manifest_id": bulletin.manifest_id if bulletin else None,
            "source_sha256": bulletin.sha256 if bulletin else None,
            "parsed_rows": len(parsed) if parsed is not None else 0,
            "parsed_seasons": parsed["season"].nunique() if parsed is not None else 0,
            "latest_production_month": parsed["production_month"].max() if parsed is not None else None,
            **archive,
        })
        save_dataset(status, OUTPUT_ACQUISITION_STATUS)
        existing = pd.read_csv(monthly_path) if monthly_path.exists() else pd.DataFrame()
        save_dataset(build_coverage(existing, status), OUTPUT_COVERAGE)
        raise


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        logger.exception("DFPD sugar production extraction failed: %s", exc)
        raise SystemExit(1)
