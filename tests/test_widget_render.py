"""The chat widget as a browser draws it (Playwright + Chromium; skipped if they aren't installed).

No server and no model: the page, widget.js and the /web/* API are all answered by page.route."""

import json

import pytest

from tests.conftest import ROOT

sync_api = pytest.importorskip("playwright.sync_api", reason="pip install -r requirements-dev.txt")

HOST = "https://shop.test"
NUMBER = "254700000001"
PAGE = f'<!doctype html><html><body><script src="{HOST}/static/widget.js" data-shop="herbs" defer></script></body></html>'
CONFIG = {"shop_id": "herbs", "name": "Test Herbs", "color": "#1f7a4d", "demo": True, "greeting": "Hi!"}


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # browser not downloaded
            pytest.skip(f"Chromium not available ({e.__class__.__name__}): run `playwright install chromium`")
        yield b
        b.close()


def widget_reply(browser, reply: dict):
    """Open a page with the widget, send one message, answer it with `reply`; return the shadow root's
    last assistant message as (visible text, button text, button href)."""
    page = browser.new_page()
    widget = (ROOT / "static/widget.js").read_text()

    def handle(route):
        url = route.request.url
        if url.endswith("/static/widget.js"):
            route.fulfill(body=widget, content_type="text/javascript")
        elif "/web/config/" in url:
            route.fulfill(json=CONFIG)
        elif url.endswith("/web/chat"):
            route.fulfill(body=json.dumps(reply), content_type="application/json")
        else:
            route.fulfill(body=PAGE, content_type="text/html")

    page.route(f"{HOST}/**", handle)
    page.goto(f"{HOST}/")
    page.wait_for_function("() => window.JBNChat && document.querySelector('[data-jbnchat]')")
    page.locator("[data-jbnchat] .bub").click()
    page.wait_for_function("() => document.querySelector('[data-jbnchat]').shadowRoot.querySelectorAll('.m.a').length")
    page.locator("[data-jbnchat] textarea").fill("Do you deliver to Westlands?")
    page.locator("[data-jbnchat] textarea").press("Enter")
    last = page.locator("[data-jbnchat] .m.a").last
    last.locator("a.wa").wait_for()
    text = last.evaluate("m => Array.from(m.childNodes).filter(n => !(n.classList && n.classList.contains('wa')))"
                         ".map(n => n.textContent).join('')")
    button = last.locator("a.wa")
    out = text, button.inner_text(), button.get_attribute("href")
    page.close()
    return out


def test_a_wa_me_link_in_the_text_renders_as_a_button(browser):
    link = f"https://wa.me/{NUMBER}?text=Hi%20Test%20Herbs"
    text, label, href = widget_reply(browser, {"reply": f"Chat with the team on WhatsApp: {link}", "handoff": True,
                                               "whatsapp_url": None, "whatsapp_label": None})
    assert text == "Chat with the team on WhatsApp"
    assert NUMBER not in text and "wa.me" not in text
    assert label == "Continue on WhatsApp" and href == link


def test_the_servers_button_link_wins_and_the_text_stays_clean(browser):
    link = f"https://wa.me/{NUMBER}?text=Hi"
    text, label, href = widget_reply(browser, {"reply": "We deliver there. See wa.me/254799999999 for fees.",
                                               "handoff": True, "whatsapp_url": link,
                                               "whatsapp_label": "Chat on WhatsApp"})
    assert "wa.me" not in text and "254799999999" not in text and NUMBER not in text
    assert label == "Continue on WhatsApp" and href == link
