from __future__ import annotations

import time
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from urllib.parse import urlparse

from .config import Friend

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Locator, Page, Playwright


CHAT_URL = "https://www.douyin.com/chat"
CHAT_HOST = "www.douyin.com"
LOGIN_HOSTS = frozenset({"www.douyin.com", "passport.douyin.com"})
EXPECTED_HTTPS_PORT = 443


class DouyinChatError(RuntimeError):
    """Base error for a chat-page condition that occurs before sending."""


class ContactNotFoundError(DouyinChatError):
    pass


class ContactMismatchError(DouyinChatError):
    pass


class LoginExpiredError(ContactMismatchError):
    pass


class ComposerUnavailableError(DouyinChatError):
    pass


class SendNotDispatchedError(DouyinChatError):
    """The client verified the request never left the browser."""


class SendUncertainError(RuntimeError):
    """A send was attempted, but its outcome could not be proved."""


class SendRejectedError(RuntimeError):
    """The correlated server response explicitly rejected this send."""


class DouyinChatClient(AbstractContextManager["DouyinChatClient"]):
    """The only module that contains Douyin Chat DOM selectors and page actions.

    Selector order comes from the verified ScriptCat-Douyin-Fire-Helper Chat userscript:
    v2026.07.13 (1a217c564a7eb871da91288fd89ccb37045a9c0e), unchanged in
    main at de987e1553a6ec12fb88c612a96e77bb58fd42d5. A user-maintained Chat
    remark is the single identity: exactly one matching result and matching active
    conversation title are required before the composer can be used.
    """

    SEARCH_INPUT_SELECTORS = (
        'input.semi-input[placeholder="搜索"][type="text"]',
        'input.semi-input[placeholder="搜索"]',
        'input[placeholder="搜索"]',
        ".searchSearchInputinput_box input",
        ".LeftPanelHeadersearch input",
    )
    SEARCH_RESULT_SELECTOR = '[class*="SearchPanelitem"], [class*="search-result"]'
    SEARCH_RESULT_NAME_SELECTORS = (
        '[class*="item-header-name-"]',
        '[class*="title"]',
        '[class*="name"]',
    )
    CHAT_ACTION_SELECTORS = (
        'div[class*="SearchPanelitemchat_btn"]',
        '[class*="chat_btn"]',
        '[class*="SearchPanel"] [class*="btn"]',
        ".semi-button",
    )
    CONVERSATION_HEADER_SELECTORS = (
        '[class*="RightPanelHeader"] [class*="title"]',
        '[class*="RightPanelHeader"]',
        '[class*="titleContainer"]',
    )
    COMPOSER_SELECTOR = 'div[data-slate-editor="true"][contenteditable="true"]'
    # Test fixtures expose data-outgoing; current live Chat uses the isFromMe container classes.
    OUTGOING_MESSAGE_SELECTOR = (
        '[data-outgoing="true"], '
        '[class*="MessageItemTextcontainer"][class*="MessageItemTextisFromMe"]'
    )
    SEARCH_RESULT_TIMEOUT_SECONDS = 5
    SERVICE_WORKERS = "allow"

    def __init__(
        self,
        profile_dir: Path,
        *,
        page: "Page | None" = None,
        _test_page_url: str | None = None,
        headless: bool = False,
    ) -> None:
        self.profile_dir = profile_dir
        self.page = page
        self._test_page_url = _test_page_url
        self.headless = headless
        self.active_identity: str | None = None
        self._playwright: "Playwright | None" = None
        self._context: "BrowserContext | None" = None
        self._owns_browser = page is None
        self._chat_loaded = page is not None

    @classmethod
    def from_page(cls, page: "Page") -> "DouyinChatClient":
        return cls(Path("."), page=page)

    @classmethod
    def from_test_page(cls, page: "Page", *, allowed_url: str) -> "DouyinChatClient":
        """Build a client for an explicitly approved local test page only."""
        return cls(Path("."), page=page, _test_page_url=allowed_url)

    def __enter__(self) -> "DouyinChatClient":
        if self.page is not None:
            return self
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as error:
            raise DouyinChatError("Playwright is not installed. Run install.bat first.") from error

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = sync_playwright().start()
        try:
            self._context = self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                channel="chrome",
                headless=self.headless,
                service_workers=self.SERVICE_WORKERS,
                viewport={"width": 1440, "height": 900},
            )
        except Exception:
            self._playwright.stop()
            self._playwright = None
            raise
        self.page = self._context.pages[0] if self._context.pages else self._context.new_page()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        try:
            if self._context is not None:
                self._context.close()
        finally:
            if self._playwright is not None:
                self._playwright.stop()
            self._context = None
            self._playwright = None
            if self._owns_browser:
                self.page = None

    def open_for_login(self) -> None:
        page = self._require_page()
        page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=30_000)
        self._assert_login_origin()
        self._chat_loaded = False

    def prepare_contact(self, friend: Friend) -> None:
        self._ensure_chat_page()
        self._assert_chat_origin()
        search_input = self._first_visible(self.SEARCH_INPUT_SELECTORS, timeout_ms=10_000)
        if search_input is None:
            raise DouyinChatError("Search input was not found")

        self.active_identity = None
        try:
            search_input.click()
            search_input.fill(friend.search_term, timeout=5_000)
        except Exception as error:
            raise DouyinChatError("Could not enter the configured contact remark") from error

        result = self._find_exact_search_result(friend, timeout_seconds=self.SEARCH_RESULT_TIMEOUT_SECONDS)
        action = self._find_chat_action(result)
        try:
            if action is not None:
                action.click(timeout=5_000)
            else:
                result.click(timeout=5_000)
        except Exception as error:
            raise DouyinChatError("Could not open the exact matching search result") from error

        self._wait_for_active_contact(friend)
        self._composer()
        self.active_identity = friend.identity_key

    def assert_pre_send_conditions(self, friend: Friend) -> None:
        self._assert_chat_origin()
        if self.active_identity != friend.identity_key:
            raise ContactMismatchError("Active conversation does not equal the configured remark")
        self._assert_active_contact(friend)
        self._composer()

    def send_and_verify(
        self,
        friend: Friend,
        message: str,
        *,
        before_enter: Callable[[], None] | None = None,
    ) -> None:
        """Press Enter once, then prove the result without ever retrying the key press."""
        self.assert_pre_send_conditions(friend)
        editor = self._composer()
        self._compose_message(editor, message)

        editor = self._composer()
        self._assert_composed_message(editor, message)

        # Keep the identity check immediately before the key press because a
        # React render or a user action may have changed the conversation.
        self.assert_pre_send_conditions(friend)
        editor = self._composer()
        self._assert_composed_message(editor, message)
        if before_enter is not None:
            try:
                before_enter()
            except Exception as error:
                raise DouyinChatError("Could not persist the send intent before sending") from error
            # The persistence callback is followed by one more identity check
            # so a slow local write cannot widen the race.
            self.assert_pre_send_conditions(friend)
            editor = self._composer()
            self._assert_composed_message(editor, message)
        existing_outgoing_count = self._matching_outgoing_message_count(message)
        try:
            editor.press("Enter", timeout=5_000)
        except Exception as error:
            raise SendUncertainError("Enter could have reached the composer, but its result is unknown") from error

        try:
            self._assert_chat_origin()
            self._assert_active_contact(friend)
            self._wait_for_new_outgoing_confirmation(friend, message, existing_outgoing_count)
        except Exception as error:
            raise SendUncertainError("No new visible outgoing message proved the send result") from error

    def _compose_message(self, editor: "Locator", message: str) -> None:
        try:
            editor.click(timeout=5_000)
            editor.press("Control+A", timeout=5_000)
            editor.press("Backspace", timeout=5_000)
            editor.type(message, delay=60, timeout=15_000)
            if editor.inner_text(timeout=2_000).strip() == message:
                return
        except Exception as error:
            raise DouyinChatError("Could not compose the message before sending") from error

        # The upstream userscript needs native DOM input events on some Slate/React
        # renders. Use that narrow fallback only after ordinary Playwright typing did
        # not yield the intended editor content, still before any send key is pressed.
        try:
            editor.evaluate(
                """(node, text) => {
                    node.focus();
                    const selection = window.getSelection();
                    const range = document.createRange();
                    range.selectNodeContents(node);
                    range.collapse(true);
                    selection.removeAllRanges();
                    selection.addRange(range);
                    document.execCommand('selectAll');
                    document.execCommand('delete');
                    for (const character of text) {
                        const inserted = document.execCommand('insertText', false, character);
                        if (!inserted) {
                            const textNode = document.createTextNode(character);
                            node.appendChild(textNode);
                        }
                        node.dispatchEvent(new InputEvent('input', {
                            bubbles: true,
                            cancelable: true,
                            data: character,
                            inputType: 'insertText'
                        }));
                    }
                }""",
                message,
            )
            if editor.inner_text(timeout=2_000).strip() != message:
                raise DouyinChatError("Native editor input fallback did not produce the intended text")
        except DouyinChatError:
            raise
        except Exception as error:
            raise DouyinChatError("Could not compose the message before sending") from error

    def screenshot(self, path: Path) -> str:
        page = self._require_page()
        path.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(path), full_page=True, timeout=15_000)
        return path.name

    def _ensure_chat_page(self) -> None:
        if self._chat_loaded:
            return
        page = self._require_page()
        try:
            page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=30_000)
        except Exception as error:
            raise DouyinChatError("Could not load Douyin Chat") from error
        self._assert_chat_origin()
        self._chat_loaded = True

    def _assert_chat_origin(self) -> None:
        page = self._require_page()
        current_url = page.url
        if self._test_page_url is not None:
            if current_url != self._test_page_url:
                raise ContactMismatchError("Browser page changed away from the approved test URL")
            return

        try:
            parsed = urlparse(current_url)
            scheme = parsed.scheme.lower()
            hostname = parsed.hostname
            port = parsed.port
            path = parsed.path
            username = parsed.username
            password = parsed.password
        except (TypeError, ValueError) as error:
            raise ContactMismatchError("Browser page is not the approved Douyin Chat origin") from error
        if "login" in path.lower() or hostname == "passport.douyin.com":
            raise LoginExpiredError("Douyin login page is active; the session may have expired")
        if (
            scheme != "https"
            or hostname != CHAT_HOST
            or port not in (None, EXPECTED_HTTPS_PORT)
            or path != "/chat"
            or username is not None
            or password is not None
        ):
            raise ContactMismatchError("Browser page is not the approved Douyin Chat origin")

    def _assert_login_origin(self) -> None:
        page = self._require_page()
        current_url = page.url
        try:
            parsed = urlparse(current_url)
            scheme = parsed.scheme.lower()
            hostname = parsed.hostname
            port = parsed.port
            username = parsed.username
            password = parsed.password
        except (TypeError, ValueError) as error:
            raise ContactMismatchError("Browser page is not an approved Douyin login origin") from error
        if (
            scheme != "https"
            or hostname not in LOGIN_HOSTS
            or port not in (None, EXPECTED_HTTPS_PORT)
            or username is not None
            or password is not None
        ):
            raise ContactMismatchError("Browser page is not an approved Douyin login origin")

    def _find_exact_search_result(self, friend: Friend, *, timeout_seconds: float) -> "Locator":
        page = self._require_page()
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            matches: list[Locator] = []
            results = page.locator(self.SEARCH_RESULT_SELECTOR)
            try:
                count = results.count()
            except Exception as error:
                raise DouyinChatError("Could not inspect search results") from error
            for index in range(count):
                candidate = results.nth(index)
                try:
                    if candidate.is_visible() and self._result_matches_remark(candidate, friend.remark):
                        matches.append(candidate)
                except Exception:
                    continue
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise ContactMismatchError("Search produced multiple exact remark matches")
            time.sleep(0.2)
        raise ContactNotFoundError("No visible search result exactly matches the configured remark")

    def _result_matches_remark(self, candidate: "Locator", remark: str) -> bool:
        for selector in self.SEARCH_RESULT_NAME_SELECTORS:
            names = candidate.locator(selector)
            try:
                for index in range(names.count()):
                    name = names.nth(index)
                    if name.is_visible() and name.inner_text(timeout=1_000).strip() == remark:
                        return True
            except Exception:
                continue
        return False

    def _find_chat_action(self, result: "Locator") -> "Locator | None":
        for selector in self.CHAT_ACTION_SELECTORS:
            actions = result.locator(selector)
            try:
                for index in range(actions.count()):
                    action = actions.nth(index)
                    if action.is_visible():
                        label = (action.inner_text(timeout=1_000) or "").strip()
                        if "聊天" in label or "发消息" in label or "chat_btn" in selector:
                            return action
            except Exception:
                continue
        return None

    def _wait_for_active_contact(self, friend: Friend, *, timeout_seconds: float = 5) -> None:
        deadline = time.monotonic() + timeout_seconds
        while True:
            self._assert_chat_origin()
            try:
                self._assert_active_contact(friend)
                return
            except ContactMismatchError:
                if time.monotonic() >= deadline:
                    raise
            time.sleep(0.1)

    def _assert_active_contact(self, friend: Friend) -> None:
        for selector in self.CONVERSATION_HEADER_SELECTORS:
            headers = self._require_page().locator(selector)
            try:
                for index in range(headers.count()):
                    header = headers.nth(index)
                    if header.is_visible() and header.inner_text(timeout=1_000).strip() == friend.remark:
                        return
            except Exception:
                continue
        raise ContactMismatchError("Conversation title did not exactly match the configured remark")

    def _composer(self) -> "Locator":
        editor = self._require_page().locator(self.COMPOSER_SELECTOR).first
        try:
            editor.wait_for(state="visible", timeout=15_000)
            return editor
        except Exception as error:
            raise ComposerUnavailableError("Chat composer was not visible") from error

    def _first_visible(self, selectors: tuple[str, ...], *, timeout_ms: int) -> "Locator | None":
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            result = self._first_visible_now(selectors)
            if result is not None:
                return result
            time.sleep(0.1)
        return None

    def _first_visible_now(self, selectors: tuple[str, ...]) -> "Locator | None":
        page = self._require_page()
        for selector in selectors:
            candidates = page.locator(selector)
            try:
                for index in range(candidates.count()):
                    candidate = candidates.nth(index)
                    if candidate.is_visible():
                        return candidate
            except Exception:
                continue
        return None

    def _assert_composed_message(self, editor: "Locator", message: str) -> None:
        try:
            if editor.inner_text(timeout=2_000).strip() != message:
                raise DouyinChatError("Composed message changed before sending")
        except DouyinChatError:
            raise
        except Exception as error:
            raise DouyinChatError("Could not verify the composed message before sending") from error

    def _wait_for_new_outgoing_confirmation(self, friend: Friend, message: str, existing_count: int) -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self._assert_chat_origin()
            self._assert_active_contact(friend)
            current_count = self._matching_outgoing_message_count(message)
            if current_count > existing_count:
                return
            time.sleep(0.2)
        raise TimeoutError("Timed out waiting for a new visible outgoing message bubble")

    def _matching_outgoing_message_count(self, message: str) -> int:
        candidates = self._require_page().locator(self.OUTGOING_MESSAGE_SELECTOR)
        try:
            matching_count = 0
            for index in range(candidates.count()):
                candidate = candidates.nth(index)
                if not candidate.is_visible() or candidate.inner_text(timeout=1_000).strip() != message:
                    continue
                matching_count += 1
            return matching_count
        except Exception as error:
            raise DouyinChatError("Could not inspect outgoing message bubbles") from error

    def _require_page(self) -> "Page":
        if self.page is None:
            raise DouyinChatError("Browser context was not started")
        return self.page
