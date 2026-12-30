"""Sign in and out of the site. Every command in this package goes through this flow.

All entities share one browser profile, so the site's memory of the device carries over,
but only one can be signed in at a time. A run may also find a session left by a run that
was stopped. So signing in always starts by signing out whoever is there.

After a sign-out the site lands on its sign-in form, and the next entity signs in right there:
loading the sign-in address again between entities made sign-ins fail. Only a page that shows
the whole form, with no error or bot check, is used. Anything else, such as a new tab, loads the
sign-in address. The form fetches a fresh reCAPTCHA token when it's submitted, so a page that
has been open a while is fine.

The sign-in form can be on a separate sign-in server. On the way there, and back after signing
in, the browser passes through app addresses with nobody signed in, so the app counts only once
its Account menu shows, never from the address alone.

The MFA page's structure isn't known, so it's anything that isn't the sign-in form or the
app once the page has settled. Two pages are known, and found by their words:
  - The page asking for an authenticator code. The code comes from the entity's stored TOTP
    key, and is sent once, like the password. "Remember my device" is checked, so the site
    asks less often.
  - The page asking to set up two-factor authentication. That takes a person, so it stops the
    run at once and nothing on it is clicked. So does the code page with no key stored.

The page loads reCAPTCHA all the time, with a badge, so only a visible challenge or the sign-in
server's refusal counts as a person-check. It's never worked around: a run stops, or with
`wait_for_person` it waits for a person at the screen to sign in by hand.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

from playwright.sync_api import Error as PwError
from playwright.sync_api import Page

from automation_common.browser import click_until, find_first
from automation_common.secrets import Credential
from buildium_portal.config import Site
from buildium_portal.totp import TotpKeyError, fresh_code

log = logging.getLogger(__name__)

APP_PATH = "/manager/app"
LOGIN_PATH = "/authentication/login"

EMAIL_FIELD = ["input#userName", "input#emailAddressInput", "input[type='email']"]
PASSWORD_FIELD = ["input#password", "input#passwordInput", "input[type='password']"]
# Exact text, because "Sign in with Google" sits right below it, and has had the same class
SIGN_IN_BUTTON = [
    "button.login__button:has(.button-text:text-is('Sign in'))",
    "button.login__button:text-is('Sign in')",
    "button.login__sign-in-button:text-is('Sign in')",
    "button.login__sign-in-button:has(:text-is('Sign in'))",
    "button[type='submit']:text-is('Sign in')",
]
ACCOUNT_MENU = [
    "nav :text-is('Account')",
    "button:has(:text-is('Account'))",
    "a:has(:text-is('Account'))",
    ":text-is('Account')",
]
SIGN_OUT_ITEM = [
    "[role='menuitem']:text-is('Sign out')",
    "a:text-is('Sign out')",
    "button:text-is('Sign out')",
    ":text-is('Sign out')",
]
BOT_CHECK = [
    "iframe[title*='recaptcha challenge' i]",
    "iframe[src*='recaptcha/api2/bframe']",
    "iframe[src*='hcaptcha.com']",
    "iframe[src*='challenges.cloudflare.com']",
]
# The sign-in server's own error box, shown above the form after a failed sign-in
FORM_ERROR = [".form-error-alert .alert__label", ".form-error-alert .alert"]
# The page after the password that asks to set up two-factor authentication. Matched by its
# words, since its structure isn't known
MFA_SETUP = [
    ":text-is('Two-Factor Authentication Required')",
    ":text-is('Set up two-factor authentication')",
    "button:text-is('Set up now')",
    "a:text-is('Set up now')",
]
# The page asking for an authenticator app's code, after the password
CODE_PAGE = [
    ":text-is(\"Let's verify your identity\")",
    ":text-is(\"Let’s verify your identity\")",
    ":text-is('Check your authentication app for a code to sign in.')",
]
CODE_FIELD = [
    "input#verificationCodeInput",
    "input[autocomplete='one-time-code']",
    "input[name*='code' i]",
    "input[id*='code' i]",
    "input[inputmode='numeric']",
    "input[type='tel']",
    "input[type='text']",
    "input:not([type])",
]
# "Remember my device": the checkbox, found even if hidden under a styled box, and its label,
# which is clicked when the checkbox itself doesn't show
REMEMBER_BOX = [
    "input#rememberMyDeviceCheckbox",
    "label:has-text('Remember my device') input",
]
REMEMBER_LABEL = [
    "label:has(input#rememberMyDeviceCheckbox)",
    "label:has-text('Remember my device')",
]
# On the real page Verify is a link styled as a button
VERIFY_BUTTON = [
    "a.form-actions__button:text-is('Verify')",
    "a.btn:text-is('Verify')",
    "button:text-is('Verify')",
    "button:has(:text-is('Verify'))",
    "input[type='submit'][value='Verify']",
]
POLL_MS = 100


class LoginError(Exception):
    """Sign-in didn't finish. The message never holds the address's query or a secret."""


class MfaSetupError(LoginError):
    """The site wants two-factor authentication set up, which takes a person."""


class BotCheckError(LoginError):
    """The site's bot check showed a challenge or refused the sign-in."""


