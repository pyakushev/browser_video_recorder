"""address_entry.py - deterministic postal-address entry on a Magento checkout.

Recording has to show exactly this sequence:

    country = Deutschland
    postcode typed
    city auto-filled by the QWFV extension (or typed letter by letter)
    street typed letter by letter and selected from the suggestion list
    house number appended after the street

Everything in this module is deliberately free of a top-level Playwright
import.  The page/locator objects are duck-typed, so the pure helpers
(``normalize_text``, ``match_suggestion``, ``merge_address``, ...) can be
unit-tested on a machine where Playwright is not installed (the CI unit job).

The QWFV 1.0.0 extension renders its options as::

    <div class="q-autocomplete-suggestions">
      <div class="q-autocomplete-suggestion" val="Berlin" number="0">
        10115 Berlin
      </div>
    </div>

For a city the visible text is "10115 Berlin" but ``val`` is "Berlin"; for a
street ``val`` is the street without the house number.  Matching ``val`` first
is therefore essential.
"""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

#: The four address columns from the companies table.
ADDRESS_KEYS: Tuple[str, ...] = ("postcode", "city", "street", "house_no")


class AddressEntryError(RuntimeError):
    """The address form could not be found or the scenario could not finish."""


class AddressFormNotFound(AddressEntryError):
    """No visible checkout address form appeared in time."""


#: Country controls on Magento checkouts (standard Luma, Hyva, Mageplaza).
COUNTRY_SELECTORS: Tuple[str, ...] = (
    "select[name='country_id']",
    "select[id='country']",
    "select[name*='country' i]",
    "select[id*='country' i]",
    "select[data-role='country']",
    "#country",
)

POSTCODE_SELECTORS: Tuple[str, ...] = (
    "input[name='postcode']",
    "input[name*='postcode' i]",
    "input[name*='zip' i]",
    "input[id*='postcode' i]",
    "input[id*='zip' i]",
    "input[autocomplete='postal-code']",
)

CITY_SELECTORS: Tuple[str, ...] = (
    "input[name='city']",
    "input[name*='city' i]",
    "input[id*='city' i]",
    "input[autocomplete='address-level2']",
)

STREET_SELECTORS: Tuple[str, ...] = (
    "input[name='street[0]']",
    "input[name='street[]']",
    "input[name*='street' i]",
    "input[id*='street' i]",
    "input[autocomplete='address-line1']",
)

#: Explicit house-number inputs only.  Magento's street[1] is an additional
#: address line, not a house-number field, so it is deliberately absent.
HOUSE_NUMBER_SELECTORS: Tuple[str, ...] = (
    "input[name*='house_no' i]",
    "input[name*='houseno' i]",
    "input[name*='house' i]",
    "input[name*='hausnummer' i]",
    "input[id*='house_no' i]",
    "input[id*='houseno' i]",
    "input[id*='hausnummer' i]",
)

FORM_SELECTORS: Tuple[str, ...] = (
    "form.form-shipping-address",
    "form[name='co-shipping-form']",
    "#co-shipping-form",
    "#checkout-step-shipping",
    "#shipping",
    "[data-role='shipping-address']",
    "fieldset#shipping",
)

#: Generic suggestion-list fallbacks.  The first selector is the QWFV DOM; the
#: rest cover common autocomplete widgets used by other extensions/themes.
DEFAULT_SUGGESTION_SELECTORS: Tuple[str, ...] = (
    ".q-autocomplete-suggestion",
    "[role='option']",
    "[role='listbox'] li",
    ".ui-autocomplete li",
    ".autocomplete-suggestion",
    ".search-suggest li",
    ".dropdown-menu li",
)

#: The content script marks every input it enhanced with this attribute.
QWFV_MARKER_ATTRIBUTE = "qautocomplete"

_GERMAN_NAMES = {"de", "deu", "ger", "germany", "deutschland"}


