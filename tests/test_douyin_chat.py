from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Error as PlaywrightError, sync_playwright

from douyin_fire.config import Friend
from douyin_fire.douyin_chat import ContactMismatchError, ContactNotFoundError, DouyinChatClient, LoginExpiredError, SendUncertainError


@pytest.fixture()
def fixture_page() -> object:
    fixture = Path(__file__).parent / "fixtures" / "douyin_chat.html"
    with sync_playwright() as browser:
        try:
            chromium = browser.chromium.launch(channel="chrome", headless=True)
        except PlaywrightError as error:
            if "Executable doesn't exist" in str(error):
                pytest.skip("Playwright Chromium is not installed")
            raise
        page = chromium.new_page()
        page.goto(fixture.as_uri())
        yield page
        chromium.close()


def _prepared_client(page: object) -> DouyinChatClient:
    fixture_url = page.url
    client = DouyinChatClient.from_test_page(page, allowed_url=fixture_url)
    friend = Friend(remark="固定备注A", enabled=True)
    client.prepare_contact(friend)
    client.assert_pre_send_conditions(friend)
    return client


def test_remark_search_selects_exact_result_and_new_outgoing_message_confirms_send(fixture_page: object) -> None:
    client = _prepared_client(fixture_page)

    client.send_and_verify(Friend("固定备注A", True), "🔥")

    assert fixture_page.locator('input[placeholder="搜索"]').input_value() == "固定备注A"
    assert fixture_page.locator(".RightPanelHeader .title").inner_text() == "固定备注A"
    assert fixture_page.locator('[data-outgoing="true"]').inner_text() == "🔥"


def test_live_douyin_outgoing_class_confirms_send(fixture_page: object) -> None:
    fixture_page.locator("#send-mode").select_option("live-outgoing")
    client = _prepared_client(fixture_page)

    client.send_and_verify(Friend(remark="固定备注A", enabled=True), "🔥")

    assert fixture_page.locator(".MessageItemTextcontainer.MessageItemTextisFromMe").inner_text() == "🔥"


@pytest.mark.parametrize("mode", ["clear-only", "incoming", "hidden-outgoing", "mismatched-outgoing"])
def test_unproven_send_outcomes_are_uncertain(fixture_page: object, mode: str) -> None:
    fixture_page.locator("#send-mode").select_option(mode)
    client = _prepared_client(fixture_page)

    with pytest.raises(SendUncertainError):
        client.send_and_verify(Friend("固定备注A", True), "🔥")


def test_existing_matching_outgoing_message_does_not_confirm_new_send(fixture_page: object) -> None:
    fixture_page.evaluate(
        """() => {
            const old = document.createElement('div');
            old.dataset.outgoing = 'true';
            old.textContent = '🔥';
            document.querySelector('#thread').append(old);
        }"""
    )
    fixture_page.locator("#send-mode").select_option("clear-only")
    client = _prepared_client(fixture_page)

    with pytest.raises(SendUncertainError):
        client.send_and_verify(Friend("固定备注A", True), "🔥")