class SignOutError(Exception):
    """Sign-out didn't finish, so whoever signs in next can't be trusted to be alone."""


class Step(StrEnum):
    SIGNED_IN = "signed in"
    LOGIN = "login"
    CODE = "code"
    OTHER = "other"


@dataclass(frozen=True)
class Timeouts:
    """Milliseconds, except where the name says otherwise."""

    field: int = 15_000  # a field or button appearing
    after_submit: int = 30_000  # the page moving on after the password
    mfa_settle_s: float = 8  # the form gone and no app yet, before that counts as MFA
    mfa: int = 300_000  # someone opening the emailed link; leave room in the job's time limit
    menu: int = 3_000  # a menu opening after a click
    sign_out: int = 20_000  # leaving the app after Sign out
    person: int = 600_000  # someone at the screen signing in by hand after a bot check


Observer = Callable[[str], None]
OnMfa = Callable[[], None]
GetTotpKey = Callable[[], str | None]
OnPersonNeeded = Callable[[], None]


def _ignore(_: str) -> None:
    pass


def classify(url: str, login_url: str) -> Step:
    """Work out the sign-in step from an address. Pure, so it's easy to test."""
    parts = urlsplit(url)
    if parts.hostname != urlsplit(login_url).hostname:
        return Step.OTHER
    path = parts.path.lower()
    if path == APP_PATH or path.startswith(f"{APP_PATH}/"):
        return Step.SIGNED_IN
    if LOGIN_PATH in path:
        return Step.LOGIN
    return Step.OTHER


def _path(page: Page) -> str:
    return urlsplit(page.url).path


def _in_app(page: Page, site: Site) -> bool:
    """Signed in: an app address with the Account menu showing (see the module's notes)."""
    return (classify(page.url, site.login_url) is Step.SIGNED_IN
            and find_first([page], ACCOUNT_MENU, 0)[0] is not None)


def _check_bot_wall(page: Page) -> None:
    found, selector = find_first([page], BOT_CHECK, 0)
    if found is not None:
        raise BotCheckError(f"the site is showing a CAPTCHA or bot check ({selector})")


def _check_mfa_setup(page: Page) -> None:
    found, selector = find_first([page], MFA_SETUP, 0)
    if found is not None:
        raise MfaSetupError(f"the site wants two-factor authentication set up ({selector})")


