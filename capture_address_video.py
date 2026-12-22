#!/usr/bin/env python3
"""capture_address_video.py - record the QWFV postal-address entry on Magento.

For every company in the PostgreSQL database that has no video yet:

1. ensure postcode/city/street/house_no are present (Impressum/DeepSeek
   fallback when something is missing);
2. open the company shop, add a product to the cart and reach the checkout
   shipping-address form (deterministic Playwright);
3. start ``page.screencast`` only when the address form is visible, with
   ``show_actions(cursor="pointer")`` so the mouse and clicks are recorded;
4. set country = Deutschland, enter the postcode, check whether QWFV
   auto-filled the city, otherwise type the city letter by letter and click
   the matching suggestion; do the same for the street and append the house
   number;
5. stop the recording, upload it through the web service's ``POST /upload``
   and write a per-company results JSON.

The browser is always a headed Playwright Chromium launched with
``launch_persistent_context`` and the unpacked QWFV extension.  No secrets are
hard-coded: DB settings and ``DEEPSEEK_API_KEY`` come from the environment or
``--env-file``.

Usage::

    python capture_address_video.py --company "ACME GmbH" --limit 1
    python capture_address_video.py --limit 5 --output address_results.json
    python capture_address_video.py --check-extension
    python capture_address_video.py --dry-run --limit 3

The extension zip is not committed.  Install it first::

    curl -L -o qwfv.zip https://download.qaddress.com/test/qwfv-integration-chrome-extension-1.0.0.zip
    unzip qwfv.zip -d extensions/qwfv-integration-chrome-extension-1.0.0
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from urllib.parse import unquote, urlsplit
import re
import shutil
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import address_entry
import checkout_flow
import requests

import companies
import deepseek_client
import enrich_companies
import impressum
import video_client

LOG = logging.getLogger("capture_address")

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_EXTENSION_DIR = PROJECT_DIR / "extensions" / "qwfv-integration-chrome-extension-1.0.0"
DEFAULT_PROFILE_DIR = Path(".chrome-profile")
DEFAULT_VIDEO_DIR = Path("address_videos")
DEFAULT_OUTPUT = Path("address_results.json")
DEFAULT_SERVER = "http://localhost:8000"
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
DEFAULT_LETTER_DELAY_MS = 600
DEFAULT_AUTOFILL_TIMEOUT = 8.0
DEFAULT_CHECKOUT_TIMEOUT = 60.0
DEFAULT_RECORD_HOLD_MS = 800
DEFAULT_COUNTRY = "DE"
DEFAULT_COUNTRY_LABEL = "Deutschland"
DEFAULT_GUEST_EMAIL = "guest@example.com"

EXTENSION_DOWNLOAD_URL = (
    "https://download.qaddress.com/test/qwfv-integration-chrome-extension-1.0.0.zip"
)

RESULT_ERROR_STATUSES = {
    "checkout_failed",
    "recording_failed",
    "upload_failed",
    "extension_inactive",
    "navigation_failed",
    "add_to_cart_failed",
    "login_required",
    "platform_mismatch",
    "cloudflare_blocked",
    "error",
}

@dataclass
class AddressEntryResult:
    country: str



class ConfigError(RuntimeError):
    """Bad CLI/environment/setup configuration."""


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value in (None, ""):
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value in (None, ""):
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number") from None
    if number <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return number


def _letter_delay(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number of milliseconds") from None
    if not 500 <= number <= 700:
        raise argparse.ArgumentTypeError("must be between 500 and 700 ms (recording contract)")
    return number


def _positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if number <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Record the QWFV postal-address entry on Magento checkouts.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--company", default=None, help="process only this exact company_name")
    parser.add_argument("--limit", type=_positive_int, default=None, help="max companies")
    parser.add_argument(
        "--extension-dir",
        default=_env("QWFV_EXTENSION_DIR", str(DEFAULT_EXTENSION_DIR)),
        help="unpacked QWFV extension folder (must contain manifest.json)",
    )
    parser.add_argument(
        "--profile-dir",
        default=_env("QWFV_PROFILE_DIR", str(DEFAULT_PROFILE_DIR)),
        help="persistent Chrome profile directory",
    )
    parser.add_argument(
        "--server",
        default=_env("QWFV_SERVER", DEFAULT_SERVER),
        help="web-service base URL",
    )
    parser.add_argument(
        "--proxy",
        default=_env("QWFV_PROXY", ""),
        help="optional HTTP(S)/SOCKS proxy for the shop and Impressum requests",
    )
    parser.add_argument(
        "--video-dir",
        default=_env("QWFV_VIDEO_DIR", str(DEFAULT_VIDEO_DIR)),
        help="where the .webm recordings are written",
    )
    parser.add_argument(
        "--output",
        default=_env("QWFV_OUTPUT", str(DEFAULT_OUTPUT)),
        help="per-company results JSON",
    )
    parser.add_argument(
        "--width",
        type=_positive_int,
        default=_env_int("QWFV_WIDTH", DEFAULT_WIDTH),
        help="recorded viewport width",
    )
    parser.add_argument(
        "--height",
        type=_positive_int,
        default=_env_int("QWFV_HEIGHT", DEFAULT_HEIGHT),
        help="recorded viewport height",
    )
    parser.add_argument(
        "--letter-delay-ms",
        type=_letter_delay,
        default=_env_int("QWFV_LETTER_DELAY_MS", DEFAULT_LETTER_DELAY_MS),
        help="pause after every typed letter (500-700 ms)",
    )
    parser.add_argument(
        "--autofill-timeout",
        type=_positive_float,
        default=_env_float("QWFV_AUTOFILL_TIMEOUT", DEFAULT_AUTOFILL_TIMEOUT),
        help="seconds to wait for the city autofill after the postcode",
    )
    parser.add_argument(
        "--checkout-timeout",
        type=_positive_float,
        default=_env_float("QWFV_CHECKOUT_TIMEOUT", DEFAULT_CHECKOUT_TIMEOUT),
        help="seconds to wait for the checkout address form",
    )
    parser.add_argument(
        "--record-hold-ms",
        type=_positive_int,
        default=_env_int("QWFV_RECORD_HOLD_MS", DEFAULT_RECORD_HOLD_MS),
        help="hold the final filled form on camera before stopping",
    )
    parser.add_argument(
        "--country",
        default=_env("QWFV_COUNTRY", DEFAULT_COUNTRY),
        help="country value to select before address entry",
    )
    parser.add_argument(
        "--country-label",
        default=_env("QWFV_COUNTRY_LABEL", DEFAULT_COUNTRY_LABEL),
        help="country label used when the control is not a <select>",
    )
    parser.add_argument(
        "--guest-email",
        default=_env("QWFV_GUEST_EMAIL", DEFAULT_GUEST_EMAIL),
        help="email used only if the shop hides the address form behind a guest step",
    )
    parser.add_argument(
        "--suggestion-selector",
        action="append",
        default=None,
        help="additional suggestion option selector (may be repeated)",
    )
    parser.add_argument("--stop-on-first", action="store_true", help="stop after the first successful video")
    parser.add_argument("--force", action="store_true", help="include companies that already have a video")
    parser.add_argument("--dry-run", action="store_true", help="resolve addresses only; no browser/DB writes/upload")
    parser.add_argument("--no-upload", action="store_true", help="record but do not upload to the web service")
    parser.add_argument(
        "--allow-manual-fallback",
        action="store_true",
        help="record even if QWFV did not mark the form (default: skip with extension_inactive)",
    )
    parser.add_argument(
        "--fresh-profile",
        action="store_true",
        help="delete the Chrome profile before launching (clean extension/cookie state)",
    )
    parser.add_argument(
        "--check-extension",
        action="store_true",
        help="validate the extension folder and print the profile extension id, then exit",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="dotenv file loaded before defaults are evaluated",
    )
    parser.add_argument(
        "--log-level",
        default=_env("QWFV_LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
    )
    return parser


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    argv = list(sys.argv[1:] if argv is None else argv)

    # Load .env before argparse reads environment defaults.
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=None)
    pre_args, _ = pre.parse_known_args(argv)
    env_file = pre_args.env_file if pre_args.env_file is not None else ".env"
    env_path = Path(env_file).expanduser()
    if pre_args.env_file is not None and not env_path.is_file():
        raise ConfigError("env file not found: %s" % env_path)
    if env_path.is_file():
        deepseek_client.load_env_file(env_path)

    parser = build_parser()
    args = parser.parse_args(argv)
    args.env_file = str(env_path)

    server = str(args.server or "").strip().rstrip("/")
    if not server.startswith(("http://", "https://")):
        parser.error("--server must be an http(s) URL")
    args.server = server
    proxy = str(args.proxy or "").strip()
    if proxy and "://" not in proxy:
        proxy = "http://" + proxy
    args.proxy = proxy

    args.extension_dir = str(Path(args.extension_dir).expanduser())
    args.profile_dir = str(Path(args.profile_dir).expanduser())
    args.video_dir = str(Path(args.video_dir).expanduser())
    args.output = str(Path(args.output).expanduser())
    args.suggestion_selectors = list(
        args.suggestion_selector or address_entry.DEFAULT_SUGGESTION_SELECTORS
    )
    # argparse only validates values supplied on the command line, not the
    # environment defaults; enforce the 500-700 ms range here too.
    if not 500 <= int(args.letter_delay_ms) <= 700:
        parser.error("--letter-delay-ms / QWFV_LETTER_DELAY_MS must be 500-700 ms")
    if int(args.width) <= 0 or int(args.height) <= 0:
        parser.error("--width/--height must be positive")
    if not args.check_extension and not args.dry_run:
        # Validate the extension early, before the DB/browser work.
        validate_extension_dir(args.extension_dir)
    return args


def validate_extension_dir(path: str) -> Dict[str, Any]:
    """Ensure the unpacked extension folder contains a usable manifest."""
    extension_dir = Path(path).expanduser().resolve()
    manifest_path = extension_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ConfigError(
            "QWFV extension not found at %s (manifest.json missing).\n"
            "Download and unpack it first:\n"
            "  curl -L -o qwfv.zip %s\n"
            "  mkdir -p %s\n"
            "  unzip -o qwfv.zip -d %s"
            % (extension_dir, EXTENSION_DOWNLOAD_URL, extension_dir, extension_dir)
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError("cannot read %s: %s" % (manifest_path, exc)) from exc
    scripts = manifest.get("content_scripts") or []
    if not scripts:
        raise ConfigError("%s has no content_scripts; is this the QWFV extension?" % manifest_path)
    return manifest


def read_extension_id_from_profile(
    profile_dir: Path, extension_dir: Path, timeout_s: float = 5.0
) -> Optional[str]:
    """Read the unpacked extension id from Chromium's Preferences.

    QWFV 1.0.0 is content-script-only (no background worker), so
    ``context.service_workers`` stays empty.  Chromium still records the
    load-unpacked extension id and path in ``Default/Preferences``; this is the
    non-fake way to prove the extension was loaded.
    """
    wanted = extension_dir.expanduser().resolve()
    deadline = time.monotonic() + max(0.0, timeout_s)
    candidates = (
        profile_dir / "Default" / "Preferences",
        profile_dir / "Preferences",
        profile_dir / "Default" / "Secure Preferences",
    )
    while True:
        for preferences in candidates:
            try:
                if not preferences.is_file():
                    continue
                data = json.loads(preferences.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            settings = ((data.get("extensions") or {}).get("settings") or {})
            if not isinstance(settings, dict):
                continue
            for extension_id, entry in settings.items():
                if not isinstance(entry, dict):
                    continue
                raw_path = entry.get("path")
                if not raw_path:
                    continue
                try:
                    if Path(raw_path).expanduser().resolve() == wanted:
                        return str(extension_id)
                except (OSError, RuntimeError):
                    continue
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)


@dataclass
class ExtensionInfo:
    directory: str
    manifest_version: Any = None
    extension_id: Optional[str] = None
    source: str = "none"
    service_worker_url: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "directory": self.directory,
            "manifest_version": self.manifest_version,
            "extension_id": self.extension_id,
            "source": self.source,
            "service_worker_url": self.service_worker_url,
        }


def detect_extension(context: Any, args: argparse.Namespace, manifest: Mapping[str, Any]) -> ExtensionInfo:
    info = ExtensionInfo(
        directory=str(Path(args.extension_dir).resolve()),
        manifest_version=manifest.get("manifest_version"),
    )
    try:
        workers = list(context.service_workers)
    except Exception:  # noqa: BLE001
        workers = []
    if workers:
        info.service_worker_url = str(workers[0].url)
        try:
            info.extension_id = info.service_worker_url.split("/")[2]
        except IndexError:
            info.extension_id = None
        info.source = "service_worker"
        return info

    extension_id = read_extension_id_from_profile(
        Path(args.profile_dir), Path(args.extension_dir), timeout_s=5.0
    )
    if extension_id:
        info.extension_id = extension_id
        info.source = "profile_preferences"
        LOG.info("QWFV extension id %s (profile preferences)", extension_id)
    else:
        info.source = "not_detected"
        LOG.warning(
            "QWFV extension id not detected; the content-script marker will be "
            "checked on the checkout form"
        )
    return info


def playwright_proxy(proxy_url: str) -> Optional[Dict[str, Any]]:
    """Convert an HTTP(S)/SOCKS proxy URL into Playwright's proxy object."""
    if not proxy_url:
        return None
    parts = urlsplit(proxy_url)
    if parts.scheme not in ("http", "https", "socks4", "socks5"):
        raise ConfigError("unsupported proxy scheme: %s" % parts.scheme)
    if not parts.hostname or not parts.port:
        raise ConfigError("proxy must include host and port: %s" % proxy_url)
    result: Dict[str, Any] = {"server": "%s://%s:%s" % (parts.scheme, parts.hostname, parts.port)}
    if parts.username:
        result["username"] = unquote(parts.username)
    if parts.password:
        result["password"] = unquote(parts.password)
    return result