def test_missing_remark_fails_closed(fixture_page: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(DouyinChatClient, "SEARCH_RESULT_TIMEOUT_SECONDS", 0.01)
    client = DouyinChatClient.from_test_page(fixture_page, allowed_url=fixture_page.url)

    with pytest.raises(ContactNotFoundError):
        client.prepare_contact(Friend(remark="不存在的备注", enabled=True))


def test_duplicate_exact_remarks_fail_closed(fixture_page: object) -> None:
    fixture_page.evaluate(
        """() => {
            const copy = document.querySelector('.SearchPanelitem').cloneNode(true);
            copy.hidden = false;
            document.querySelector('#results').append(copy);
        }"""
    )
    client = DouyinChatClient.from_test_page(fixture_page, allowed_url=fixture_page.url)

    with pytest.raises(ContactMismatchError):
        client.prepare_contact(Friend(remark="固定备注A", enabled=True))


def test_title_change_after_opening_fails_before_send(fixture_page: object) -> None:
    client = DouyinChatClient.from_test_page(fixture_page, allowed_url=fixture_page.url)
    friend = Friend(remark="固定备注A", enabled=True)
    client.prepare_contact(friend)
    fixture_page.locator(".RightPanelHeader .title").evaluate("node => { node.textContent = '错误备注'; }")

    with pytest.raises(ContactMismatchError):
        client.assert_pre_send_conditions(friend)


def test_contact_header_can_load_after_previous_fixed_delay(fixture_page: object) -> None:
    fixture_page.locator(".SearchPanelitemchat_btn").first.evaluate(
        """button => button.addEventListener('click', () => {
            const title = document.querySelector('.RightPanelHeader .title');
            title.textContent = '加载中';
            setTimeout(() => { title.textContent = '固定备注A'; }, 1800);
        })"""
    )
    client = DouyinChatClient.from_test_page(fixture_page, allowed_url=fixture_page.url)
    friend = Friend(remark="固定备注A", enabled=True)
    client.prepare_contact(friend)
    client.assert_pre_send_conditions(friend)
    assert fixture_page.locator('[data-outgoing="true"]').count() == 0


def test_screenshot_is_written_for_local_fixture(fixture_page: object, tmp_path: Path) -> None:
    client = _prepared_client(fixture_page)

    output = tmp_path / "dry-run.png"
    client.screenshot(output)

    assert output.exists()
    assert output.stat().st_size > 0


def test_local_fixture_requires_explicit_test_url_injection(fixture_page: object) -> None:
    client = DouyinChatClient.from_page(fixture_page)

    with pytest.raises(ContactMismatchError):
        client.prepare_contact(Friend(remark="固定备注A", enabled=True))


class _URLOnlyPage:
    def __init__(self, url: str) -> None:
        self.url = url


class _LoginRedirectPage(_URLOnlyPage):
    def __init__(self, redirect_url: str) -> None:
        super().__init__("about:blank")
        self.redirect_url = redirect_url

    def goto(self, *_args: object, **_kwargs: object) -> None:
        self.url = self.redirect_url


@pytest.mark.parametrize(
    "url",
    [
        "http://www.douyin.com/chat",
        "https://douyin.com/chat",
        "https://www.douyin.com/other",
        "https://www.douyin.com/chat/",
        "https://www.douyin.com:8443/chat",
        "https://www.douyin.com:invalid/chat",
        "https://www.douyin.com@evil.example/chat",
    ],
)
def test_invalid_production_origins_fail_closed(url: str) -> None:
    client = DouyinChatClient.from_page(_URLOnlyPage(url))

    with pytest.raises(ContactMismatchError):
        client._assert_chat_origin()


def test_login_redirect_is_reported_as_expired_login() -> None:
    client = DouyinChatClient.from_page(_URLOnlyPage("https://www.douyin.com/login"))

    with pytest.raises(LoginExpiredError):
        client._assert_chat_origin()


def test_open_for_login_accepts_an_official_login_redirect() -> None:
    page = _LoginRedirectPage("https://www.douyin.com/login")
    client = DouyinChatClient.from_page(page)

    client.open_for_login()

    assert client._chat_loaded is False


def test_page_change_after_fixture_approval_fails_before_send(fixture_page: object) -> None:
    client = _prepared_client(fixture_page)
    fixture_page.goto("data:text/html,<p>moved away</p>")

    with pytest.raises(ContactMismatchError):
        client.send_and_verify(Friend("固定备注A", True), "🔥")


def test_contact_change_during_composition_fails_before_enter(fixture_page: object) -> None:
    client = _prepared_client(fixture_page)
    fixture_page.locator('[data-slate-editor="true"]').evaluate(
        "node => node.addEventListener('input', () => { document.querySelector('.RightPanelHeader .title').textContent = '错误备注'; }, { once: true })"
    )

    with pytest.raises(ContactMismatchError):
        client.send_and_verify(Friend("固定备注A", True), "🔥")

    assert fixture_page.locator('[data-outgoing="true"]').count() == 0


def test_contact_change_after_persist_callback_fails_before_enter(fixture_page: object) -> None:
    client = _prepared_client(fixture_page)
    friend = Friend("固定备注A", True)

    def persist_then_change_contact() -> None:
        fixture_page.locator(".RightPanelHeader .title").evaluate("node => { node.textContent = '错误备注'; }")

    with pytest.raises(ContactMismatchError):
        client.send_and_verify(friend, "🔥", before_enter=persist_then_change_contact)

    assert fixture_page.locator('[data-outgoing="true"]').count() == 0


def test_history_remount_does_not_confirm_a_send(fixture_page: object) -> None:
    fixture_page.evaluate(
        """() => {
            const old = document.createElement('div');
            old.dataset.outgoing = 'true';
            old.textContent = '🔥';
            document.querySelector('#thread').append(old);
            document.querySelector('#send-mode').value = 'clear-only';
            document.querySelector('[data-slate-editor]').addEventListener('keydown', (event) => {
                if (event.key !== 'Enter') return;
                const current = document.querySelector('[data-outgoing="true"]');
                current.replaceWith(current.cloneNode(true));
            }, { once: true });
        }"""
    )
    client = _prepared_client(fixture_page)

    with pytest.raises(SendUncertainError):
        client.send_and_verify(Friend("固定备注A", True), "🔥")


def test_login_origin_allows_official_login_hosts() -> None:
    for url in ("https://www.douyin.com/login", "https://passport.douyin.com/passport/login"):
        client = DouyinChatClient.from_page(_URLOnlyPage(url))
        client._assert_login_origin()


@pytest.mark.parametrize("url", ["http://www.douyin.com/login", "https://evil.example/login", "https://www.douyin.com:8443/login"])
def test_login_origin_rejects_unapproved_hosts(url: str) -> None:
    client = DouyinChatClient.from_page(_URLOnlyPage(url))

    with pytest.raises(ContactMismatchError):
        client._assert_login_origin()
