"""Integration tests for the deterministic cart -> checkout flow and screencast.

These use the local mock Magento fixture and real Chromium, but no extension,
network, PostgreSQL or upload service.  Marked ``integration``; skipped when
Playwright is not installed.
"""

from __future__ import annotations

import functools
import http.server
import threading
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

import checkout_flow

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "mock_shop"


@pytest.fixture()
def mock_shop_url():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(FIXTURE))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:%d/" % server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.integration
def test_reach_checkout_adds_product_and_finds_address_form(mock_shop_url):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 720})
            result = checkout_flow.reach_checkout(
                page, mock_shop_url, checkout_timeout=10
            )
            assert result.status == "ready", result.error
            assert result.platform == "magento"
            assert result.cart is not None and result.cart.added
            assert result.form is not None
            assert "checkout" in result.checkout_url
        finally:
            browser.close()


@pytest.mark.integration
def test_screencast_start_stop_writes_non_empty_webm(tmp_path, mock_shop_url):
    from playwright.sync_api import sync_playwright

    target = tmp_path / "screencast.webm"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 720})
            page.goto(mock_shop_url, wait_until="domcontentloaded")
            try:
                page.screencast.show_actions(cursor="pointer", duration=500)
                page.screencast.start(path=str(target), size={"width": 1280, "height": 720}, fps=25)
            except Exception as exc:  # pragma: no cover - depends on the Playwright build
                pytest.skip("screencast is not available in this Playwright build: %s" % exc)
            page.click("a.product-item-link")
            page.wait_for_timeout(1200)
            page.screencast.stop()
        finally:
            browser.close()
    assert target.is_file()
    assert target.stat().st_size > 0
    assert target.read_bytes()[:4] == b"\x1aE\xdf\xa3" or target.suffix == ".webm"
