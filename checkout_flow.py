"""checkout_flow.py - deterministic Magento cart -> checkout navigation.

Recording must start exactly when the delivery-address form becomes
visible. This module therefore uses plain Playwright instead of a slow
agent loop, with Magento selector knowledge and ground-truth cart checks:

* dismiss cookie/consent overlays before every interaction;
* detect Cloudflare and non-Magento platforms and stop honestly;
* add a product to the cart and verify ``mage-cache-storage`` independently;
* go to the cart, press "Zur Kasse"/"Proceed to Checkout" and reach the
  shipping address form without submitting an order.

The module has no top-level Playwright import, so its pure helpers can be
tested without a browser.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urljoin, urlsplit

import address_entry

LOG = logging.getLogger("checkout")

#: Consent managers and cookie banners seen on German Magento shops.
ACCEPT_TEXTS: Sequence[str] = (
    "Alle akzeptieren",
    "Alles akzeptieren",
    "Akzeptieren",
    "Ich stimme zu",
    "Zustimmen",
    "Einverstanden",
    "Accept all",
    "Allow all",
    "I agree",
    "Agree",
    "Accept",
    "OK",
)

ACCEPT_SELECTORS: Sequence[str] = (
    "#onetrust-accept-btn-handler",
    "[data-testid='uc-accept-all-button']",
    "[data-testid='uc-accept-all']",
    "button#accept-cookie",
    "button.cc-allow",
    "a.cc-btn.cc-allow",
    "[data-role='accept']",
    ".cookie-consent-accept",
    ".consent-accept",
)

CLOSE_SELECTORS: Sequence[str] = (
    "button[aria-label*='close' i]",
    "button[aria-label*='schließen' i]",
    ".modal-close",
    ".close",
    "[data-dismiss='modal']",
    "button.close",
)

CLOUDFLARE_SELECTORS: Sequence[str] = (
    "#challenge-form",
    "#challenge-running",
    "#challenge-stage",
    ".cf-browser-verification",
    "iframe[src*='challenges.cloudflare.com']",
)

ADD_TO_CART_SELECTORS: Sequence[str] = (
    "button#product-addtocart-button",
    "button.product-addtocart-button",
    "button.action.tocart",
    "button.tocart.primary",
    "button.tocart",
    "button[title*='Warenkorb']",
    "button[title*='Add to Cart']",
    "button[title*='In den Warenkorb']",
    "button:has-text('In den Warenkorb')",
    "button:has-text('Add to Cart')",
    "button:has-text('Ajouter au panier')",
    "form[action*='checkout/cart/add'] button[type='submit']",
    "button.single_add_to_cart_button",
)

PRODUCT_LINK_SELECTORS: Sequence[str] = (
    "a.product-item-link",
    ".product-item a.product",
    ".product-item-photo",
    ".product-item a",
    "a[href*='.html']",
    "a[href*='/product/']",
)

CART_LINK_SELECTORS: Sequence[str] = (
    "a[href*='/checkout/cart/']",
    "a.showcart",
    "a[href*='checkout/cart']",
    "a[href*='/cart']",
    "a:has-text('Warenkorb')",
    "a:has-text('Cart')",
)

PROCEED_SELECTORS: Sequence[str] = (
    "button[data-role='proceed-to-checkout']",
    "button:has-text('Zur Kasse')",
    "a:has-text('Zur Kasse')",
    "button:has-text('Proceed to Checkout')",
    "a:has-text('Proceed to Checkout')",
    "button:has-text('Checkout')",
    "a:has-text('Checkout')",
    "button:has-text('Kasse')",
)

GUEST_SELECTORS: Sequence[str] = (
    "button:has-text('Als Gast fortfahren')",
    "button:has-text('Continue as Guest')",
    "button:has-text('Gast bestellen')",
    "button:has-text('Guest')",
    "a:has-text('Als Gast')",
    "a:has-text('Continue as Guest')",
)

EMAIL_SELECTORS: Sequence[str] = (
    "input[type='email']",
    "input[name='username']",
    "input[name*='email' i]",
)


class CheckoutError(RuntimeError):
    """A recoverable navigation failure."""


@dataclass
class CartResult:
    added: bool
    found: bool
    summary_count: int
    items_count: int
    items: List[str] = field(default_factory=list)
    subtotal: Any = None
    read_from: str = ""
    error: Optional[str] = None


@dataclass
class CheckoutResult:
    status: str
    platform: str = "unknown"
    cloudflare: Dict[str, Any] = field(default_factory=dict)
    cart: Optional[CartResult] = None
    checkout_url: str = ""
    form: Any = None
    error: Optional[str] = None


def normalize_url(url: Optional[str]) -> Optional[str]:
    """``shop.de`` -> ``https://shop.de``; reject non-http(s) values."""
    text = (url or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "https://" + text
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return text


def host_of(url: Optional[str]) -> str:
    try:
        return (urlsplit(url or "").hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _is_visible(locator: Any) -> bool:
    try:
        return bool(locator.is_visible())
    except Exception:  # noqa: BLE001
        return False


def _first_visible(page: Any, selectors: Sequence[str], limit: int = 20) -> Optional[Any]:
    for selector in selectors:
        try:
            locator = page.locator(selector)
            count = min(locator.count(), limit)
        except Exception:  # noqa: BLE001
            continue
        for index in range(count):
            item = locator.nth(index)
            if _is_visible(item):
                return item
    return None


def _click_first(page: Any, selectors: Sequence[str], timeout: int = 4000) -> Optional[Any]:
    locator = _first_visible(page, selectors)
    if locator is None:
        return None
    try:
        locator.click(timeout=timeout)
    except Exception:  # noqa: BLE001
        try:
            locator.click(timeout=timeout, force=True)
        except Exception:  # noqa: BLE001
            return None
    return locator


def _safe_text(page: Any, limit: int = 5000) -> str:
    """Visible body text, bounded; useful for Cloudflare markers."""
    try:
        return str(page.locator("body").inner_text(timeout=1500) or "")[:limit]
    except Exception:  # noqa: BLE001
        return ""


def dismiss_overlays(page: Any, logger: logging.Logger = LOG, attempts: int = 3) -> bool:
    """Best-effort dismissal of cookie/consent layers and popups."""
    clicked = False
    for _ in range(max(1, attempts)):
        target = _first_visible(page, ACCEPT_SELECTORS)
        if target is not None:
            try:
                target.click(timeout=3000)
                clicked = True
                page.wait_for_timeout(400)
                continue
            except Exception:  # noqa: BLE001
                pass

        # Text-based buttons/links, preferring "accept all" variants.
        for text in ACCEPT_TEXTS:
            escaped = text.replace("'", "\\'")
            selector = (
                "button:has-text('%s'), a:has-text('%s'), "
                "[role='button']:has-text('%s')" % (escaped, escaped, escaped)
            )
            try:
                locator = page.locator(selector).first
            except Exception:  # noqa: BLE001
                continue
            if not _is_visible(locator):
                continue
            try:
                locator.click(timeout=3000)
                clicked = True
                page.wait_for_timeout(400)
                break
            except Exception:  # noqa: BLE001
                continue

        # Close buttons are a last resort (they can also close the cookie box).
        if not clicked:
            close = _first_visible(page, CLOSE_SELECTORS)
            if close is not None:
                try:
                    close.click(timeout=2000)
                    clicked = True
                    page.wait_for_timeout(300)
                except Exception:  # noqa: BLE001
                    pass

        try:
            page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001
            pass
    return clicked


def detect_cloudflare(page: Any) -> Dict[str, Any]:
    """Detect an *active* Cloudflare challenge without fighting it.

    A ``cf_clearance`` cookie is left behind after a solved challenge and is
    common on normal Cloudflare-fronted shops; it must not turn every page into
    a false "blocked" result.  Only a challenge page/title/iframe/body marker
    is treated as blocked; cookie names are appended as supporting evidence.
    """
    strong_markers: List[str] = []
    try:
        title = str(page.title() or "").lower()
    except Exception:  # noqa: BLE001
        title = ""
    if "just a moment" in title or "attention required" in title:
        strong_markers.append("title:%s" % title[:80])

    for selector in CLOUDFLARE_SELECTORS:
        try:
            locator = page.locator(selector)
            if locator.count() and _is_visible(locator.first):
                strong_markers.append(selector)
        except Exception:  # noqa: BLE001
            continue

    body = _safe_text(page).lower()
    if "just a moment" in body or "attention required" in body:
        strong_markers.append("body")

    cookie_markers: List[str] = []
    try:
        cookies = page.context.cookies()
    except Exception:  # noqa: BLE001
        cookies = []
    for cookie in cookies:
        name = str(cookie.get("name") or "")
        if name in ("__cf_bm", "cf_clearance"):
            cookie_markers.append("cookie:%s" % name)

    unique = list(dict.fromkeys(strong_markers))
    if unique:
        # Cookies are evidence only when a real challenge is present.
        unique.extend(marker for marker in cookie_markers if marker not in unique)
    return {"blocked": bool(unique), "markers": unique}


def detect_platform(page: Any) -> str:
    """Return ``magento``/``shopify``/``woocommerce``/``shopware``/``unknown``."""
    try:
        data = page.evaluate(
            """() => {
              const html = (document.documentElement.innerHTML || '').slice(0, 300000);
              const keys = Object.keys(localStorage || {});
              return {
                shopify: !!window.Shopify,
                shopware: !!window.shopware,
                woo: /woocommerce|wp-content|wp-json/i.test(html),
                magento: keys.includes('mage-cache-storage') ||
                         /Magento|mage\\/cookies|static\\/version/i.test(html)
              };
            }"""
        )
    except Exception:  # noqa: BLE001
        return "unknown"
    if not isinstance(data, dict):
        return "unknown"
    if data.get("shopify"):
        return "shopify"
    if data.get("shopware"):
        return "shopware"
    if data.get("woo"):
        return "woocommerce"
    if data.get("magento"):
        return "magento"
    return "unknown"


def read_magento_cart(page: Any) -> Dict[str, Any]:
    """Ground truth: read ``localStorage['mage-cache-storage']`` in the page."""
    try:
        return page.evaluate(
            """() => {
              const raw = localStorage.getItem('mage-cache-storage');
              if (raw == null) return {found: false};
              let data = null;
              try { data = JSON.parse(raw); } catch (e) { return {found: true, error: 'invalid JSON'}; }
              const cart = (data && data.cart) ? data.cart : {};
              const items = Array.isArray(cart.items) ? cart.items : [];
              return {
                found: true,
                summary_count: Number(cart.summary_count || 0),
                items_count: Number(cart.items_count || items.length || 0),
                items: items.map(i => i && (i.name || i.product_name || i.sku)).filter(Boolean),
                subtotal: cart.subtotalAmount || cart.subtotal || null
              };
            }"""
        )
    except Exception as exc:  # noqa: BLE001
        return {"found": False, "error": str(exc)}


def normalize_cart(data: Optional[Dict[str, Any]], read_from: str = "") -> CartResult:
    data = data or {}
    summary = int(data.get("summary_count") or 0)
    items_count = int(data.get("items_count") or 0)
    items = [str(item) for item in (data.get("items") or []) if item]
    return CartResult(
        added=bool(summary > 0 or items_count > 0 or items),
        found=bool(data.get("found")),
        summary_count=summary,
        items_count=items_count,
        items=items,
        subtotal=data.get("subtotal"),
        read_from=read_from or str(data.get("read_from") or ""),
        error=data.get("error"),
    )


def _cart_counter_visible(page: Any) -> int:
    """Fallback cart check for shops that do not expose mage-cache-storage."""
    for selector in (".counter-number", ".counter.qty .counter", "[data-block='minicart'] .counter"):
        try:
            locator = page.locator(selector).first
            if not _is_visible(locator):
                continue
            text = str(locator.inner_text(timeout=1500) or "")
            match = re.search(r"\d+", text)
            if match:
                return int(match.group(0))
        except Exception:  # noqa: BLE001
            continue
    return 0


def _satisfy_required_options(page: Any) -> None:
    """Pick the first valid option for visible required product options."""
    try:
        selects = page.locator("form select")
        for index in range(min(selects.count(), 20)):
            select = selects.nth(index)
            if not _is_visible(select):
                continue
            try:
                value = select.evaluate(
                    "el => { for (const o of el.options) { if (!o.disabled && o.value) return o.value; } return ''; }"
                )
                if value:
                    select.select_option(value=str(value), timeout=2000)
            except Exception:  # noqa: BLE001
                continue

        radios = page.locator("input[type='radio'][required]")
        seen_names = set()
        for index in range(min(radios.count(), 30)):
            radio = radios.nth(index)
            if not _is_visible(radio):
                continue
            name = radio.get_attribute("name") or ""
            if name in seen_names:
                continue
            seen_names.add(name)
            try:
                radio.check(timeout=2000)
            except Exception:  # noqa: BLE001
                pass

        checkboxes = page.locator("input[type='checkbox'][required]")
        for index in range(min(checkboxes.count(), 20)):
            checkbox = checkboxes.nth(index)
            if _is_visible(checkbox):
                try:
                    checkbox.check(timeout=2000)
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass


def _open_first_product(page: Any) -> bool:
    link = _first_visible(page, PRODUCT_LINK_SELECTORS)
    if link is None:
        return False
    try:
        link.click(timeout=5000)
        page.wait_for_timeout(1200)
        dismiss_overlays(page)
        return True
    except Exception:  # noqa: BLE001 - carousel tiles can be outside the viewport
        pass
    # The deterministic navigation fallback: read the product href and open it.
    try:
        href = link.get_attribute("href")
        if href:
            page.goto(urljoin(page.url, href), wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1500)
            dismiss_overlays(page)
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def add_to_cart(page: Any, logger: logging.Logger = LOG) -> CartResult:
    """Add the first product and verify the Magento cart independently."""
    dismiss_overlays(page)
    button = _first_visible(page, ADD_TO_CART_SELECTORS)
    if button is None:
        if not _open_first_product(page):
            return CartResult(False, False, 0, 0, error="no product / add-to-cart button found")
        button = _first_visible(page, ADD_TO_CART_SELECTORS)
    if button is None:
        return CartResult(False, False, 0, 0, error="product page has no add-to-cart button")

    _satisfy_required_options(page)
    dismiss_overlays(page)
    try:
        button.click(timeout=8000)
    except Exception:  # noqa: BLE001
        try:
            button.click(timeout=8000, force=True)
        except Exception as exc:  # noqa: BLE001
            return CartResult(False, False, 0, 0, error="add-to-cart click failed: %s" % exc)

    # Magento updates localStorage asynchronously.
    deadline = time.monotonic() + 15
    last: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = read_magento_cart(page)
        cart = normalize_cart(last, page.url)
        if cart.added:
            return cart
        counter = _cart_counter_visible(page)
        if counter > 0:
            return CartResult(True, bool(last.get("found")), counter, counter, read_from=page.url)
        page.wait_for_timeout(400)

    cart = normalize_cart(last, page.url)
    if not cart.added:
        counter = _cart_counter_visible(page)
        if counter > 0:
            cart = CartResult(True, bool(last.get("found")), counter, counter, read_from=page.url)
        else:
            cart.error = cart.error or "cart is still empty after add-to-cart"
    return cart


def open_checkout(page: Any, base_url: str, logger: logging.Logger = LOG) -> str:
    """Open the cart and press proceed; fall back to direct /checkout/."""
    dismiss_overlays(page)
    cart_link = _first_visible(page, CART_LINK_SELECTORS)
    if cart_link is not None:
        try:
            cart_link.click(timeout=5000)
            page.wait_for_timeout(1200)
        except Exception:  # noqa: BLE001
            try:
                page.goto(urljoin(base_url, "/checkout/cart/"), wait_until="domcontentloaded", timeout=45000)
            except Exception:  # noqa: BLE001
                pass
    else:
        try:
            page.goto(urljoin(base_url, "/checkout/cart/"), wait_until="domcontentloaded", timeout=45000)
        except Exception:  # noqa: BLE001
            pass

    dismiss_overlays(page)
    proceed = _first_visible(page, PROCEED_SELECTORS)
    if proceed is not None:
        try:
            proceed.click(timeout=6000)
            page.wait_for_timeout(1500)
        except Exception:  # noqa: BLE001
            pass

    # If the proceed click left us on the cart page, go to /checkout/ directly.
    # "checkout.html" and "/checkout/" both count as checkout; only the cart
    # page (or a non-checkout URL) triggers the fallback.
    current = page.url.lower()
    if "checkout" not in current or "/checkout/cart/" in current:
        try:
            page.goto(urljoin(base_url, "/checkout/"), wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1500)
        except Exception:  # noqa: BLE001
            pass
    return page.url


def _guest_or_continue(page: Any) -> bool:
    guest = _first_visible(page, GUEST_SELECTORS)
    if guest is not None:
        try:
            guest.click(timeout=4000)
            page.wait_for_timeout(1200)
            return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _fill_guest_email_if_needed(page: Any, email: str) -> bool:
    """Fill the email only when the checkout hides the address form behind it."""
    field = _first_visible(page, EMAIL_SELECTORS)
    if field is None:
        return False
    try:
        field.fill(email)
        for selector in (
            "button:has-text('Continue')",
            "button:has-text('Weiter')",
            "button:has-text('Fortfahren')",
            "button[type='submit']",
        ):
            button = page.locator(selector).first
            if _is_visible(button):
                button.click(timeout=4000)
                page.wait_for_timeout(1200)
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _has_login_wall(page: Any) -> bool:
    try:
        password = page.locator("input[type='password']")
        return password.count() > 0 and _is_visible(password.first)
    except Exception:  # noqa: BLE001
        return False


def reach_checkout(
    page: Any,
    base_url: str,
    *,
    logger: logging.Logger = LOG,
    checkout_timeout: float = 60.0,
    guest_email: str = "guest@example.com",
) -> CheckoutResult:
    """Drive ``base_url`` to a visible shipping-address form.

    Returns ``status == "ready"`` with ``form`` set, or an honest failure
    status.  The function never submits an order and never fills unrelated
    fields unless the shop hides the address form behind a guest-email step.
    """
    url = normalize_url(base_url)
    if url is None:
        return CheckoutResult("navigation_failed", error="invalid web URL")

    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception as exc:  # noqa: BLE001
        return CheckoutResult("navigation_failed", error="cannot open %s: %s" % (url, exc))

    dismiss_overlays(page)
    cloudflare = detect_cloudflare(page)
    if cloudflare["blocked"]:
        return CheckoutResult(
            "cloudflare_blocked",
            cloudflare=cloudflare,
            checkout_url=page.url,
            error="Cloudflare challenge: %s" % ", ".join(cloudflare["markers"]),
        )

    platform = detect_platform(page)
    logger.info("platform=%s url=%s", platform, page.url)
    if platform not in ("magento", "unknown"):
        return CheckoutResult(
            "platform_mismatch",
            platform=platform,
            checkout_url=page.url,
            error="non-Magento platform: %s" % platform,
        )

    if _has_login_wall(page):
        return CheckoutResult(
            "login_required",
            platform=platform,
            checkout_url=page.url,
            error="login/password wall before checkout",
        )

    cart = add_to_cart(page, logger)
    logger.info("cart added=%s count=%s", cart.added, cart.summary_count)
    if not cart.added:
        return CheckoutResult(
            "add_to_cart_failed",
            platform=platform,
            cart=cart,
            checkout_url=page.url,
            error=cart.error or "cart is empty",
        )

    checkout_url = open_checkout(page, url, logger)
    dismiss_overlays(page)
    cloudflare = detect_cloudflare(page)
    if cloudflare["blocked"]:
        return CheckoutResult(
            "cloudflare_blocked",
            platform=platform,
            cloudflare=cloudflare,
            cart=cart,
            checkout_url=checkout_url,
            error="Cloudflare challenge on checkout",
        )

    # Wait for the address form.  Guest/email handling is done only if the
    # form is hidden, never after it appeared.
    deadline = time.monotonic() + max(5.0, checkout_timeout)
    form = None
    last_error = None
    guest_attempted = False
    email_attempted = False
    while time.monotonic() < deadline:
        try:
            form = address_entry.find_address_form(page, timeout_ms=2500)
            break
        except address_entry.AddressFormNotFound as exc:
            last_error = exc
        if _has_login_wall(page):
            return CheckoutResult(
                "login_required",
                platform=platform,
                cart=cart,
                checkout_url=page.url,
                error="login/password wall on checkout",
            )
        dismiss_overlays(page)
        if not guest_attempted and _guest_or_continue(page):
            guest_attempted = True
            continue
        if not email_attempted and _fill_guest_email_if_needed(page, guest_email):
            email_attempted = True
            continue
        page.wait_for_timeout(500)

    if form is None:
        # A last chance after an AJAX step has settled.
        try:
            form = address_entry.find_address_form(page, timeout_ms=3000)
        except address_entry.AddressFormNotFound:
            pass

    if form is None:
        return CheckoutResult(
            "checkout_failed",
            platform=platform,
            cart=cart,
            checkout_url=page.url,
            error=str(last_error or "address form did not appear"),
        )

    address_entry.scroll_form_into_view(form)
    return CheckoutResult(
        "ready",
        platform=platform,
        cart=cart,
        checkout_url=page.url,
        form=form,
    )
