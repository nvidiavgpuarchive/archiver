"""
The part of the NVIDIA login that runs after the password is submitted,
driven with a fake browser page and a fake Gmail (no network).
"""

import time

import pytest

import sources.nvidia as nv
from errors import PortalError
from sources.nvidia import NvidiaWebPortal

PORTAL = "https://ui.licensing.nvidia.com/"
EMAIL_STEP = "https://login.nvgs.nvidia.com/v1/nfactor/email-auth-wait?x=1"
LINK = (
    "https://accounts.nvgs.nvidia.com/api/1/message/VerifyEmail?q=abc.def-1%2B2%3D_x~"
)


class FakePage:
    def __init__(self, url: str) -> None:
        self.url = url

    async def bring_to_front(self) -> None:
        pass


class FakeResponse:
    def __init__(self, ok: bool) -> None:
        self.ok = ok


class FakeContext:
    """Opening the verification link moves the login page on to the portal."""

    def __init__(self, login_page: FakePage) -> None:
        self.login_page = login_page
        self.opened_links: list[str] = []
        self.request = self

    async def get(self, url: str, fail_on_status_code: bool = False) -> FakeResponse:
        return FakeResponse(ok=self.login_page.url == PORTAL)

    async def new_page(self) -> "FakeContext":
        return self

    async def goto(self, url: str, wait_until: str = "load") -> None:
        self.opened_links.append(url)
        self.login_page.url = PORTAL

    async def close(self) -> None:
        pass


class FakePageWithFront(FakePage):
    """A login page that only moves on once it's brought back to the front."""

    def __init__(self, url: str) -> None:
        super().__init__(url)
        self.verified = False

    async def bring_to_front(self) -> None:
        if self.verified:
            self.url = PORTAL


class FrontAwareContext(FakeContext):
    async def goto(self, url: str, wait_until: str = "load") -> None:
        self.opened_links.append(url)
        self.login_page.verified = True  # the tab stays on the challenge for now


class FakeGmail:
    def __init__(self, has_mail: bool = True) -> None:
        self.has_mail = has_mail
        self.deleted: list[str] = []

    async def search_for(self, sender: str) -> list[tuple[str, bytes]]:
        return [("INBOX", b"7")] if self.has_mail else []

    async def get_mail(self, eid: bytes, mailbox: str) -> dict:
        return {
            "eid": "7",
            "mailbox": mailbox,
            "time": time.time(),
            "body": f"Click {LINK} now",
        }

    async def delete_mail(self, eid: str, mailbox: str = "INBOX") -> None:
        self.deleted.append(eid)


@pytest.fixture(autouse=True)
def no_real_cookies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pytest.TempPathFactory
) -> None:
    """Never touch config/cookies.json, and treat the portal page as a working session."""
    monkeypatch.setattr(nv, "COOKIES_PATH", str(tmp_path / "cookies.json"))

    async def session_works(
        self: NvidiaWebPortal, context: FakeContext, page: FakePage
    ) -> bool:
        return (await context.get(f"{nv.API}/users/me")).ok

    monkeypatch.setattr(NvidiaWebPortal, "_session_works", session_works)


def portal(gmail: FakeGmail) -> NvidiaWebPortal:
    return NvidiaWebPortal("user", "password", gmail)


@pytest.mark.asyncio
async def test_lands_on_portal_without_verification() -> None:
    page = FakePage(PORTAL)
    await portal(FakeGmail())._wait_until_logged_in(FakeContext(page), page)


@pytest.mark.asyncio
async def test_email_verification_opens_the_link_and_trashes_the_mail() -> None:
    page = FakePage(EMAIL_STEP)
    context = FakeContext(page)
    gmail = FakeGmail()
    await portal(gmail)._wait_until_logged_in(context, page)
    assert context.opened_links == [LINK]
    assert gmail.deleted == ["7"]


@pytest.mark.asyncio
async def test_unsupported_second_factor_fails_fast() -> None:
    page = FakePage("https://login.nvgs.nvidia.com/v1/nfactor/totp")
    started = time.monotonic()
    with pytest.raises(PortalError, match="second factor"):
        await portal(FakeGmail())._wait_until_logged_in(FakeContext(page), page)
    assert time.monotonic() - started < 5


@pytest.mark.asyncio
async def test_gives_up_when_no_verification_email_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nv, "LOGIN_TIMEOUT", 4)
    page = FakePage(EMAIL_STEP)
    with pytest.raises(PortalError, match="didn't finish"):
        await portal(FakeGmail(has_mail=False))._wait_until_logged_in(
            FakeContext(page), page
        )


@pytest.mark.asyncio
async def test_login_tab_is_brought_back_after_verification() -> None:
    page = FakePageWithFront(EMAIL_STEP)
    context = FrontAwareContext(page)
    await portal(FakeGmail())._wait_until_logged_in(context, page)
    assert page.url == PORTAL
    assert context.opened_links == [LINK]


def test_verification_link_is_taken_whole() -> None:
    import re

    html = f'<a href="{LINK}" style="x">Verify</a> or paste {LINK}\nThanks'
    assert re.findall(nv.VERIFICATION_LINK_RE, html) == [LINK, LINK]


@pytest.mark.asyncio
async def test_saved_cookies_go_only_to_their_own_sites() -> None:
    import aiohttp
    from yarl import URL

    cookies = [
        {
            "name": "SessionToken",
            "value": "api",
            "domain": ".api.licensing.nvidia.com",
            "path": "/",
        },
        {
            "name": "SessionToken",
            "value": "other",
            "domain": ".accounts.nvgs.nvidia.com",
            "path": "/",
        },
        {"name": "AWSALB", "value": "lb", "domain": "nvid.nvidia.com", "path": "/"},
        {"name": "s_cc", "value": "x", "domain": ".nvidia.com", "path": "/"},
    ]
    async with aiohttp.ClientSession() as session:
        for cookie in cookies:
            nv._add_browser_cookie(session.cookie_jar, cookie)
        api = session.cookie_jar.filter_cookies(URL(f"{nv.API}/users/me"))
        nvid = session.cookie_jar.filter_cookies(URL("https://nvid.nvidia.com/login"))
    assert api["SessionToken"].value == "api"
    assert set(api) == {"SessionToken", "s_cc"}
    assert set(nvid) == {"AWSALB", "s_cc"}