def clean_value(value: Any) -> Optional[str]:
    """Trim a database/extraction value; blank and "null" become ``None``."""
    if value is None:
        return None
    text = str(value).replace("\u00ad", "").strip()
    if not text or text.lower() in ("null", "none", "n/a", "-"):
        return None
    return text


def normalize_text(value: Any) -> str:
    """Normalize a value for suggestion matching.

    Case, accents, punctuation and the common German street abbreviations are
    folded so that ``Hannoversche Straße`` and ``Hannoversche Str.`` compare
    equal.  The function is intentionally tolerant: a missed match only means
    the field is typed manually and ``street_suggested=false``.
    """
    if value is None:
        return ""
    text = str(value)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold().replace("\u00df", "ss")
    # Fold common abbreviations before punctuation is stripped.
    text = re.sub(r"strasse\b", "str", text)
    text = re.sub(r"\bstr\.\s*", "str ", text)
    text = re.sub(r"\bplatz\b", "pl", text)
    text = re.sub(r"\bpl\.\s*", "pl ", text)
    text = re.sub(r"\bweg\b", "weg", text)
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def is_german_country(value: Any, label: Any = None) -> bool:
    """True for DE/GER/DEU/Germany/Deutschland (also as a country label)."""
    for candidate in (value, label):
        normalized = normalize_text(candidate)
        if not normalized:
            continue
        if normalized in _GERMAN_NAMES:
            return True
        if "deutschland" in normalized or normalized == "germany":
            return True
    return False


def address_complete(values: Mapping[str, Any]) -> bool:
    """All four address columns have a non-empty value."""
    return all(clean_value(values.get(key)) for key in ADDRESS_KEYS)


@dataclass(frozen=True)
class Suggestion:
    """One visible option in an autocomplete dropdown."""

    val: str
    text: str
    locator: Any = field(repr=False, compare=False, default=None)

    @property
    def label(self) -> str:
        return self.text or self.val


@dataclass(frozen=True)
class SuggestionMatch:
    suggestion: Suggestion
    kind: str


def match_suggestion(
    suggestions: Sequence[Suggestion], target: str
) -> Optional[SuggestionMatch]:
    """Pick the option that represents ``target``.

    Order of preference:

    1. exact normalized ``val`` (QWFV: city val is "Berlin", text is
       "10115 Berlin");
    2. exact normalized visible text (generic widgets that have no ``val``);
    3. normalized prefix for values whose city suffix/extension is stripped
       (e.g. "Berlin (*)" or "Hannoversche Str., Berlin");
    4. a conservative substring match.

    The returned match carries which rule fired, so the results JSON can
    explain why an option was clicked.
    """
    wanted = normalize_text(target)
    if not wanted:
        return None

    for kind in ("val", "text"):
        for suggestion in suggestions:
            if normalize_text(getattr(suggestion, kind)) == wanted:
                return SuggestionMatch(suggestion, "%s_exact" % kind)

    for kind in ("val", "text"):
        for suggestion in suggestions:
            candidate = normalize_text(getattr(suggestion, kind))
            if not candidate:
                continue
            if candidate.startswith(wanted + " ") or candidate.startswith(wanted + ","):
                return SuggestionMatch(suggestion, "%s_prefix" % kind)

    for kind in ("val", "text"):
        for suggestion in suggestions:
            candidate = normalize_text(getattr(suggestion, kind))
            if wanted in candidate:
                return SuggestionMatch(suggestion, "%s_contains" % kind)

    return None


@dataclass
class MergeResult:
    fields: Dict[str, Optional[str]]
    source: str
    filled: List[str]
    initial_missing: List[str]

    @property
    def complete(self) -> bool:
        return address_complete(self.fields)


