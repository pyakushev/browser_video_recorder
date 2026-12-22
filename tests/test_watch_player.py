"""Unit checks for the shareable player and opaque link generation."""

import hashlib
import hmac
from pathlib import Path

import make_video_links
from web_service import app

ROOT = Path(__file__).resolve().parent.parent


def test_token_is_keyed_hmac_not_plain_id() -> None:
    token = make_video_links.token_for(123, "secret-a")
    expected = hmac.new(b"secret-a", b"123", hashlib.sha256).hexdigest()
    assert token == expected
    assert len(token) == 64
    assert token != hashlib.sha256(b"123").hexdigest()
    assert make_video_links.token_for(123, "secret-b") != token
    assert make_video_links.token_for(124, "secret-a") != token


def test_watch_routes_are_registered() -> None:
    paths = {route.path for route in app.routes}
    assert "/watch" in paths
    assert "/watch_progress" in paths


def test_schema_adds_player_columns() -> None:
    schema = (ROOT / "schema.sql").read_text(encoding="utf-8")
    assert "link_token" in schema
    assert "video_opened" in schema
    assert "companies_link_token_uidx" in schema


def test_player_template_has_native_video_and_end_screen() -> None:
    template = (ROOT / "templates" / "watch.html").read_text(encoding="utf-8")
    assert "<video id=\"player\"" in template
    assert "controls" in template
    assert "<source src=\"{{ video_url }}\"" in template
    assert "Try our Demo Shop" in template
    assert "https://demo.magento.qaddress.com" in template
    assert "/watch_progress" in template
    assert "navigator.sendBeacon" in template
    assert "keepalive" in template
    assert "endscreen.hidden = false" in template

    service = (ROOT / "web_service.py").read_text(encoding="utf-8")
    assert "GREATEST(video_opened" in service
