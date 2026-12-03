"""Unit tests for the pure address helpers (no Playwright needed)."""

from __future__ import annotations

import address_entry as ae


def test_normalize_text_folds_street_abbreviations():
    assert ae.normalize_text("Hannoversche Straße") == ae.normalize_text("Hannoversche Str.")
    assert ae.normalize_text("Hauptstr.") == ae.normalize_text("Hauptstraße")
    assert ae.normalize_text("  Berlin  ") == "berlin"


def test_match_suggestion_prefers_the_qwfv_val_over_visible_text():
    options = [
        ae.Suggestion("10115", "10115 Berlin"),
        ae.Suggestion("Berlin", "10115 Berlin"),
    ]
    match = ae.match_suggestion(options, "Berlin")
    assert match is not None
    assert match.suggestion.val == "Berlin"
    assert match.kind == "val_exact"


def test_match_suggestion_text_fallback_and_prefix():
    options = [ae.Suggestion("", "Hannoversche Str., Berlin")]
    match = ae.match_suggestion(options, "Hannoversche Straße")
    assert match is not None
    assert match.kind in ("text_exact", "text_prefix", "text_contains")

    prefix = [ae.Suggestion("", "Berlin-Mitte")]
    match = ae.match_suggestion(prefix, "Berlin")
    assert match is not None
    assert match.suggestion.text == "Berlin-Mitte"


def test_match_suggestion_returns_none_for_unrelated_options():
    options = [ae.Suggestion("Hamburg", "Hamburg"), ae.Suggestion("Bremen", "Bremen")]
    assert ae.match_suggestion(options, "Berlin") is None


def test_merge_address_never_overwrites_non_empty_db_values():
    merged = ae.merge_address(
        {"postcode": "10115", "city": "", "street": "", "house_no": ""},
        {"city": "Berlin", "street": "Hannoversche Str.", "house_no": "12"},
    )
    assert merged.fields["postcode"] == "10115"
    assert merged.fields["city"] == "Berlin"
    assert merged.source == "mixed"
    assert merged.filled == ["city", "street", "house_no"]


def test_merge_address_source_db_when_complete():
    merged = ae.merge_address(
        {"postcode": "10115", "city": "Berlin", "street": "A", "house_no": "1"},
        {},
    )
    assert merged.complete
    assert merged.source == "db"
    assert merged.filled == []


def test_merge_address_source_impressum_when_all_missing():
    merged = ae.merge_address(
        {},
        {"postcode": "10115", "city": "Berlin", "street": "A", "house_no": "1"},
    )
    assert merged.complete
    assert merged.source == "impressum"


def test_merge_address_does_not_invent_data():
    merged = ae.merge_address(
        {"postcode": "10115", "city": "", "street": "", "house_no": ""},
        {"city": "", "street": None, "house_no": "  "},
    )
    assert not merged.complete
    assert merged.source == "none"
    assert merged.fields["city"] is None


def test_is_german_country_accepts_iso_codes_and_labels():
    assert ae.is_german_country("DE", "Deutschland")
    assert ae.is_german_country("DEU", "")
    assert ae.is_german_country("", "Germany")
    assert not ae.is_german_country("NL", "Netherlands")


def test_address_complete_requires_all_four_columns():
    assert ae.address_complete(
        {"postcode": "10115", "city": "Berlin", "street": "A", "house_no": "1"}
    )
    assert not ae.address_complete(
        {"postcode": "10115", "city": "Berlin", "street": "A", "house_no": ""}
    )


def test_safe_filename_keeps_unicode_and_replaces_separators():
    assert ae.safe_filename("Müller & Söhne") == "Müller & Söhne"
    assert ae.safe_filename("ACME/GmbH") == "ACME_GmbH"
    assert ae.safe_filename("") == "company"