def merge_address(
    existing: Mapping[str, Any],
    extracted: Optional[Mapping[str, Any]],
) -> MergeResult:
    """Fill only missing address columns; never overwrite a non-empty value.

    ``source`` is one of ``db`` (nothing was missing), ``impressum`` (all four
    came from the extraction), ``mixed`` (some DB values + some extraction) or
    ``none`` (the extraction did not fill anything).
    """
    fields: Dict[str, Optional[str]] = {
        key: clean_value(existing.get(key)) for key in ADDRESS_KEYS
    }
    initial_missing = [key for key in ADDRESS_KEYS if not fields[key]]
    if not initial_missing:
        return MergeResult(fields, "db", [], [])

    extracted_values = extracted or {}
    filled: List[str] = []
    for key in initial_missing:
        value = clean_value(extracted_values.get(key))
        if value:
            fields[key] = value
            filled.append(key)

    existing_count = len(ADDRESS_KEYS) - len(initial_missing)
    if filled:
        source = "impressum" if existing_count == 0 else "mixed"
    else:
        source = "none"

    return MergeResult(fields, source, filled, initial_missing)


@dataclass
class Address:
    postcode: str
    city: str
    street: str
    house_no: str
    country: str = "DE"
    country_label: str = "Deutschland"

    @classmethod
    def from_mapping(
        cls,
        values: Mapping[str, Any],
        country: str = "DE",
        country_label: str = "Deutschland",
    ) -> "Address":
        return cls(
            postcode=str(values.get("postcode") or ""),
            city=str(values.get("city") or ""),
            street=str(values.get("street") or ""),
            house_no=str(values.get("house_no") or ""),
            country=country,
            country_label=country_label,
        )

    @property
    def complete(self) -> bool:
        return bool(self.postcode and self.city and self.street and self.house_no)


def safe_filename(name: str, fallback: str = "company") -> str:
    """A portable file stem for a company name (keeps Unicode letters)."""
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "")
    text = text.replace("..", "_")
    text = re.sub(r"\s+", " ", text).strip().strip(".")[:120].strip()
    return text or fallback


def _first_visible(page: Any, selectors: Sequence[str]) -> Optional[Any]:
    for selector in selectors:
        try:
            locator = page.locator(selector)
            count = min(locator.count(), 20)
        except Exception:  # noqa: BLE001 - a bad selector must not kill the run
            continue
        for index in range(count):
            item = locator.nth(index)
            try:
                if item.is_visible():
                    return item
            except Exception:  # noqa: BLE001
                continue
    return None


def _is_visible(locator: Any) -> bool:
    try:
        return bool(locator.is_visible())
    except Exception:  # noqa: BLE001
        return False


def _read_value(locator: Any) -> str:
    try:
        return str(locator.input_value() or "")
    except Exception:  # noqa: BLE001
        try:
            return str(locator.evaluate("el => el.value || ''") or "")
        except Exception:  # noqa: BLE001
            return ""


@dataclass
class AddressForm:
    page: Any
    country: Any
    postcode: Any
    city: Any
    street: Any
    house_no: Optional[Any] = None
    form: Optional[Any] = None

    def refresh(self, timeout_ms: int = 5000) -> "AddressForm":
        return find_address_form(self.page, timeout_ms=timeout_ms)


def find_address_form(page: Any, timeout_ms: int = 60000, poll_ms: int = 250) -> AddressForm:
    """Wait until country + postcode + city + street are all visible."""
    deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
    last_error: Optional[Exception] = None
    while True:
        try:
            country = _first_visible(page, COUNTRY_SELECTORS)
            postcode = _first_visible(page, POSTCODE_SELECTORS)
            city = _first_visible(page, CITY_SELECTORS)
            street = _first_visible(page, STREET_SELECTORS)
        except Exception as exc:  # noqa: BLE001 - page may be navigating
            last_error = exc
            country = postcode = city = street = None

        if country is not None and postcode is not None and city is not None and street is not None:
            house_no = _first_visible(page, HOUSE_NUMBER_SELECTORS)
            form = _first_visible(page, FORM_SELECTORS)
            return AddressForm(page, country, postcode, city, street, house_no, form)

        if time.monotonic() >= deadline:
            detail = "" if last_error is None else " (last error: %s)" % last_error
            raise AddressFormNotFound(
                "checkout address form did not become visible within %d ms%s"
                % (timeout_ms, detail)
            )
        try:
            page.wait_for_timeout(poll_ms)
        except Exception:  # noqa: BLE001
            time.sleep(poll_ms / 1000.0)


