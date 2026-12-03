"""Playwright integration test for the address scenario.

The test injects a small fake QWFV content script that mimics the vendor DOM:
``.q-autocomplete-suggestions`` / ``.q-autocomplete-suggestion[val]``,
``qautocomplete="on"`` markers, async city autofill and mousedown selection.
No extension, network or database is required.

Marked ``integration``; the CI unit job (which has no Playwright) skips it.
"""

from __future__ import annotations

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")

import address_entry as ae


HTML = """
<!doctype html>
<html><body>
<form class="form form-shipping-address" id="co-shipping-form">
  <select name="country_id" id="country">
    <option value="AT">Österreich</option>
    <option value="DE">Deutschland</option>
    <option value="CH">Schweiz</option>
  </select>
  <input name="postcode" id="postcode">
  <input name="city" id="city">
  <input name="street[0]" id="street">
  <input name="street[1]" id="street2">
</form>
<script>
(() => {
  const postcode = document.querySelector('#postcode');
  const city = document.querySelector('#city');
  const street = document.querySelector('#street');
  for (const el of [postcode, city, street]) el.setAttribute('qautocomplete', 'on');

  function hide(input) {
    const old = input.__box;
    if (old) old.remove();
    input.__box = null;
  }
  function show(input, options) {
    hide(input);
    const box = document.createElement('div');
    box.className = 'q-autocomplete-suggestions';
    box.style.position = 'absolute';
    box.style.left = '10px';
    box.style.top = '200px';
    box.style.display = 'block';
    box.style.background = '#fff';
    box.style.border = '1px solid #333';
    box.style.zIndex = '9999';
    for (const item of options) {
      const option = document.createElement('div');
      option.className = 'q-autocomplete-suggestion';
      option.setAttribute('val', item.val);
      option.textContent = item.text;
      option.style.padding = '4px';
      option.style.cursor = 'pointer';
      option.addEventListener('mousedown', (event) => {
        event.preventDefault();
        input.value = item.val;
        input.setAttribute('qvalue', 'true');
        hide(input);
      });
      box.appendChild(option);
    }
    document.body.appendChild(box);
    input.__box = box;
  }

  postcode.addEventListener('keyup', () => {
    city.value = '';
    if (postcode.value.length >= 5) {
      setTimeout(() => {
        city.value = 'Berlin';
        city.setAttribute('qvalue', 'true');
        hide(city);
      }, 200);
    }
  });

  city.addEventListener('keyup', () => {
    const value = city.value.toLowerCase();
    if (value.startsWith('ham')) {
      show(city, [{val: 'Hamburg', text: 'Hamburg'}]);
    } else if (value.startsWith('ber')) {
      show(city, [
        {val: 'Berlin', text: '10115 Berlin'},
        {val: 'Bernau', text: '16321 Bernau'}
      ]);
    } else {
      hide(city);
    }
  });

  street.addEventListener('keyup', () => {
    const value = street.value.toLowerCase();
    if (value.startsWith('han')) {
      show(street, [
        {val: 'Hannoversche Str.', text: 'Hannoversche Str., Berlin'},
        {val: 'Hauptstr.', text: 'Hauptstr., Berlin'}
      ]);
    } else if (value.startsWith('haupt')) {
      show(street, [{val: 'Hauptstr.', text: 'Hauptstr., Berlin'}]);
    } else {
      hide(street);
    }
  });
})();
</script>
</body></html>
"""


def _run_scenario(city: str, street: str):
    with playwright_sync.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 720})
            page.set_content(HTML)
            form = ae.find_address_form(page, timeout_ms=5000)
            marker = ae.wait_for_extension_marker(form, timeout_ms=3000)
            assert marker.active, marker.fields
            address = ae.Address(
                postcode="10115",
                city=city,
                street=street,
                house_no="12",
                country="DE",
                country_label="Deutschland",
            )
            result = ae.run_address_scenario(
                page,
                form,
                address,
                letter_delay_ms=500,
                autofill_timeout_ms=2500,
            )
            return result
        finally:
            browser.close()


@pytest.mark.integration
def test_postcode_autofills_city_and_street_suggestion_is_clicked():
    result = _run_scenario("Berlin", "Hannoversche Straße")
    assert result.postcode == "10115"
    assert result.city == "Berlin"
    assert result.city_autofilled is True
    assert result.city_suggestion_used is False
    assert result.street_suggested is True
    assert result.street_match is not None
    assert result.street.startswith("Hannoversche Str.")
    assert result.street.endswith(" 12")


@pytest.mark.integration
def test_unexpected_autofill_is_replaced_by_letter_by_letter_city_selection():
    result = _run_scenario("Hamburg", "Hannoversche Straße")
    assert result.city_autofilled is False
    assert result.city_suggestion_used is True
    assert result.city == "Hamburg"
    assert result.street_suggested is True
    assert result.street.startswith("Hannoversche Str.")
    assert result.street.endswith(" 12")