def sign_out(page: Page, site: Site, timeouts: Timeouts | None = None,
             observer: Observer = _ignore) -> None:
    """Account, then Sign out, then wait to leave the app. Raises SignOutError otherwise.

    A failed download can leave the page somewhere with no menu, such as a browser error
    page. The session is still open there, so this goes back to the site first.
    """
    t = timeouts or Timeouts()
    if classify(page.url, site.login_url) is not Step.SIGNED_IN:
        try:
            if _open_login_form(page, site, t) is Step.LOGIN:
                return
        except (LoginError, PwError) as e:
            raise SignOutError(f"couldn't get back to the site ({type(e).__name__})") from None
    account, selector = find_first([page], ACCOUNT_MENU, t.field)
    if account is None:
        raise SignOutError(f"no Account menu on {_path(page)}")
    log.info("sign-out: opening the account menu (%s)", selector)
    opened = click_until(account, lambda: find_first([page], SIGN_OUT_ITEM, t.menu)[0] is not None,
                         "account menu")
    if opened is None:
        raise SignOutError(f"the Account menu didn't show Sign out on {_path(page)}")
    observer("account_menu")
    item, _ = find_first([page], SIGN_OUT_ITEM, t.menu)
    if item is None:
        raise SignOutError(f"Sign out disappeared from the menu on {_path(page)}")

    def left_app() -> bool:
        try:
            page.wait_for_url(lambda url: classify(url, site.login_url) is not Step.SIGNED_IN,
                              timeout=t.sign_out)
        except PwError:  # includes a timeout
            return False
        return True

    # The Account button's tooltip can cover the item while the mouse is still on the button
    try:
        item.hover(force=True, timeout=t.menu)
    except PwError as e:
        log.debug("sign-out: couldn't move the mouse to Sign out (%s)", type(e).__name__)
    how = click_until(item, left_app, "Sign out")
    if how is None:
        raise SignOutError("still in the app after Sign out")
    log.info("sign-out: signed out (%s)", how)


def _open_login_form(page: Page, site: Site, t: Timeouts) -> Step:
    """Load the sign-in page and wait until it shows the form or the app's menu."""
    page.goto(site.login_url, wait_until="domcontentloaded")
    deadline = time.monotonic() + t.field / 1000
    while True:
        if find_first([page], EMAIL_FIELD, 0)[0] is not None:
            return Step.LOGIN
        if _in_app(page, site):
            return Step.SIGNED_IN
        _check_mfa_setup(page)  # a session left on it by an earlier sign-in
        if time.monotonic() > deadline:
            raise LoginError(f"neither the sign-in form nor the app appeared on {_path(page)}")
        page.wait_for_timeout(POLL_MS)


def _usable_login_form(page: Page, site: Site, t: Timeouts) -> bool:
    """The page already shows a sign-in form to use as is, like the one a sign-out leaves.

    Waits up to `field` for the form, as the sign-out may still be passing through app
    addresses on its way there. A page that shows the app instead is no use.
    """
    if urlsplit(page.url).scheme not in ("http", "https"):
        return False  # a new tab: nothing has loaded yet
    deadline = time.monotonic() + t.field / 1000
    try:
        while find_first([page], EMAIL_FIELD, 0)[0] is None:
            if _in_app(page, site) or time.monotonic() > deadline:
                return False
            page.wait_for_timeout(POLL_MS)
        return (find_first([page], PASSWORD_FIELD, 0)[0] is not None
                and find_first([page], SIGN_IN_BUTTON, 0)[0] is not None
                and find_first([page], FORM_ERROR + BOT_CHECK, 0)[0] is None)
    except PwError:
        return False


def _to_a_clean_login_form(page: Page, site: Site, t: Timeouts) -> None:
    if _usable_login_form(page, site, t):
        log.info("sign-in: using the sign-in form already on %s", _path(page))
        return
    if _open_login_form(page, site, t) is Step.LOGIN:
        return
    log.warning("sign-in: a session was still open, so signing it out first")
    sign_out(page, site, t)
    if _open_login_form(page, site, t) is not Step.LOGIN:
        raise SignOutError("still signed in after signing out")