def scroll_form_into_view(form: AddressForm) -> None:
    """Bring the form into the recorded viewport without clicking anything."""
    target = form.form or form.postcode
    try:
        target.scroll_into_view_if_needed(timeout=5000)
    except Exception:  # noqa: BLE001 - scrolling is cosmetic
        pass


@dataclass
class ExtensionMarker:
    active: bool
    fields: Dict[str, Optional[str]]


def wait_for_extension_marker(form: AddressForm, timeout_ms: int = 5000) -> ExtensionMarker:
    """Wait until QWFV has marked the address inputs.

    QWFV 1.0.0 is a Manifest-V3 *content-script-only* extension and exposes no
    service worker.  It marks every enhanced input with
    ``qautocomplete="on"``; that marker is the functional proof the extension
    is active on this form.
    """
    deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
    fields: Dict[str, Optional[str]] = {}
    while True:
        fields = {}
        for name in ("country", "postcode", "city", "street"):
            locator = getattr(form, name, None)
            if locator is None:
                fields[name] = None
                continue
            try:
                fields[name] = locator.get_attribute(QWFV_MARKER_ATTRIBUTE)
            except Exception:  # noqa: BLE001
                fields[name] = None
        marked = any(
            str(fields.get(name) or "").lower() in ("on", "true", "1")
            for name in ("postcode", "city", "street")
        )
        if marked:
            return ExtensionMarker(True, fields)
        if time.monotonic() >= deadline:
            return ExtensionMarker(False, fields)
        try:
            form.page.wait_for_timeout(250)
        except Exception:  # noqa: BLE001
            time.sleep(0.25)


@dataclass
class CountrySelection:
    value: str
    label: str
    confirmed: bool
    error: Optional[str] = None


def _select_option_by_german_name(country: Any) -> Optional[Tuple[str, str]]:
    """Find a German option in a <select>; return (value, text)."""
    try:
        options = country.evaluate(
            "el => [...el.options].map(o => ({value: o.value, text: (o.textContent || '').trim(), disabled: !!o.disabled}))"
        )
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(options, list):
        return None
    for option in options:
        if option.get("disabled"):
            continue
        if is_german_country(option.get("value"), option.get("text")):
            return str(option.get("value")), str(option.get("text"))
    return None


def select_country(form: AddressForm, country: str = "DE", label: str = "Deutschland") -> CountrySelection:
    """Set the checkout country to Germany and confirm the selected value."""
    locator = form.country
    tag = ""
    try:
        tag = str(locator.evaluate("el => el.tagName.toLowerCase()")).lower()
    except Exception:  # noqa: BLE001
        pass

    try:
        locator.click(timeout=5000)
    except Exception:  # noqa: BLE001 - the select may already be focused
        pass

    selected_value = ""
    selected_label = ""
    if tag == "select" or not tag:
        found = _select_option_by_german_name(locator)
        try:
            if found is not None:
                selected_value, selected_label = found
                locator.select_option(value=selected_value, timeout=5000)
            else:
                locator.select_option(label=label, timeout=5000)
        except Exception:  # noqa: BLE001 - try a value/label fallback below
            try:
                locator.select_option(value=country, timeout=5000)
            except Exception as exc:  # noqa: BLE001
                return CountrySelection("", "", False, "cannot select Germany: %s" % exc)

        try:
            selection = locator.evaluate(
                "el => { const o = el.options[el.selectedIndex]; return {value: el.value, text: o ? (o.textContent || '').trim() : ''}; }"
            )
            selected_value = str(selection.get("value") or "")
            selected_label = str(selection.get("text") or "")
        except Exception:  # noqa: BLE001
            pass
    else:
        # A few bespoke checkouts use a text input with their own dropdown.
        try:
            locator.fill("")
            locator.click()
            form.page.keyboard.type(label)
            form.page.wait_for_timeout(600)
            selected_value = _read_value(locator)
            selected_label = selected_value
        except Exception as exc:  # noqa: BLE001
            return CountrySelection("", "", False, "cannot fill Germany: %s" % exc)

    confirmed = is_german_country(selected_value, selected_label)
    if not confirmed:
        return CountrySelection(
            selected_value,
            selected_label,
            False,
            "country is not Germany after selection: value=%r label=%r"
            % (selected_value, selected_label),
        )
    return CountrySelection(selected_value, selected_label, True)


