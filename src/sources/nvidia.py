"""
The NVIDIA licensing portal (ui.licensing.nvidia.com), where the vGPU drivers
are downloaded from.

Logging in drives a headless browser with Playwright through NVIDIA's login
form, clearing the email verification NVIDIA sometimes asks for by reading
the link from Gmail. The browser's cookies are saved to data/cookies.json
and reused by an aiohttp session for the portal's API, so later runs skip the
browser while the cookies stay valid. If a login fails, a screenshot of the
page it stopped on is saved to data/last-login-failure.png.
"""

import asyncio
import json
import os
import re
import time
from http.cookies import CookieError, SimpleCookie
from typing import Any

import aiofiles
import aiohttp
import aiohttp.abc
from playwright.async_api import BrowserContext, Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright
from yarl import URL

import paths
from domain import SOURCE_NVIDIA, DownloadInfo, MetaInfo
from errors import PortalError
from gmail_client import GmailClient
from logger import get_logger
from utils.files import proj_path

_logger = get_logger(__name__)

API = "https://api.licensing.nvidia.com/v1"
LOGIN_URL = "https://nvid.nvidia.com/login"
COOKIES_PATH = paths.COOKIES
FAILURE_SCREENSHOT_PATH = paths.LOGIN_FAILURE_SCREENSHOT

LOGIN_TIMEOUT = 180  # seconds, including an email verification
STEP_TIMEOUT = 30  # seconds for each page of the login form
MAX_EMAIL_VERIFICATIONS = 3

VERIFICATION_SENDER = "account@nvidia.com"
# The whole link, up to whitespace or the end of an HTML attribute: the token is
# URL-encoded (it contains "%"), so a narrower character class would cut it short.
VERIFICATION_LINK_RE = (
    r"https://accounts\.nvgs\.nvidia\.com/api/1/message/VerifyEmail\?q=[^\s\"'<>]+"
)