def _check_form_error(page: Page) -> None:
    """Raise as soon as the site says why it refused, instead of waiting for the form to go.

    The message is fixed text, never the page's, which could change to include anything.
    """
    found, _ = find_first([page], FORM_ERROR, 0)
    if found is None:
        return
    try:
        text = found.inner_text(timeout=1_000)
    except PwError:
        text = ""
    if "captcha" in text.casefold():
        raise BotCheckError("the site's bot check (reCAPTCHA) refused the sign-in, so it "
                            "stopped without trying again")
    raise LoginError("the site showed an error after the email and password were sent")


def _required(page: Page, candidates: list[str], what: str, t: Timeouts):
    found, selector = find_first([page], candidates, t.field)
    if found is None:
        raise LoginError(f"the {what} did not appear on {_path(page)}")
    log.info("sign-in: found the %s (%s)", what, selector)
    return found


def _wait_after_submit(page: Page, site: Site, t: Timeouts) -> Step:
    """Return SIGNED_IN, CODE, or OTHER (MFA), or raise if the form never goes away.

    The form also vanishes for a moment on the way into the app, so it must stay gone for
    a while before this counts as MFA, or every normal sign-in would send a notification.
    An app address is on the way in, not MFA, until the app has had `after_submit` to load.
    """
    deadline = time.monotonic() + t.after_submit / 1000
    form_gone_since: float | None = None
    while True:
        if _in_app(page, site):
            return Step.SIGNED_IN
        _check_bot_wall(page)
        now = time.monotonic()
        if classify(page.url, site.login_url) is Step.SIGNED_IN:
            form_gone_since = None
            if now > deadline:
                raise LoginError(f"the app didn't finish loading on {_path(page)}")
        elif find_first([page], EMAIL_FIELD + PASSWORD_FIELD, 0)[0] is not None:
            _check_form_error(page)
            form_gone_since = None
            if now > deadline:
                raise LoginError("the site did not accept the email and password")
        else:
            _check_mfa_setup(page)  # at once, without waiting for the page to settle
            if find_first([page], CODE_PAGE, 0)[0] is not None:
                return Step.CODE
            form_gone_since = form_gone_since or now
            if now - form_gone_since >= t.mfa_settle_s:
                return Step.OTHER
        page.wait_for_timeout(POLL_MS)


def _wait_for_mfa(page: Page, site: Site, t: Timeouts, on_mfa: OnMfa) -> None:
    seconds = t.mfa // 1000
    log.warning("sign-in: the site wants MFA on %s; waiting up to %d seconds",
                _path(page), seconds)
    on_mfa()
    deadline = time.monotonic() + t.mfa / 1000
    while not _in_app(page, site):
        _check_mfa_setup(page)  # in case it shows only after the page settled
        if time.monotonic() > deadline:
            raise LoginError(f"MFA was not completed within {seconds} seconds")
        page.wait_for_timeout(POLL_MS)


def _remember_device(page: Page, t: Timeouts) -> None:
    """Check "Remember my device", and confirm it's checked. Best effort: without it the
    sign-in still works.

    The checkbox is read whether or not it shows, and only an unchecked one is clicked. The
    click goes to its label, as a person's would: on the real site a styled box covers the
    checkbox, so clicking the checkbox itself waits until it times out. Each click gets
    `t.menu`, so a page where it can't work costs seconds, not the browser's whole wait.
    """
    try:
        box = next((page.locator(s).first for s in REMEMBER_BOX
                    if page.locator(s).count()), None)
        if box is None:
            raise LookupError("no checkbox")
        how = "already checked"
        if not box.is_checked():
            label, how = find_first([page], REMEMBER_LABEL, 0)
            if label is not None:
                label.click(timeout=t.menu)
            elif box.is_visible():
                box.check(timeout=t.menu)
                how = "the checkbox"
            else:
                raise LookupError("no label, and the checkbox doesn't show")
        if not box.is_checked():
            raise LookupError("still unchecked")
    except (LookupError, PwError) as e:
        log.warning("sign-in: couldn't check Remember my device (%s: %s); going on without it",
                    type(e).__name__, e if isinstance(e, LookupError) else "")
        return
    log.info("sign-in: checked Remember my device (%s)", how)