def clear_and_focus(locator: Any, page: Any) -> None:
    """Clear an input and put the real mouse pointer in it.

    ``fill("")`` clears the value; the subsequent click is what the screencast
    shows and what makes the QWFV dropdown attach to this input.
    """
    try:
        locator.fill("")
    except Exception:  # noqa: BLE001
        pass
    locator.click(timeout=5000)
    try:
        page.wait_for_timeout(100)
    except Exception:  # noqa: BLE001
        pass


def visible_suggestions(
    page: Any, selectors: Sequence[str] = DEFAULT_SUGGESTION_SELECTORS
) -> List[Suggestion]:
    """Return visible, deduplicated autocomplete options.

    A compound Playwright selector is used so the nth() index is stable.  The
    closest dropdown container must also be visible; this filters out the
    stale QWFV dropdown of a previously focused field.
    """
    combined = ", ".join(selectors)
    try:
        locator = page.locator(combined)
        count = min(locator.count(), 60)
    except Exception:  # noqa: BLE001
        return []

    result: List[Suggestion] = []
    seen = set()
    for index in range(count):
        item = locator.nth(index)
        if not _is_visible(item):
            continue
        try:
            container_visible = item.evaluate(
                "el => { const c = el.closest('.q-autocomplete-suggestions,"
                " [role=\"listbox\"], .ui-autocomplete, .autocomplete-suggestions');"
                " return !c || !!c.offsetParent; }"
            )
        except Exception:  # noqa: BLE001
            container_visible = True
        if not container_visible:
            continue
        try:
            val = str(item.get_attribute("val") or "").strip()
            text = str(item.inner_text() or "").strip()
        except Exception:  # noqa: BLE001
            continue
        if not val and not text:
            continue
        key = (val, text)
        if key in seen:
            continue
        seen.add(key)
        result.append(Suggestion(val=val, text=text, locator=item))
    return result


def _click_suggestion(page: Any, suggestion: Suggestion) -> bool:
    try:
        suggestion.locator.click(timeout=3000)
        return True
    except Exception:  # noqa: BLE001
        pass
    # The QWFV option listens to mousedown; a raw mouse click is the required
    # "select with the mouse" fallback when locator.click is swallowed by an
    # overlay or a rapid re-render.
    try:
        box = suggestion.locator.bounding_box()
        if box:
            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


@dataclass
class SuggestionResult:
    selected: bool
    typed_value: str
    target: str
    match: Optional[SuggestionMatch] = None
    seen: List[str] = field(default_factory=list)
    error: Optional[str] = None


