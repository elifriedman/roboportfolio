from playwright.sync_api import sync_playwright, expect

from .ibkr_session import gateway_url


def login_to_ibkr(username: str, password: str, url: str | None = None):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True).new_context(ignore_https_errors=True)
        page = browser.new_page()
        page.goto(gateway_url() if url is None else url)
        page.get_by_label("Username").fill(username)
        page.get_by_label("Password", exact=True).fill(password)
        page.get_by_role("button", name="Login").locator("visible=true").click()
        expect(page.get_by_text("Open the IBKR notification on your phone")).to_be_visible()
        try:
            expect(page.locator("body")).to_have_text("Client login succeeds", timeout=36000)
            return True
        except AssertionError:
            page.screenshot(path="ibkr_login_failure.png")
        return False