def _enter_code(page: Page, site: Site, t: Timeouts, get_totp_key: GetTotpKey | None) -> None:
    """Type the authenticator code and click Verify, once. Raises unless the app loads."""
    key = get_totp_key() if get_totp_key else None
    if not key:
        raise MfaSetupError("the site asks for an authenticator code, but no TOTP key is stored")
    field = _required(page, CODE_FIELD, "code field", t)
    button = _required(page, VERIFY_BUTTON, "Verify button", t)
    _remember_device(page, t)  # first, so its clicks don't age the code
    try:
        code = fresh_code(key)  # may wait up to 30 seconds for a code with time left
    except TotpKeyError as e:
        raise MfaSetupError(str(e)) from None
    field.fill(code)
    log.info("sign-in: sending the authenticator code")
    button.click()
    deadline = time.monotonic() + t.after_submit / 1000
    while not _in_app(page, site):
        _check_bot_wall(page)
        if time.monotonic() > deadline:
            if find_first([page], CODE_PAGE, 0)[0] is not None:
                raise LoginError("the site did not accept the authenticator code")
            raise LoginError(f"the app didn't load after the authenticator code on {_path(page)}")
        page.wait_for_timeout(POLL_MS)


def _wait_for_person(page: Page, site: Site, t: Timeouts, why: BotCheckError,
                     on_person_needed: OnPersonNeeded) -> None:
    """Wait for someone at the screen to sign in by hand. Nothing is typed or clicked here."""
    minutes = t.person // 60_000
    log.warning("sign-in: %s; waiting up to %d minutes for a person to sign in by hand",
                why, minutes)
    on_person_needed()
    deadline = time.monotonic() + t.person / 1000
    while not _in_app(page, site):
        if time.monotonic() > deadline:
            raise BotCheckError(f"{why}, and nobody signed in by hand within {minutes} minutes")
        page.wait_for_timeout(POLL_MS)


def sign_in(page: Page, site: Site, credential: Credential, timeouts: Timeouts | None = None,
            on_mfa: OnMfa | None = None, observer: Observer = _ignore,
            wait_for_person: OnPersonNeeded | None = None,
            get_totp_key: GetTotpKey | None = None) -> None:
    """Sign out anyone still there, then sign this credential in, or raise.

    The email and password, and an authenticator code made from `get_totp_key`'s key, are each
    sent at most once, so a wrong one can't lock the account by repeating. Never retried by
    this function or its callers. A bot check raises BotCheckError, unless `wait_for_person` is
    given: then it's called, and the run waits for someone at the screen to sign in by hand.
    That's for runs watched on screen, never a job.
    """
    t = timeouts or Timeouts()
    _to_a_clean_login_form(page, site, t)
    try:
        _check_bot_wall(page)
        observer("login")  # before typing, so a saved copy holds nothing typed
        _required(page, EMAIL_FIELD, "email field", t).fill(credential.username)
        _required(page, PASSWORD_FIELD, "password field", t).fill(credential.password)
        _required(page, SIGN_IN_BUTTON, "Sign in button", t).click()
        step = _wait_after_submit(page, site, t)
    except BotCheckError as e:
        if wait_for_person is None:
            raise
        _wait_for_person(page, site, t, e, wait_for_person)
        log.info("sign-in: signed in by hand")
        return
    if step is Step.CODE:
        observer("mfa_code")  # before typing, so a saved copy holds no code
        _enter_code(page, site, t, get_totp_key)
    elif step is not Step.SIGNED_IN:
        observer("mfa")
        _check_mfa_setup(page)  # before the push, which asks for an emailed link
        _wait_for_mfa(page, site, t, on_mfa or (lambda: None))
    log.info("sign-in: signed in")