def type_and_select(
    page: Any,
    locator: Any,
    target: str,
    *,
    letter_delay_ms: int = 600,
    suggestion_selectors: Sequence[str] = DEFAULT_SUGGESTION_SELECTORS,
    timeout_ms: int = 15000,
) -> SuggestionResult:
    """Type ``target`` letter by letter and click the matching suggestion.

    After every letter the dropdown is inspected.  The requirement is a
    500-700 ms pause per letter; the caller validates that range, this function
    just honours it.
    """
    target = str(target or "").strip()
    seen: List[str] = []
    if not target:
        return SuggestionResult(False, "", target, error="empty target")

    clear_and_focus(locator, page)
    deadline = time.monotonic() + max(0, timeout_ms) / 1000.0

    for char in target:
        try:
            page.keyboard.type(char)
        except Exception as exc:  # noqa: BLE001
            return SuggestionResult(False, _read_value(locator), target, seen=seen, error=str(exc))
        try:
            page.wait_for_timeout(max(0, letter_delay_ms))
        except Exception:  # noqa: BLE001
            time.sleep(max(0, letter_delay_ms) / 1000.0)

        options = visible_suggestions(page, suggestion_selectors)
        for option in options:
            label = option.label
            if label and label not in seen:
                seen.append(label)
        match = match_suggestion(options, target)
        if match is not None:
            if _click_suggestion(page, match.suggestion):
                try:
                    page.wait_for_timeout(350)
                except Exception:  # noqa: BLE001
                    pass
                return SuggestionResult(
                    True, _read_value(locator), target, match=match, seen=seen
                )
            return SuggestionResult(
                False,
                _read_value(locator),
                target,
                match=match,
                seen=seen,
                error="suggestion was found but the mouse click failed",
            )

        if time.monotonic() >= deadline:
            break

    # One last check for widgets that debounce their request.
    try:
        page.wait_for_timeout(max(500, letter_delay_ms))
    except Exception:  # noqa: BLE001
        pass
    options = visible_suggestions(page, suggestion_selectors)
    for option in options:
        label = option.label
        if label and label not in seen:
            seen.append(label)
    match = match_suggestion(options, target)
    if match is not None and _click_suggestion(page, match.suggestion):
        return SuggestionResult(True, _read_value(locator), target, match=match, seen=seen)

    return SuggestionResult(False, _read_value(locator), target, seen=seen)


@dataclass
class AutofillResult:
    autofilled: bool
    value: str
    matches_target: bool
    waited_ms: int


def wait_for_city_autofill(
    form: AddressForm,
    target_city: str,
    timeout_ms: int = 8000,
    poll_ms: int = 200,
) -> AutofillResult:
    """Poll the city input after the postcode was entered.

    QWFV fills the city asynchronously, so a short poll is required before
    concluding that autofill did not happen.
    """
    started = time.monotonic()
    deadline = started + max(0, timeout_ms) / 1000.0
    while True:
        value = _read_value(form.city).strip()
        if value:
            wanted = normalize_text(target_city)
            actual = normalize_text(value)
            matches = not wanted or actual == wanted or actual.startswith(wanted + " ")
            return AutofillResult(True, value, matches, int((time.monotonic() - started) * 1000))
        if time.monotonic() >= deadline:
            return AutofillResult(False, "", False, int((time.monotonic() - started) * 1000))
        try:
            form.page.wait_for_timeout(poll_ms)
        except Exception:  # noqa: BLE001
            time.sleep(poll_ms / 1000.0)


@dataclass
class HouseNumberResult:
    added: bool
    separate_field: bool
    value: str
    error: Optional[str] = None


def append_house_number(form: AddressForm, house_no: str) -> HouseNumberResult:
    """Append ``" " + house_no`` after the street, or fill a separate field."""
    house_no = str(house_no or "").strip()
    if not house_no:
        return HouseNumberResult(False, False, "", error="empty house number")

    if form.house_no is not None and _is_visible(form.house_no):
        try:
            form.house_no.click(timeout=5000)
            form.house_no.fill(house_no)
            return HouseNumberResult(True, True, _read_value(form.house_no))
        except Exception as exc:  # noqa: BLE001
            return HouseNumberResult(False, True, "", error=str(exc))

    try:
        street_value = _read_value(form.street)
        if house_no in street_value.split():
            return HouseNumberResult(True, False, street_value)
        # QWFV can leave a trailing space after selecting a street suggestion;
        # do not turn that into a double space before the house number.
        separator = "" if street_value.endswith((" ", "\t")) else " "
        form.street.click(timeout=5000)
        form.page.keyboard.press("End")
        form.page.keyboard.type(separator + house_no)
        form.page.wait_for_timeout(200)
        return HouseNumberResult(True, False, _read_value(form.street))
    except Exception as exc:  # noqa: BLE001
        return HouseNumberResult(False, False, "", error=str(exc))