def launch_context(playwright: Any, args: argparse.Namespace) -> Any:
    profile_dir = Path(args.profile_dir).expanduser().resolve()
    if args.fresh_profile and profile_dir.exists():
        # Only delete the explicitly requested profile; keep a safety guard
        # against a stray "." or a filesystem root.
        if profile_dir == Path(profile_dir.anchor) or profile_dir == Path.home().resolve():
            raise ConfigError("refusing to delete unsafe profile path: %s" % profile_dir)
        LOG.info("removing old Chrome profile %s", profile_dir)
        shutil.rmtree(profile_dir, ignore_errors=True)
    profile_dir.mkdir(parents=True, exist_ok=True)

    extension_dir = str(Path(args.extension_dir).expanduser().resolve())
    browser_args = [
        "--disable-extensions-except=%s" % extension_dir,
        "--load-extension=%s" % extension_dir,
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    launch_kwargs: Dict[str, Any] = {
        "headless": False,
        "args": browser_args,
        "viewport": {"width": args.width, "height": args.height},
        "locale": "de-DE",
        "ignore_default_args": ["--enable-automation"],
    }
    if args.proxy:
        proxy = playwright_proxy(args.proxy)
        if proxy:
            launch_kwargs["proxy"] = proxy
    try:
        context = playwright.chromium.launch_persistent_context(
            str(profile_dir),
            **launch_kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        raise ConfigError(
            "cannot launch headed Chromium with the QWFV extension: %s\n"
            "A visible display is required (use xvfb-run on a server)." % exc
        ) from exc
    context.set_default_timeout(20000)
    context.set_default_navigation_timeout(60000)
    return context


def init_database() -> Any:
    """Create the database tables through the canonical service helper."""
    try:
        import web_service
    except Exception as exc:  # noqa: BLE001
        raise ConfigError("cannot import the web-service DB layer: %s" % exc) from exc
    try:
        web_service.init_db()
    except Exception as exc:  # noqa: BLE001
        raise ConfigError("cannot connect to PostgreSQL or initialise the schema: %s" % exc) from exc
    return web_service


def _select_sql(company: bool, force: bool) -> str:
    conditions = []
    if not force:
        conditions.append(
            "(v.company_name IS NULL OR v.video_url IS NULL OR BTRIM(v.video_url) = '')"
        )
    if company:
        conditions.append("c.company_name = %s")
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    return (
        "SELECT c.id, c.company_name, c.web, c.country, c.postcode, c.city, "
        "c.street, c.house_no, c.status, v.video_url "
        "FROM companies c "
        "LEFT JOIN videos v ON v.company_name = c.company_name "
        "%s ORDER BY c.id" % where
    )


def select_companies(db: Any, args: argparse.Namespace) -> List[Dict[str, Any]]:
    sql = _select_sql(company=bool(args.company), force=bool(args.force))
    params: List[Any] = []
    if args.company:
        params.append(args.company)
    if args.limit is not None:
        sql += " LIMIT %s"
        params.append(args.limit)
    with db.db_connection() as conn, conn.cursor() as cur:
        cur.execute(sql, tuple(params))
        rows = [dict(row) for row in cur.fetchall()]
    if args.company and not rows:
        # A company with a video is filtered out above; distinguish "unknown"
        # from "already has a video" for a useful error.
        with db.db_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM companies WHERE company_name = %s", (args.company,))
            if cur.fetchone() is None:
                raise ConfigError("company not found: %r" % args.company)
        LOG.info("company %r already has a video; use --force to record it again", args.company)
    return rows


@dataclass
class AddressResolution:
    fields: Dict[str, Optional[str]]
    source: str
    status: str
    db_status: Optional[int]
    error: Optional[str] = None
    extraction_status: Optional[str] = None
    filled: List[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return address_entry.address_complete(self.fields)


def _update_status(db: Any, company_id: int, status: int) -> None:
    with db.db_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE companies SET status = %s, updated_at = NOW() WHERE id = %s",
            (int(status), int(company_id)),
        )


def _update_address(
    db: Any,
    company_id: int,
    fields: Mapping[str, Any],
    status: int,
) -> None:
    """Fill only missing address columns and set the companies status."""
    with db.db_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE companies SET
                postcode = COALESCE(NULLIF(BTRIM(postcode), ''), %s),
                city     = COALESCE(NULLIF(BTRIM(city), ''), %s),
                street   = COALESCE(NULLIF(BTRIM(street), ''), %s),
                house_no = COALESCE(NULLIF(BTRIM(house_no), ''), %s),
                status = %s,
                updated_at = NOW()
            WHERE id = %s
            """,
            (
                address_entry.clean_value(fields.get("postcode")),
                address_entry.clean_value(fields.get("city")),
                address_entry.clean_value(fields.get("street")),
                address_entry.clean_value(fields.get("house_no")),
                int(status),
                int(company_id),
            ),
        )


def _country_supported(row: Mapping[str, Any]) -> bool:
    country = address_entry.clean_value(row.get("country"))
    if not country:
        return True  # unspecified; the form is set to Deutschland anyway
    return address_entry.is_german_country(country)


def resolve_address(
    db: Any,
    row: Mapping[str, Any],
    args: argparse.Namespace,
    deepseek: deepseek_client.DeepSeekConfig,
) -> AddressResolution:
    """Ensure the four address columns; use the Impressum extraction."""
    company_id = int(row["id"])
    existing = {key: row.get(key) for key in address_entry.ADDRESS_KEYS}
    merged = address_entry.merge_address(existing, {})

    # No website means no checkout: mark NO_WEBSITE before considering the
    # address complete, otherwise a fully addressed row with web='' would look
    # processable only to be skipped in the browser phase.
    web = impressum.normalize_url(row.get("web"))
    if web is None:
        if not args.dry_run:
            _update_status(db, company_id, int(companies.Status.NO_WEBSITE))
        return AddressResolution(
            merged.fields,
            merged.source,
            "no_website",
            int(companies.Status.NO_WEBSITE),
            error="web column is empty or not a web URL",
        )

    if merged.complete:
        if not args.dry_run:
            _update_status(db, company_id, int(companies.Status.OK))
        return AddressResolution(merged.fields, "db", "ready", int(companies.Status.OK))

    if not _country_supported(row):
        return AddressResolution(
            merged.fields,
            merged.source,
            "unsupported_country",
            None,
            error="country %r is not a German address; the recorder sets Deutschland"
            % row.get("country"),
        )

    if not deepseek.api_key and not enrich_companies.is_mock_mode():
        if not args.dry_run:
            _update_status(db, company_id, int(companies.Status.ADDRESS_INCOMPLETE))
        return AddressResolution(
            merged.fields,
            merged.source,
            "address_incomplete",
            int(companies.Status.ADDRESS_INCOMPLETE),
            error="address is incomplete and DEEPSEEK_API_KEY is not set",
        )

    settings = enrich_companies.http_settings_from_env()
    extractor = (
        enrich_companies.mock_extract
        if enrich_companies.is_mock_mode()
        else deepseek_client.extract_impressum
    )
    session: Optional[requests.Session] = None
    if getattr(args, "proxy", ""):
        session = requests.Session()
        session.proxies = {"http": args.proxy, "https": args.proxy}
    LOG.info("%s: address incomplete, running Impressum extraction", row.get("company_name"))
    try:
        outcome = enrich_companies.enrich_company(
            dict(row), settings, deepseek, extractor=extractor, session=session
        )
    except Exception as exc:  # noqa: BLE001 - never lose the batch on one company
        outcome = enrich_companies.Outcome(
            companies.Status.ERROR, "extraction failed: %s" % exc
        )

    extracted = {}
    if outcome.extraction:
        nested = outcome.extraction.get("postal_address")
        if isinstance(nested, dict):
            extracted = nested
    merged = address_entry.merge_address(existing, extracted)
    complete = merged.complete
    db_status = int(companies.Status.OK if complete else companies.Status.ADDRESS_INCOMPLETE)
    if not args.dry_run:
        _update_address(db, company_id, merged.fields, db_status)

    status = "ready" if complete else "address_incomplete"
    error = None if complete else "address still incomplete after Impressum extraction"
    return AddressResolution(
        merged.fields,
        merged.source,
        status,
        db_status,
        error=error,
        extraction_status=outcome.status.name,
        filled=merged.filled,
    )


@dataclass
class CompanyResult:
    company_name: str
    status: str
    db_status: Optional[int] = None
    video_path: Optional[str] = None
    video_url: Optional[str] = None
    address_source: Optional[str] = None
    country: Optional[str] = None
    city_autofilled: Optional[bool] = None
    city_suggestion_used: Optional[bool] = None
    street_suggested: Optional[bool] = None
    extension_loaded: Optional[bool] = None
    extension_id: Optional[str] = None
    checkout_url: Optional[str] = None
    error: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ResultsWriter:
    def __init__(self, path: str, args: argparse.Namespace, extension: ExtensionInfo):
        self.path = Path(path)
        self.args = args
        self.extension = extension
        self.results: List[CompanyResult] = []
        self.started_at = _iso_now()

    def add(self, result: CompanyResult) -> None:
        self.results.append(result)
        self.write()

    def summary(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for result in self.results:
            counts[result.status] = counts.get(result.status, 0) + 1
        return counts

    def data(self) -> Dict[str, Any]:
        return {
            "generated_at": _iso_now(),
            "started_at": self.started_at,
            "server": self.args.server,
            "extension": self.extension.to_dict(),
            "config": {
                "profile_dir": str(Path(self.args.profile_dir).resolve()),
                "video_dir": str(Path(self.args.video_dir).resolve()),
                "width": self.args.width,
                "height": self.args.height,
                "letter_delay_ms": self.args.letter_delay_ms,
                "autofill_timeout_s": self.args.autofill_timeout,
                "country": self.args.country,
                "country_label": self.args.country_label,
            },
            "count": len(self.results),
            "summary": self.summary(),
            "results": [result.to_dict() for result in self.results],
        }

    def write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        payload = json.dumps(self.data(), ensure_ascii=False, indent=2)
        tmp.write_text(payload + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _error_result(row: Mapping[str, Any], status: str, error: str, resolution: Optional[AddressResolution] = None) -> CompanyResult:
    return CompanyResult(
        company_name=str(row.get("company_name") or ""),
        status=status,
        db_status=resolution.db_status if resolution else None,
        address_source=resolution.source if resolution else None,
        error=str(error)[:1000],
        details=_address_details(resolution) if resolution else {},
    )


def _address_details(resolution: Optional[AddressResolution]) -> Dict[str, Any]:
    if resolution is None:
        return {}
    return {
        "postcode": resolution.fields.get("postcode"),
        "city": resolution.fields.get("city"),
        "street": resolution.fields.get("street"),
        "house_no": resolution.fields.get("house_no"),
        "address_source": resolution.source,
        "filled": list(resolution.filled),
        "extraction_status": resolution.extraction_status,
    }


def _screencast(page: Any) -> Any:
    screencast = getattr(page, "screencast", None)
    if screencast is None:
        raise ConfigError(
            "this Playwright build has no page.screencast (need Playwright >= 1.59)"
        )
    return screencast


def _record_company(
    page: Any,
    row: Mapping[str, Any],
    resolution: AddressResolution,
    args: argparse.Namespace,
    extension: ExtensionInfo,
    index: int,
) -> CompanyResult:
    company_name = str(row.get("company_name") or "")
    base_url = checkout_flow.normalize_url(row.get("web"))
    if base_url is None:
        return _error_result(row, "no_website", "web column is not a URL", resolution)

    LOG.info("%s: opening %s", company_name, base_url)
    checkout = checkout_flow.reach_checkout(
        page,
        base_url,
        logger=LOG,
        checkout_timeout=args.checkout_timeout,
        guest_email=args.guest_email,
    )
    if checkout.status != "ready" or checkout.form is None:
        return CompanyResult(
            company_name=company_name,
            status=checkout.status,
            db_status=resolution.db_status,
            address_source=resolution.source,
            checkout_url=checkout.checkout_url,
            error=checkout.error,
            details={
                **_address_details(resolution),
                "platform": checkout.platform,
                "cloudflare": checkout.cloudflare,
                "cart": asdict(checkout.cart) if checkout.cart else None,
            },
        )

    form = checkout.form
    marker = address_entry.wait_for_extension_marker(form, timeout_ms=5000)
    if not marker.active:
        # Magento 1 one-step checkouts use shipping[...] names.  Give the
        # content script the class/names its generic fallback expects, then
        # re-check the functional marker.
        if checkout_flow.adapt_legacy_checkout(page):
            try:
                form = form.refresh(timeout_ms=5000)
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(4000)
            marker = address_entry.wait_for_extension_marker(form, timeout_ms=5000)
    if not marker.active and not args.allow_manual_fallback:
        return CompanyResult(
            company_name=company_name,
            status="extension_inactive",
            db_status=resolution.db_status,
            address_source=resolution.source,
            extension_loaded=False,
            extension_id=extension.extension_id,
            checkout_url=checkout.checkout_url,
            error="QWFV did not mark the checkout address inputs (qautocomplete=on)",
            details={
                **_address_details(resolution),
                "platform": checkout.platform,
                "extension_marker": marker.fields,
            },
        )

    address = address_entry.Address.from_mapping(
        resolution.fields,
        country=args.country,
        country_label=args.country_label,
    )
    if not address.complete:
        return _error_result(
            row, "address_incomplete", "address is incomplete before recording", resolution
        )

    video_dir = Path(args.video_dir).expanduser()
    video_dir.mkdir(parents=True, exist_ok=True)
    stem = "%02d_%s" % (index, address_entry.safe_filename(company_name))
    final_path = video_dir / (stem + ".webm")
    temp_path = video_dir / (stem + ".part.webm")
    temp_path.unlink(missing_ok=True)
    final_path.unlink(missing_ok=True)

    screencast = _screencast(page)
    started = False
    stopped = False
    started_at = time.monotonic()
    entry: Optional[address_entry.AddressEntryResult] = None
    error: Optional[str] = None
    try:
        # Start only now: the address form is visible and in view.
        screencast.show_actions(cursor="pointer", duration=800)
        page.wait_for_timeout(300)
        screencast.start(
            path=str(temp_path),
            size={"width": args.width, "height": args.height},
            fps=25,
        )
        started = True
        LOG.info("%s: recording started at the address form", company_name)
        page.wait_for_timeout(300)

        entry = address_entry.run_address_scenario(
            page,
            form,
            address,
            letter_delay_ms=args.letter_delay_ms,
            autofill_timeout_ms=int(args.autofill_timeout * 1000),
            suggestion_selectors=args.suggestion_selectors,
        )
        page.wait_for_timeout(args.record_hold_ms)
        screencast.stop()
        stopped = True
    except Exception as exc:  # noqa: BLE001
        error = str(exc)
        LOG.error("%s: recording failed: %s", company_name, exc)
    finally:
        if started and not stopped:
            try:
                screencast.stop()
                stopped = True
            except Exception:  # noqa: BLE001
                pass
        try:
            screencast.hide_actions()
        except Exception:  # noqa: BLE001
            pass

    duration = round(time.monotonic() - started_at, 2)
    if error is not None:
        temp_path.unlink(missing_ok=True)
        return CompanyResult(
            company_name=company_name,
            status="recording_failed",
            db_status=resolution.db_status,
            address_source=resolution.source,
            extension_loaded=marker.active,
            extension_id=extension.extension_id,
            checkout_url=checkout.checkout_url,
            error=error,
            details={
                **_address_details(resolution),
                "recording_duration_s": duration,
                "extension_marker": marker.fields,
            },
        )

    if not temp_path.exists() or temp_path.stat().st_size == 0:
        return CompanyResult(
            company_name=company_name,
            status="recording_failed",
            db_status=resolution.db_status,
            address_source=resolution.source,
            extension_loaded=marker.active,
            extension_id=extension.extension_id,
            checkout_url=checkout.checkout_url,
            error="screencast produced no video file",
            details={**_address_details(resolution), "recording_duration_s": duration},
        )

    os.replace(temp_path, final_path)
    video_url: Optional[str] = None
    upload_error: Optional[str] = None
    if not args.no_upload:
        try:
            video_url = video_client.UploadVideo(
                args.server, str(final_path), company_name
            )
            LOG.info("%s: uploaded %s", company_name, video_url)
        except Exception as exc:  # noqa: BLE001
            upload_error = str(exc)
            LOG.error("%s: upload failed: %s", company_name, exc)

    entry_details: Dict[str, Any] = {}
    if entry is not None:
        entry_details = {
            "country": entry.country,
            "country_label": entry.country_label,
            "postcode": entry.postcode,
            "city": entry.city,
            "street": entry.street,
            "house_no": entry.house_no,
            "city_autofilled": entry.city_autofilled,
            "city_suggestion_used": entry.city_suggestion_used,
            "city_match": entry.city_match,
            "street_suggested": entry.street_suggested,
            "street_match": entry.street_match,
            "house_separate_field": entry.house_separate_field,
            "suggestions_seen": entry.suggestions_seen[:20],
            "warnings": entry.warnings,
        }

    status = "recorded" if video_url or args.no_upload else "upload_failed"
    return CompanyResult(
        company_name=company_name,
        status=status,
        db_status=resolution.db_status,
        video_path=str(final_path.resolve()),
        video_url=video_url,
        address_source=resolution.source,
        country=entry.country if entry else args.country,
        city_autofilled=entry.city_autofilled if entry else None,
        city_suggestion_used=entry.city_suggestion_used if entry else None,
        street_suggested=entry.street_suggested if entry else None,
        extension_loaded=marker.active,
        extension_id=extension.extension_id,
        checkout_url=checkout.checkout_url,
        error=upload_error,
        details={
            **_address_details(resolution),
            "recording_duration_s": duration,
            "extension_marker": marker.fields,
            "platform": checkout.platform,
            "cart": asdict(checkout.cart) if checkout.cart else None,
            **entry_details,
        },
    )


def check_extension(args: argparse.Namespace) -> int:
    manifest = validate_extension_dir(args.extension_dir)
    extension_dir = Path(args.extension_dir).resolve()
    print("extension: %s" % extension_dir)
    print("name: %s" % manifest.get("name"))
    print("version: %s" % manifest.get("version"))
    print("manifest_version: %s" % manifest.get("manifest_version"))
    profile_dir = Path(args.profile_dir).expanduser()
    extension_id = read_extension_id_from_profile(profile_dir, extension_dir, timeout_s=0)
    print("profile: %s" % profile_dir.resolve())
    print("extension_id: %s" % (extension_id or "not present in the profile yet"))
    if extension_id is None:
        print(
            "note: QWFV 1.0.0 has no background service worker; the id is read "
            "from the Chrome profile after the first launch."
        )
    return 0


def run(args: argparse.Namespace) -> int:
    if args.check_extension:
        return check_extension(args)

    if args.dry_run:
        # A dry run resolves addresses only; no browser and no extension needed.
        manifest: Dict[str, Any] = {}
    else:
        manifest = validate_extension_dir(args.extension_dir)
    extension = ExtensionInfo(
        directory=str(Path(args.extension_dir).resolve()),
        manifest_version=manifest.get("manifest_version"),
    )
    writer = ResultsWriter(args.output, args, extension)

    db = init_database()
    deepseek = deepseek_client.config_from_env(env_path=None)
    try:
        rows = select_companies(db, args)
        LOG.info("selected %d company/companies", len(rows))
        if not rows:
            writer.write()
            return 0

        processable: List[tuple] = []
        for row in rows:
            resolution = resolve_address(db, row, args, deepseek)
            if args.dry_run:
                writer.add(
                    CompanyResult(
                        company_name=str(row.get("company_name") or ""),
                        status="dry_run",
                        db_status=resolution.db_status,
                        address_source=resolution.source,
                        error=resolution.error,
                        details=_address_details(resolution),
                    )
                )
                continue
            if resolution.status == "ready":
                processable.append((row, resolution))
            else:
                writer.add(
                    _error_result(
                        row,
                        resolution.status,
                        resolution.error or resolution.status,
                        resolution,
                    )
                )

        if args.dry_run:
            return 0
        if not processable:
            writer.write()
            return 0

        # Imported lazily: --help, --check-extension, --dry-run and the unit
        # tests must work without Playwright installed.
        from playwright.sync_api import sync_playwright

        context = None
        try:
            with sync_playwright() as playwright:
                context = launch_context(playwright, args)
                # Chromium writes the load-unpacked extension entry to
                # Default/Preferences after the first navigation.  Warm the
                # profile up before reading the id so the results JSON does
                # not contain a false null.
                try:
                    warm = context.pages[0] if context.pages else context.new_page()
                    warm.goto("about:blank", wait_until="domcontentloaded", timeout=15000)
                    warm.wait_for_timeout(1000)
                except Exception:  # noqa: BLE001 - detection can still use the DOM marker
                    pass
                extension = detect_extension(context, args, manifest)
                writer.extension = extension
                writer.write()

                for index, (row, resolution) in enumerate(processable, start=1):
                    if context.pages:
                        page = context.pages[0]
                        # Reuse the launcher's blank page for the first company
                        # and create fresh pages for the rest.
                        if index > 1:
                            page = context.new_page()
                    else:
                        page = context.new_page()
                    result: CompanyResult
                    try:
                        result = _record_company(
                            page, row, resolution, args, extension, index
                        )
                    except Exception as exc:  # noqa: BLE001
                        LOG.exception("%s: unexpected error", row.get("company_name"))
                        result = _error_result(
                            row, "error", "unexpected error: %s" % exc, resolution
                        )
                    finally:
                        try:
                            page.close()
                        except Exception:  # noqa: BLE001
                            pass
                    writer.add(result)
                    if args.stop_on_first and result.status == "recorded":
                        break
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
    finally:
        try:
            db.close_pool()
        except Exception:  # noqa: BLE001
            pass

    writer.write()
    errors = [r for r in writer.results if r.status in RESULT_ERROR_STATUSES]
    return 1 if errors else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        args = parse_args(argv)
    except ConfigError as exc:
        LOG.error("%s", exc)
        return 2
    logging.getLogger().setLevel(getattr(logging, args.log_level, logging.INFO))
    try:
        return run(args)
    except ConfigError as exc:
        LOG.error("%s", exc)
        return 2
    except KeyboardInterrupt:
        LOG.warning("interrupted")
        return 130
    except Exception as exc:  # noqa: BLE001 - keep the CLI exit code meaningful
        LOG.exception("unexpected failure: %s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
