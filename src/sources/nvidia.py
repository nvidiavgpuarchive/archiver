"""
The NVIDIA licensing portal (ui.licensing.nvidia.com), where the vGPU drivers
are downloaded from.

Logging in drives a real browser with Playwright, clearing NVIDIA's email
verification by reading the link from Gmail. The browser's cookies are saved
to config/cookies.json and reused by an aiohttp session for the portal's API,
so later runs can skip the browser while the cookies stay valid.
"""

import asyncio
import json
import os
import re
import time
from typing import Any

import aiofiles
import aiohttp
from playwright.async_api import BrowserContext, Page, async_playwright
from yarl import URL

from domain import SOURCE_NVIDIA, DownloadInfo, MetaInfo
from errors import PortalError
from gmail_client import GmailClient
from logger import get_logger
from utils.files import proj_path

_logger = get_logger(__name__)

API = "https://api.licensing.nvidia.com/v1"
LOGIN_URL = "https://nvid.nvidia.com/login"
COOKIES_PATH = "config/cookies.json"

VERIFICATION_SENDER = "account@nvidia.com"
VERIFICATION_LINK_RE = (
    r"https://accounts\.nvgs\.nvidia\.com/api/1/message/VerifyEmail\?q=[\w\.\-]+"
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
    ) -> None:
        if https_proxy and not re.match(r"https?://", https_proxy):
            raise PortalError(
                f"Invalid proxy format {https_proxy}, expected 'http(s)://<host>:<port>'"
            )
        self._https_proxy = https_proxy or None
        self._username = username
        self._password = password
        self._gmail_client = gmail_client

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
        download_info["cookies"] = self._session_cookies()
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

    async def login(self, debug: bool = False) -> None:
        """Reuse saved cookies if they still work, otherwise log in with the browser."""
        _logger.info("Authenticating to Nvidia...")

        if not self._session:
            await self._load_session_from_cookies()
        if await self.is_logged_in():
            _logger.info("Loaded existing Nvidia session from cookies.")
            return

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=not debug,
                proxy={"server": self._https_proxy} if self._https_proxy else None,
            )
            _logger.info("Launched local playwright instance.")
            context = await browser.new_context()
            page = await context.new_page()

            await self._fill_in_login_form(page)
            await self._finish_login(context, page)

            await self._save_cookies_and_load_session(context)
            await self._update_userinfo()
            await page.close()
            await context.close()
            self._log_subscription_end_date()

            if debug:
                input("Press Enter to continue...")

        _logger.info("Playwright quit.")

    async def _fill_in_login_form(self, page: Page) -> None:
        await page.goto(LOGIN_URL, wait_until="networkidle")
        try:
            await page.get_by_role("button", name="Accept All").click(timeout=1000)
            await asyncio.sleep(1)
        except Exception:
            _logger.debug("No cookies button, skip.")

        await page.get_by_role("textbox", name="please enter email").fill(
            self._username
        )
        await page.get_by_role("button", name="Sign In").click()
        await page.wait_for_url("https://login.nvgs.nvidia.com/v1/login/password**")
        await page.get_by_role("textbox", name="Password").fill(self._password)
        await page.get_by_role("button", name="Log In").click()
        _logger.debug("Proceed to the last step of login.")

    async def _finish_login(
        self, context: BrowserContext, page: Page, attempts: int = 3
    ) -> None:
        """
        After the password, NVIDIA either lands on the portal or asks to click a
        link it emails. Handle the email step and wait for the portal.
        NVIDIA occasionally asks for another kind of 2FA, which isn't handled.
        """
        next_pages = {
            "success": "https://ui.licensing.nvidia.com",
            "email_verification": "https://login.nvgs.nvidia.com/v1/nfactor/email-auth-wait**",
        }
        for _ in range(attempts):
            try:
                reached = await wait_for_any_url(page, next_pages, timeout=30)
            except Exception as e:
                raise PortalError("Timeout on last step of login.") from e

            if reached == "success":
                try:
                    await page.wait_for_selector("span.button-text", state="visible")
                    _logger.info("Successfully logged in.")
                    return
                except Exception:
                    continue

            _logger.info("Email verification required.")
            try:
                link = await self._wait_for_verification_link()
            except Exception as e:  # e.g. timeout or an IMAP error
                _logger.warning(f"Email verification failed ({e}). Try again anyway.")
                continue
            verification_page = await context.new_page()
            await verification_page.goto(link)
            await asyncio.sleep(10)
            await verification_page.close()
            _logger.info("Email verification cleared.")
            await page.bring_to_front()
            _logger.info("Proceed.")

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

        _logger.error("Timeout waiting for verification email.")
        raise PortalError("Timeout waiting for verification email.")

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

    async def _save_cookies_and_load_session(self, context: BrowserContext) -> None:
        # Visiting the API once makes the browser hold the API domain's cookies too.
        current_page = context.pages[-1]
        page = await context.new_page()
        await page.goto(f"{API}/users/me")
        await page.close()
        await current_page.bring_to_front()

        async with aiofiles.open(proj_path(COOKIES_PATH), "w") as f:
            await f.write(json.dumps(await context.cookies()))
        await self._load_session_from_cookies()

    async def _load_session_from_cookies(self) -> None:
        """Replace the API session with one holding the saved browser cookies, if any."""
        if not os.path.exists(proj_path(COOKIES_PATH)):
            return
        async with aiofiles.open(proj_path(COOKIES_PATH), "r") as f:
            browser_cookies = json.loads(await f.read())

        await self.close()
        self._session = aiohttp.ClientSession()
        for cookie in browser_cookies:
            if "domain" in cookie:
                self._session.cookie_jar.update_cookies(
                    {cookie["name"]: cookie["value"]},
                    response_url=URL(f"http://{cookie['domain']}"),
                )
            else:
                self._session.cookie_jar.update_cookies(
                    {cookie["name"]: cookie["value"]}
                )

    def _session_cookies(self) -> dict[str, str]:
        if not self._session:
            return {}
        return {cookie.key: cookie.value for cookie in self._session.cookie_jar}


async def wait_for_any_url(page: Page, urls: dict[str, str], timeout: int = 30) -> str:
    """Wait until the page reaches one of `urls` ({name: url pattern}) and return its name."""
    waits = {
        asyncio.create_task(page.wait_for_url(url, timeout=timeout * 1000)): name
        for name, url in urls.items()
    }
    done, pending = await asyncio.wait(
        waits.keys(), timeout=timeout, return_when=asyncio.FIRST_COMPLETED
    )
    for task in pending:
        task.cancel()
    for task in done:
        if task.exception() is None:
            return waits[task]
    raise PortalError("Timeout, no url matches the criteria.")
