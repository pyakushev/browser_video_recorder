"""Unit tests for the CLI/DB helpers (no Playwright, no PostgreSQL)."""

from __future__ import annotations

import argparse
import contextlib
import types

import pytest

import address_entry
import capture_address_video as cav
import checkout_flow
import companies


class _FakeCursor:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.executed = []
        self._one = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if "SELECT 1 FROM companies" in sql:
            self._one = {"?column?": 1}
        elif sql.strip().upper().startswith("SELECT"):
            self._one = None

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self._one


class _FakeConn:
    def __init__(self, rows=None):
        self._cursor = _FakeCursor(rows)

    def cursor(self):
        return self._cursor

    @contextlib.contextmanager
    def _ctx(self):
        yield self._cursor


class _FakeDB:
    def __init__(self, rows=None):
        self.conn = _FakeConn(rows)
        self.closed = False

    @contextlib.contextmanager
    def db_connection(self):
        yield self.conn

    def close_pool(self):
        self.closed = True


def _args(**overrides):
    args = cav.build_parser().parse_args(["--dry-run"])
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def test_build_parser_reads_qwfV_environment(monkeypatch):
    monkeypatch.setenv("QWFV_LETTER_DELAY_MS", "700")
    monkeypatch.setenv("QWFV_WIDTH", "1440")
    monkeypatch.setenv("QWFV_HEIGHT", "900")
    parser = cav.build_parser()
    args = parser.parse_args([])
    assert args.letter_delay_ms == 700
    assert args.width == 1440
    assert args.height == 900


def test_parse_args_rejects_out_of_range_letter_delay():
    with pytest.raises(SystemExit):
        cav.parse_args(["--letter-delay-ms", "499"])


def test_parse_args_dry_run_does_not_require_extension(tmp_path):
    missing = tmp_path / "missing-extension"
    args = cav.parse_args(["--dry-run", "--extension-dir", str(missing)])
    assert args.dry_run is True
    assert args.extension_dir == str(missing)


def test_select_sql_skips_video_rows_and_honours_force():
    normal = cav._select_sql(company=False, force=False)
    assert "v.video_url" in normal
    assert "BTRIM(v.video_url)" in normal
    forced = cav._select_sql(company=True, force=True)
    assert "BTRIM(v.video_url)" not in forced
    assert "c.company_name = %s" in forced


def test_select_companies_builds_parameters_and_limit():
    rows = [{"id": 1, "company_name": "A"}]
    db = _FakeDB(rows)
    args = _args(company="A", limit=5, force=False)
    result = cav.select_companies(db, args)
    assert result == rows
    sql, params = db.conn._cursor.executed[-1]
    assert "LIMIT %s" in sql
    assert params == ("A", 5)


def test_country_filter_is_german_only():
    assert cav._country_supported({"country": "Germany"})
    assert cav._country_supported({"country": "DE"})
    assert cav._country_supported({"country": ""})
    assert not cav._country_supported({"country": "Netherlands"})


def test_resolve_address_complete_db_row_marks_ok():
    db = _FakeDB()
    row = {
        "id": 7,
        "company_name": "ACME",
        "web": "https://example.test",
        "country": "Germany",
        "postcode": "10115",
        "city": "Berlin",
        "street": "Hannoversche Str.",
        "house_no": "12",
    }
    deepseek = types.SimpleNamespace(api_key="")
    args = _args()
    resolution = cav.resolve_address(db, row, args, deepseek)
    assert resolution.status == "ready"
    assert resolution.source == "db"
    assert resolution.db_status == int(companies.Status.OK)


def test_resolve_address_without_website_marks_five():
    db = _FakeDB()
    row = {
        "id": 8,
        "company_name": "No Web",
        "web": "",
        "country": "Germany",
        "postcode": None,
        "city": None,
        "street": None,
        "house_no": None,
    }
    resolution = cav.resolve_address(db, row, _args(), types.SimpleNamespace(api_key=""))
    assert resolution.status == "no_website"
    assert resolution.db_status == int(companies.Status.NO_WEBSITE)


def test_resolve_address_without_key_marks_incomplete():
    db = _FakeDB()
    row = {
        "id": 9,
        "company_name": "Incomplete",
        "web": "https://example.test",
        "country": "Germany",
        "postcode": None,
        "city": None,
        "street": None,
        "house_no": None,
    }
    resolution = cav.resolve_address(db, row, _args(), types.SimpleNamespace(api_key=""))
    assert resolution.status == "address_incomplete"
    assert resolution.db_status == int(companies.Status.ADDRESS_INCOMPLETE)


def test_normalize_url_and_cart_normalisation():
    assert checkout_flow.normalize_url("shop.de") == "https://shop.de"
    assert checkout_flow.normalize_url("ftp://shop.de") is None
    cart = checkout_flow.normalize_cart(
        {"found": True, "summary_count": 2, "items_count": 2, "items": ["A"]}, "u"
    )
    assert cart.added and cart.summary_count == 2 and cart.items == ["A"]


def test_safe_filename_does_not_escape_video_directory():
    stem = address_entry.safe_filename("../../etc/passwd")
    assert "/" not in stem
    assert ".." not in stem


def test_resolve_address_uses_impressum_fallback_and_preserves_existing(monkeypatch):
    db = _FakeDB()
    row = {
        "id": 10,
        "company_name": "Fallback GmbH",
        "web": "https://example.test",
        "country": "Germany",
        "postcode": "10115",
        "city": "",
        "street": "",
        "house_no": "",
    }

    class Outcome:
        status = companies.Status.OK
        reason = "ok"
        extraction = {
            "postal_address": {
                "postcode": "99999",
                "city": "Berlin",
                "street": "Hannoversche Str.",
                "house_no": "12",
            }
        }

    monkeypatch.setattr(
        cav.enrich_companies, "enrich_company", lambda *args, **kwargs: Outcome()
    )
    resolution = cav.resolve_address(
        db, row, _args(), types.SimpleNamespace(api_key="test-key")
    )
    assert resolution.status == "ready"
    assert resolution.source == "mixed"
    assert resolution.fields["postcode"] == "10115"  # never overwritten
    assert resolution.fields["city"] == "Berlin"
    assert resolution.fields["street"] == "Hannoversche Str."
    assert resolution.fields["house_no"] == "12"
    assert resolution.db_status == int(companies.Status.OK)


def test_resolve_address_end_to_end_with_mock_impressum(monkeypatch):
    import http.server
    import json
    import threading

    payload = {
        "company_name": "Fallback GmbH",
        "postal_address": {
            "postcode": "10115",
            "city": "Berlin",
            "street": "Hannoversche Str.",
            "house_no": "12",
            "country": "Germany",
        },
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.startswith("/impressum"):
                body = "MOCK_JSON:\n" + json.dumps(payload)
            else:
                body = '<html><body><a href="/impressum">Impressum</a></body></html>'
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("ENRICH_MOCK", "1")
    monkeypatch.setenv("HTTP_DELAY_SEC", "0")
    try:
        db = _FakeDB()
        row = {
            "id": 11,
            "company_name": "Fallback GmbH",
            "web": "http://127.0.0.1:%d/" % server.server_address[1],
            "country": "Germany",
            "postcode": "",
            "city": "",
            "street": "",
            "house_no": "",
        }
        resolution = cav.resolve_address(
            db, row, _args(), types.SimpleNamespace(api_key="")
        )
        assert resolution.status == "ready"
        assert resolution.source == "impressum"
        assert resolution.fields == {
            "postcode": "10115",
            "city": "Berlin",
            "street": "Hannoversche Str.",
            "house_no": "12",
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