@dataclass
class AddressEntryResult:
    country: str
    country_label: str
    postcode: str
    city: str
    street: str
    house_no: str
    city_autofilled: bool
    city_suggestion_used: bool
    city_match: Optional[str]
    street_suggested: bool
    street_match: Optional[str]
    house_separate_field: bool
    suggestions_seen: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def run_address_scenario(
    page: Any,
    form: AddressForm,
    address: Address,
    *,
    letter_delay_ms: int = 600,
    autofill_timeout_ms: int = 8000,
    suggestion_selectors: Sequence[str] = DEFAULT_SUGGESTION_SELECTORS,
) -> AddressEntryResult:
    """Run the required order and never submit the order.

    The caller starts the screencast immediately before this function and
    stops it immediately after, so the whole function is the recorded core.
    """
    warnings: List[str] = []
    suggestions_seen: List[str] = []

    scroll_form_into_view(form)

    country = select_country(form, address.country, address.country_label)
    if not country.confirmed:
        raise AddressEntryError(country.error or "could not select Germany")

    # A country change can re-render the shipping form; re-resolve the fields.
    try:
        form = form.refresh(timeout_ms=8000)
    except AddressFormNotFound:
        warnings.append("address form did not refresh after country selection")

    # 1. Postcode: a real mouse click, then the digits.
    clear_and_focus(form.postcode, page)
    page.keyboard.type(address.postcode)
    page.wait_for_timeout(600)

    # 2. Autofill check.
    autofill = wait_for_city_autofill(
        form, address.city, timeout_ms=autofill_timeout_ms
    )
    city_autofilled = autofill.autofilled and autofill.matches_target
    city_suggestion_used = False
    city_match: Optional[str] = None

    if autofill.autofilled and not autofill.matches_target:
        warnings.append(
            "city autofilled with %r, expected %r; re-entering manually"
            % (autofill.value, address.city)
        )

    # 3. City: only if the extension did not already fill the expected value.
    if not city_autofilled:
        city_result = type_and_select(
            page,
            form.city,
            address.city,
            letter_delay_ms=letter_delay_ms,
            suggestion_selectors=suggestion_selectors,
        )
        suggestions_seen.extend(city_result.seen)
        city_suggestion_used = city_result.selected
        if city_result.match is not None:
            city_match = city_result.match.kind
        if not city_result.selected:
            warnings.append(
                "city %r was typed manually; suggestions=%r"
                % (address.city, city_result.seen[:10])
            )

    # 4. Street: always typed letter by letter (even if the theme pre-filled it).
    street_result = type_and_select(
        page,
        form.street,
        address.street,
        letter_delay_ms=letter_delay_ms,
        suggestion_selectors=suggestion_selectors,
    )
    suggestions_seen.extend(street_result.seen)
    street_suggested = street_result.selected
    street_match = street_result.match.kind if street_result.match is not None else None
    if not street_result.selected:
        warnings.append(
            "street %r was typed manually; suggestions=%r"
            % (address.street, street_result.seen[:10])
        )

    # 5. House number.
    house = append_house_number(form, address.house_no)
    if not house.added:
        warnings.append("house number was not appended: %s" % (house.error or "unknown"))

    result = AddressEntryResult(
        country=country.value or address.country,
        country_label=country.label or address.country_label,
        postcode=_read_value(form.postcode),
        city=_read_value(form.city),
        street=_read_value(form.street),
        house_no=address.house_no,
        city_autofilled=city_autofilled,
        city_suggestion_used=city_suggestion_used,
        city_match=city_match,
        street_suggested=street_suggested,
        street_match=street_match,
        house_separate_field=house.separate_field,
        suggestions_seen=suggestions_seen,
        warnings=warnings,
    )

    # Sanity check: the video must show a complete address, not an empty form.
    if not result.postcode:
        raise AddressEntryError("postcode field is empty after entry")
    if not result.city:
        raise AddressEntryError("city field is empty after entry")
    if not result.street:
        raise AddressEntryError("street field is empty after entry")
    if address.house_no and address.house_no not in result.street and address.house_no not in result.house_no:
        raise AddressEntryError("house number is missing after entry")
    return result