class NvidiaWebPortal:
    """Don't call login() concurrently."""

    name = SOURCE_NVIDIA

    def __init__(
        self,
        username: str,
        password: str,
        gmail_client: GmailClient,
        https_proxy: str | None = None,
        browser_executable: str | None = None,
    ) -> None:
        """`browser_executable`: a Chrome/Chromium to use instead of Playwright's own."""
        if https_proxy and not re.match(r"https?://", https_proxy):
            raise PortalError(
                f"Invalid proxy format {https_proxy}, expected 'http(s)://<host>:<port>'"
            )
        self._https_proxy = https_proxy or None
        self._username = username
        self._password = password
        self._gmail_client = gmail_client
        self._browser_executable = browser_executable or None

        self._session: aiohttp.ClientSession | None = None
        self._userinfo: dict[str, Any] | None = None
        self._virtual_groups: dict[str, Any] | None = None

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._session = None

    # Portal API
    ##

    async def list_meta(self) -> list[MetaInfo]:
        data = await self._post_api("downloads", {"downloadsFetch": {}})
        return [download | {"extra": {}} for download in data["downloads"]]

    async def get_download_url(self, download_id: str) -> DownloadInfo:
        data = await self._post_api("download/url", {"downloadId": [download_id]})
        download_info = data["downloadUrls"][0]
        download_info["cookies"] = self._cookies_for(download_info["url"])
        return download_info

    async def _post_api(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """POST to <API>/org/<org>/virtual-groups/<group>/<path> and return the JSON reply."""
        org_name = self._userinfo["user"]["orgName"]
        group_id = self._virtual_groups["virtualGroups"][0]["id"]
        url = f"{API}/org/{org_name}/virtual-groups/{group_id}/{path}"

        async with self._session.post(
            url, json=payload, proxy=self._https_proxy
        ) as resp:
            if resp.status != 200:
                raise PortalError(
                    f"Request to '{path}' failed with status {resp.status}"
                )
            return await resp.json()

    async def is_logged_in(self) -> bool:
        if self._session is None:
            return False
        try:
            await self._update_userinfo()
            return True
        except Exception:  # any failure means the session can't be used
            return False

    async def _update_userinfo(self) -> None:
        """Fetch the user and their virtual groups; fails when the session isn't logged in."""
        async with self._session.get(
            f"{API}/users/me", proxy=self._https_proxy
        ) as resp:
            if resp.status != 200:
                raise PortalError(
                    f"Update userinfo request failed with status {resp.status}"
                )
            userinfo = await resp.json()

        org_name = userinfo["user"]["orgName"]
        async with self._session.get(
            f"{API}/org/{org_name}/virtual-groups", proxy=self._https_proxy
        ) as resp:
            if resp.status != 200:
                raise PortalError(
                    f"Get virtual groups request failed with status {resp.status}"
                )
            self._virtual_groups = await resp.json()
        self._userinfo = userinfo

    # Login
    ##

    async def login(self) -> None:
        """Reuse saved cookies if they still work, otherwise log in with the browser."""
        _logger.info("Authenticating to Nvidia...")

        if not self._session:
            await self._load_session_from_cookies()
        if await self.is_logged_in():
            _logger.info("Loaded existing Nvidia session from cookies.")
            return

        started = time.monotonic()
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                executable_path=self._browser_executable,
                proxy={"server": self._https_proxy} if self._https_proxy else None,
            )
            context = await browser.new_context()
            page = await context.new_page()
            try:
                await self._submit_credentials(page)
                await self._wait_until_logged_in(context, page)
            except Exception:
                await self._save_failure_screenshot(page)
                raise
            finally:
                await browser.close()

        _logger.info(
            f"Logged in to Nvidia in {time.monotonic() - started:.0f} seconds."
        )
        self._log_subscription_end_date()

    async def _submit_credentials(self, page: Page) -> None:
        """Fill in the two-step form: email, then password."""
        await page.goto(LOGIN_URL, wait_until="domcontentloaded")
        try:
            await page.get_by_role("button", name="Accept All").click(timeout=5000)
        except PlaywrightTimeoutError:
            _logger.debug("No cookie banner.")

        await page.get_by_role("textbox", name=re.compile("email", re.I)).first.fill(
            self._username
        )
        await page.get_by_role(
            "button", name=re.compile("^(sign in|next|continue)$", re.I)
        ).first.click()

        password = page.locator("input[type=password]")
        await password.wait_for(state="visible", timeout=STEP_TIMEOUT * 1000)
        await password.fill(self._password)
        await page.get_by_role("button", name=re.compile("^log in$", re.I)).click()
        _logger.debug("Credentials submitted.")

    async def _wait_until_logged_in(self, context: BrowserContext, page: Page) -> None:
        """
        After the password NVIDIA bounces through several redirects, sometimes
        via an email verification step, and lands on the licensing portal. The
        login counts as done once the cookies saved from the browser work for
        our own API session (which also loads the user and virtual groups);
        that doesn't depend on how the portal looks.
        """
        deadline = time.monotonic() + LOGIN_TIMEOUT
        verification_attempts = 0
        unknown_factor_seen = 0  # consecutive checks on an unsupported 2FA page
        while time.monotonic() < deadline:
            await asyncio.sleep(1)
            on_email_step = "/nfactor/email" in page.url
            unknown_factor_seen = (
                unknown_factor_seen + 1
                if "/nfactor/" in page.url and not on_email_step
                else 0
            )

            if on_email_step:
                if verification_attempts == MAX_EMAIL_VERIFICATIONS:
                    raise PortalError(
                        "Email verification didn't go through; giving up."
                    )
                verification_attempts += 1
                await self._clear_email_verification(context, page, deadline)
            elif unknown_factor_seen >= 2:  # not just passing through
                raise PortalError(
                    f"NVIDIA asks for a second factor this code can't handle: {page.url}"
                )
            elif "ui.licensing.nvidia.com" in page.url and await self._session_works(
                context, page
            ):
                return
        raise PortalError(
            f"Login didn't finish within {LOGIN_TIMEOUT} seconds; last page: {page.url}"
        )

    async def _session_works(self, context: BrowserContext, page: Page) -> bool:
        """
        Whether the browser's session, saved to the cookies file and loaded into
        our API session, works. The portal first lands and then bounces through
        a second sign-in round that replaces the session, so let the page settle
        first; if the saved cookies still don't work, the caller keeps waiting.
        """
        try:
            await page.wait_for_load_state("networkidle", timeout=15_000)
        except PlaywrightTimeoutError:
            pass  # a busy page; check anyway
        if "ui.licensing.nvidia.com" not in page.url:
            return False  # it moved on (the second round); keep waiting
        await self._save_cookies(context)
        await self._load_session_from_cookies()
        return await self.is_logged_in()

    async def _clear_email_verification(
        self, context: BrowserContext, page: Page, deadline: float
    ) -> None:
        """
        Open the link NVIDIA emails to confirm the login, then bring the login
        tab back to the front and give it up to 30 seconds to move on. (The
        login page only notices the verification while it's the visible tab.)
        If no email arrives in time, log it and return so the caller can try
        again.
        """
        _logger.info("Email verification required.")
        time_left = int(deadline - time.monotonic())
        try:
            link = await self._wait_for_verification_link(timeout=max(time_left, 1))
        except PortalError as e:
            _logger.warning(f"{e} Trying again.")
            return

        verification_page = await context.new_page()
        try:
            await verification_page.goto(link, wait_until="load")
            await asyncio.sleep(5)  # let the verification register
        finally:
            await verification_page.close()
        await page.bring_to_front()
        _logger.info("Email verification link opened.")

        for _ in range(30):
            if "/nfactor/email" not in page.url:
                return
            await asyncio.sleep(1)

    async def _wait_for_verification_link(self, timeout: int = 60) -> str:
        """
        Poll Gmail for NVIDIA's verification email (sent at most a minute
        before we started waiting), trash it and return its link.
        """
        _logger.info(f"Waiting for verification email up to {timeout} seconds.")
        start_time = time.time()  # wall clock, to compare with email dates
        while time.time() < start_time + timeout:
            await asyncio.sleep(1)
            found = await self._gmail_client.search_for(VERIFICATION_SENDER)
            mails = [
                await self._gmail_client.get_mail(eid, mailbox)
                for mailbox, eid in found
            ]
            mails.sort(key=lambda m: m["time"], reverse=True)  # newest first

            for mail in mails:
                if mail["time"] < start_time - 60:
                    continue
                links = re.findall(VERIFICATION_LINK_RE, mail["body"])
                if not links:
                    _logger.debug("No verification link found, skip.")
                    continue
                _logger.info("Verification email received.")
                _logger.debug(links[0])
                await self._gmail_client.delete_mail(
                    mail["eid"], mailbox=mail["mailbox"]
                )
                return links[0]

        raise PortalError("Timeout waiting for verification email.")

    async def _save_failure_screenshot(self, page: Page) -> None:
        """Keep a picture of where the login got stuck, e.g. after NVIDIA restyles a page."""
        _logger.error(f"Login failed on {page.url}")
        try:
            await page.screenshot(
                path=proj_path(FAILURE_SCREENSHOT_PATH), full_page=True
            )
            _logger.error(f"Screenshot of that page saved to {FAILURE_SCREENSHOT_PATH}")
        except Exception as e:
            _logger.warning(f"Could not save a login failure screenshot: {e}")

    def _log_subscription_end_date(self) -> None:
        try:
            group = self._virtual_groups["virtualGroups"][0]
            feature = group["entitlements"][0]["entitlementProductKeys"][0][
                "entitlementFeatures"
            ][0]
            _logger.info("Current subscription ends at %s", feature["endDate"])
        except (KeyError, IndexError):
            _logger.warning("Cannot get virtual groups entitlements ending date.")

    # Cookies and the API session
    ##

    async def _save_cookies(self, context: BrowserContext) -> None:
        async with aiofiles.open(proj_path(COOKIES_PATH), "w") as f:
            await f.write(json.dumps(await context.cookies()))

    async def _load_session_from_cookies(self) -> None:
        """Replace the API session with one holding the saved browser cookies, if any."""
        if not os.path.exists(proj_path(COOKIES_PATH)):
            return
        async with aiofiles.open(proj_path(COOKIES_PATH), "r") as f:
            browser_cookies = json.loads(await f.read())

        await self.close()
        self._session = aiohttp.ClientSession()
        for cookie in browser_cookies:
            _add_browser_cookie(self._session.cookie_jar, cookie)

    def _cookies_for(self, url: str) -> dict[str, str]:
        """The session cookies a browser would send to `url`."""
        if not self._session:
            return {}
        cookies = self._session.cookie_jar.filter_cookies(URL(url))
        return {name: morsel.value for name, morsel in cookies.items()}


def _add_browser_cookie(
    jar: aiohttp.abc.AbstractCookieJar, cookie: dict[str, Any]
) -> None:
    """
    Add one Playwright cookie to an aiohttp cookie jar, keeping its domain and
    path, so that each site gets only its own cookies. (NVIDIA's sites set
    cookies with the same name on different domains; dropping the domain
    sends the wrong ones and the API answers 401.)
    """
    morsel = SimpleCookie()
    try:
        morsel[cookie["name"]] = cookie["value"]
    except CookieError:  # a name http.cookies can't represent; only analytics use those
        _logger.debug(f"Skipping cookie {cookie['name']!r}")
        return
    morsel[cookie["name"]]["path"] = cookie.get("path", "/")
    host = cookie.get("domain", "").lstrip(".")
    if cookie.get("domain", "").startswith("."):  # a domain cookie, not host-only
        morsel[cookie["name"]]["domain"] = cookie["domain"]
    jar.update_cookies(morsel, response_url=URL(f"https://{host}/"))
