"""Sign-in, verification, statements pages, and whole runs, in real Edge against FakeBank.

FakeBank mirrors what's known of the real site: a sign-in form in an iframe whose fields sit
in shadow roots, hidden copies of controls, a device-verification page, a dashboard, and one
statements page per account in three kinds, modeled on --dump outlines of the real ones.
Playwright answers its requests from here, and the PDFs come from a server on 127.0.0.1, so
nothing leaves this machine. These run on machines with Edge, and are skipped elsewhere.
Headless Edge treats PDFs differently, so also run them in visible windows:

    $env:AUTOMATION_TEST_HEADED = "1"; uv run pytest bank1/tests/test_flow.py
"""

import datetime as dt
import http.server
import json
import os
import threading
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import keyring
import pytest
from playwright.sync_api import Error as PwError
from playwright.sync_api import sync_playwright

from automation_common.secrets import Credential
from bank1_portal import activity_fetch, session, statements_fetch
from bank1_portal import activity_main as activity_module
from bank1_portal import capture as capture_module
from bank1_portal import login as login_module
from bank1_portal.config import Site
from bank1_portal.login import LoginError, Timeouts, VerificationTimeout, sign_in, sign_out
from bank1_portal.main import main

HOST = "https://bank.example.invalid"
LOGIN = "/logon"
DASHBOARD = "/web/dashboard"
VERIFY = "/web/verify"
NAME = "FakeBankName"  # the bank's name in file names: private, so never in a log
SITE = Site(f"{HOST}{LOGIN}", NAME)
USER = "fake-user"
PASSWORD = "made-up-password"
CRED = Credential(USER, PASSWORD)
HEADED = bool(os.environ.get("AUTOMATION_TEST_HEADED"))
# Tests run in parallel, so a busy machine can be slow to show a page. FAST's waits are roomy:
# each ends as soon as what it waits for shows up. A test that waits one out on purpose uses
# SHORT's value for just that one, so it doesn't take the full roomy time
FAST = Timeouts(field=10_000, after_submit=10_000, choice=10_000, verify=10_000,
                dashboard=10_000, sign_out=10_000, poll=100)
SHORT = Timeouts(field=2_000, after_submit=3_000, choice=1_500, verify=1_500, dashboard=1_000,
                 sign_out=1_500, poll=100)
NO_APPROVAL = replace(FAST, verify=SHORT.verify)
NO_CHOOSER = replace(FAST, choice=SHORT.choice)
REJECTED = replace(FAST, after_submit=SHORT.after_submit)
NO_SIGN_OUT = replace(FAST, sign_out=SHORT.sign_out)
# The same for the fetch modules' waits and the browser's actions: roomy, unless a whole run
# names a wait it runs out in waits_out
ROOMY_MS = 10_000
STATEMENT_WAITS = {"PAGE_TIMEOUT_MS": 2_000, "STEP_TIMEOUT_MS": 700, "DOWNLOAD_TIMEOUT_MS": 1_500}
ACTIVITY_WAITS = {"PAGE_TIMEOUT_MS": 2_000, "STEP_TIMEOUT_MS": 1_500, "DOWNLOAD_TIMEOUT_MS": 2_000}

# id: (kind, page name, suffix, row controls, years newest first as
#      (year, rows as (date cell, type cell, file on the PDF server)))
# Rows that share a date sit in a group, and only the group's first row shows the date
ACCOUNTS = {
    "chk1": ("checking", "FakeChecking", "9871", "menus",
             [(2026, [("Sep 30, 2026", "Statement", "chk1-sep"),
                      ("Oct 31, 2026", "Statement", "chk1-oct"),
                      ("", "Privacy Notice", "chk1-notice"),
                      ("Aug 31, 2026", "Statement", "chk1-aug")])]),
    "card1": ("card", "FakeCard", "8972", "links",
              [(2026, [("Oct 27, 2026", "Statement", "card1-oct"),
                       ("Sep 27, 2026", "Statement", "card1-sep")])]),
    "inv1": ("investment", "FakeInvest", "7983", "links",
             [(2026, [("Oct 31, 2026", "Multi", "inv1-oct-multi"),
                      ("", "Single", "inv1-oct-single"),
                      ("Sep 30, 2026", "Multi", "inv1-sep-multi"),
                      ("", "2026 Annual Disclosure Cover Letter", "inv1-sep-multi-letter"),
                      ("", "Single", "inv1-sep-single"),
                      ("", "2026 Annual Disclosure Cover Letter", "inv1-sep-single-letter")])]),
}

COMPONENTS = """<script>
customElements.define('mds-text-input', class extends HTMLElement {
  connectedCallback() {
    const input = document.createElement('input');
    input.id = this.id + '-input-field';
    input.type = this.getAttribute('type') || 'text';
    this.attachShadow({mode: 'open'}).appendChild(input);
  }
});
customElements.define('mds-account-header', class extends HTMLElement {
  connectedCallback() {
    this.attachShadow({mode: 'open'}).innerHTML = `<h2>${this.getAttribute('name')}</h2>`;
  }
});
customElements.define('mds-list-item', class extends HTMLElement {
  constructor() { super(); this.attachShadow({mode: 'open'}).innerHTML = '<li><slot></slot></li>'; }
});
</script>"""

LOGIN_PAGE = """<h1>Welcome</h1><p>Get our mobile app</p>
<iframe id="logonbox" src="/logon-frame" style="width:500px;height:300px"></iframe>"""

LOGON_FRAME = COMPONENTS + """
<input type="password" style="display:none">
<mds-text-input id="userId"></mds-text-input>
<mds-text-input id="password" type="password"></mds-text-input>
<button id="signin-button" onclick="go()">Sign in</button>
__CHALLENGE__
<script>
  const value = (id) => document.getElementById(id).shadowRoot.querySelector('input').value;
  async function go() {
    const r = await fetch('/api/login', {method: 'POST',
      body: JSON.stringify({username: value('userId'), password: value('password')})});
    const answer = await r.json();
    if (answer.go) top.location = answer.go;
  }
</script>"""

CHALLENGE = "<iframe title='recaptcha challenge expires in two minutes' src='about:blank'></iframe>"

SIGN_OUT = "<button onclick=\"__SIGN_OUT__\">Sign out</button>"

# As on the real page: a side menu listing every account, the open account's heading, a
# year filter, and a table that fills in a moment after the page loads. Each row has a date
# cell, a type cell, and its controls. Checking rows have a view menu and a download menu
# holding the standard and accessible PDFs; other rows have a view link and a download link.
# Viewing fetches a "-view" file, which a run must never do
STATEMENTS_PAGE = """__SIGN_OUT_BUTTON__
<div id="statementsMenu">__MENU__</div>
<div class="document-list-header STATEMENTS"><h2 id="pageTitle">__HEADING__</h2></div>
<div id="accountsAccordian-STATEMENTS">
  <span>Statements</span> View:
  <div id="filterstyledselect-0">
    <input id="header-filterstyledselect-0" readonly>
    <button id="iconButton-filterstyledselect-0" onclick="toggleYears()">v</button>
    <ul id="ul-list-container-filterstyledselect-0" role="listbox" style="display:none"></ul>
  </div>
  <div id="accountsTable-STATEMENTS"><table><tbody id="rows"></tbody></table></div>
</div>
<div id="accountsAccordian-TAX_DOCUMENTS"><table style="display:none">
  <tr id="accountsTable-TAX_DOCUMENTS-row0"><td>Dec 31, 2026</td><td>Statement</td></tr>
</table></div>
<script>
const YEARS = __YEARS__, CONTROLS = '__CONTROLS__', BASE = '__BASE__', STANDARD = __STANDARD__;
const list = document.getElementById('ul-list-container-filterstyledselect-0');
const said = (text) =>
  `<span class="accessible-text" style="position:absolute;clip:rect(0 0 0 0)">${text}</span>`;
const go = (file) => { location = `${BASE}/${file}.pdf`; return false; };
function toggleYears() { list.style.display = list.style.display === 'none' ? 'block' : 'none'; }
function toggle(id) {
  const menu = document.getElementById(id);
  menu.style.display = menu.style.display === 'none' ? 'block' : 'none';
  return false;
}
function controls(id, i, file, date) {
  if (CONTROLS === 'links') {
    return `<a id="${id}-cell3-requestThisDocumentAnchor-pdf" href="#"
              onclick="return go('${file}-view')">[view]${said(date + ' , opens document')}</a>
            <a id="${id}-cell3-requestThisDocumentAnchor-download" href="#"
              onclick="return go('${file}')">[save]${said(date + ' Saves document')}</a>`;
  }
  const standard = STANDARD ? `<li><a id="item-0-${i}-downloadPDFOption" href="#"
      onclick="return go('${file}-standard')">PDF</a></li>` : '';
  return `<div id="requestThisDocumentDropdown-${id}-cell3">
      <a id="header-requestThisDocumentDropdown-${id}-cell3" class="header" href="#"
        onclick="return toggle('${id}-view')">[view]${said(date + ' Opens document menu')}</a>
      <div id="${id}-view" style="display:none"><ul>
        <li><a id="item-0-${i}-requestPDFOption" href="#"
          onclick="return go('${file}-view')">PDF</a></li></ul></div></div>
    <div id="${id}-cell3-downloadDocumentDropdown">
      <a id="header-${id}-cell3-downloadDocumentDropdown" class="header" href="#"
        onclick="return toggle('${id}-save')">
          [save]${said(date + ' Opens menu to save document')}</a>
      <div id="${id}-save" style="display:none"><ul>${standard}
        <li><a id="item-1-${i}-downloadAccessiblePDFOption" href="#"
          onclick="return go('${file}-accessible')">Accessible PDF</a></li></ul></div></div>`;
}
function show(year) {
  const box = document.getElementById('header-filterstyledselect-0');
  box.value = year;
  box.setAttribute('aria-label', ` View:: ${year}`);
  list.style.display = 'none';
  const rows = (YEARS.find(([y]) => y === year) || [0, []])[1];
  let date = '';
  const body = document.getElementById('rows');
  body.innerHTML = '';
  setTimeout(() => {
    body.innerHTML = rows.map(([cell, type, file], i) => {
      const id = `accountsTable-STATEMENTS-row${i}`;
      date = cell || date;
      return `<tr id="${id}"><td id="${id}-cell0">${cell}</td><td id="${id}-cell1">${type}</td>
        <td id="${id}-cell2">--</td><td id="${id}-cell3">${controls(id, i, file, date)}</td></tr>`;
    }).join('');
  }, 300);
}
list.innerHTML = YEARS.map(([y]) => `<li><a role="option" href="#"
  onclick="show(${y}); return false"><span class="primary">${y}</span></a></li>`).join('');
show(YEARS[0][0]);
</script>"""


# The activity download page, as the old process's selectors describe it: a "Direct Download"
# form whose controls are web components. The account drop-down shows the open account. The
# Activity drop-down's options sit in its light DOM, each label in the option's shadow root, in
# a different order for each kind. The date boxes are inputs two shadow roots down, and they
# register a date only on a real change event, as the real ones ignore pasted values. A hidden
# copy of the Download button sits in a mobile footer, and the side menu lists every account
ACTIVITY_PAGE = """__SIGN_OUT_BUTTON__
<div id="sideMenu">__MENU__</div>
<div id="downloadAccountActivity">
  <h2>Direct Download</h2>
  <mds-select id="account-selector" data-label="__ACCOUNT__"></mds-select>
  <mds-select id="downloadFileTypeOption" data-label="__FILE_TYPE__"></mds-select>
  <mds-select id="downloadActivityOptionId" data-label="__FIRST__">__OPTIONS__</mds-select>
  <div id="dates" style="display:none">
    <mds-datepicker id="accountActivityFromDate"></mds-datepicker>
    <mds-datepicker id="accountActivityToDate"></mds-datepicker>
  </div>
  <mds-button id="download" data-label="Download"></mds-button>
  <div style="display:none"><mds-button id="download" data-label="Download"></mds-button></div>
</div>
<script>
const registered = {};
customElements.define('mds-select', class extends HTMLElement {
  connectedCallback() {
    const root = this.attachShadow({mode: 'open'});
    root.innerHTML = `<button>${this.dataset.label}</button>` +
      '<div class="list" hidden><slot></slot></div>';
    root.querySelector('button').onclick = () => {
      const list = root.querySelector('.list');
      list.hidden = !list.hidden;
    };
  }
});
customElements.define('mds-select-option', class extends HTMLElement {
  connectedCallback() {
    this.attachShadow({mode: 'open'}).innerHTML = `<div>${this.dataset.label}</div>`;
    this.onclick = () => {
      this.parentElement.shadowRoot.querySelector('.list').hidden = true;
      if (this.dataset.label === 'Choose a date range') {
        document.getElementById('dates').style.display = 'block';
      }
    };
  }
});
customElements.define('mds-text-input', class extends HTMLElement {
  connectedCallback() {
    const input = document.createElement('input');
    input.id = this.id + '-input';
    input.onchange = () => { registered[this.id] = input.value; };
    this.attachShadow({mode: 'open'}).appendChild(input);
  }
});
customElements.define('mds-datepicker', class extends HTMLElement {
  connectedCallback() {
    const field = document.createElement('mds-text-input');
    field.id = this.id + '-input';
    this.attachShadow({mode: 'open'}).appendChild(field);
  }
});
customElements.define('mds-button', class extends HTMLElement {
  connectedCallback() {
    const root = this.attachShadow({mode: 'open'});
    root.innerHTML = `<button>${this.dataset.label}</button>`;
    root.querySelector('button').onclick = () => {
      const from = registered['accountActivityFromDate-input'];
      const to = registered['accountActivityToDate-input'];
      if (!from || !to) return;  // as on the real page: nothing happens
      const range = `from=${encodeURIComponent(from)}&to=${encodeURIComponent(to)}`;
      location = `/api/activity/__ID__?${range}`;
    };
  }
});
</script>"""

ACTIVITY_OPTIONS = {
    "checking": ["Current display, including filters", "Since last statement",
                 "Choose a date range", "All transactions"],
    "card": ["Current display, including filters", "Last statement", "Year to date",
             "Since last download", "Last 30 days", "Choose a date range"],
}


class PdfServer:
    """Serves files over a real connection on 127.0.0.1, as attachments unless told inline."""

    def __init__(self):
        self.files = {}
        self.fetches = []
        self.inline = False  # shown in the page, which leads it away from the list
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                path = urlsplit(self.path).path
                owner.fetches.append(path)
                body = owner.files.get(path, b"not found")
                self.send_response(200 if path in owner.files else 404)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(body)))
                how = "inline" if owner.inline else "attachment"
                self.send_header("Content-Disposition", f'{how}; filename="statement.pdf"')
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self._server.server_port}"
        # A short poll, so shutdown() at the end of each test doesn't wait up to half a second
        threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


# After the push option, as on the real page: Next and Cancel are mds-buttons whose shadow root
# holds the button, its label, and a hidden copy of the label. A hidden copy of each sits in a
# mobile-only footer. Next sends the push
NEXT_BUTTON = """
<mds-button id="next-content" data-label="Next" data-go="/web/verify/sent"></mds-button>
<div style="display:none"><mds-button id="next-button" data-label="Next" data-go="/web/verify/sent">
</mds-button></div>"""
NEXT_PAGE = """
<h1>We'll send a notification to your device</h1>
<p>Select Next to get a push notification on your phone.</p>
__NEXT__
<mds-button id="cancel-content" data-label="Cancel" data-go="/web/verify"></mds-button>
<script>
customElements.define("mds-button", class extends HTMLElement {
  connectedCallback() {
    const label = this.dataset.label;
    const root = this.attachShadow({mode: "open"});
    root.innerHTML = `<button class="button"><span class="button__label">${label}</span>` +
      `<span class="accessible-text" style="display:none">${label}</span></button>`;
    root.querySelector("button").onclick = () => { location = this.dataset.go; };
  }
});
</script>"""


class FakeBank:
    """One login, answered by Playwright."""

    def __init__(self, signed_in=False, verify=False, approve=False, reject=False,
                 challenge=False, sign_out_works=True, expired=(), show=None,
                 no_standard=False, new_year=False, chooser="notification",
                 next_button=True):
        self.signed_in = signed_in
        self.verify = verify  # the site asks to verify the device
        self.approve = approve  # the person approves it on the phone
        self.reject = reject
        self.challenge = challenge
        self.sign_out_works = sign_out_works
        self.expired = set(expired)  # account ids whose links now go to the dashboard
        self.show = show or {}  # account id: the heading its page shows instead
        self.file_type = "Spreadsheet (Excel, CSV)"  # the activity form's File type
        self.no_standard = no_standard  # the download menu has only the accessible PDF
        self.new_year = new_year  # the list opens on a year with no statements yet
        # The verification page: "notification" shows the real chooser, "push" the chooser as
        # it was before the site renamed its options, "other" a chooser without the push
        # option, and None skips the chooser because the site sent the push itself
        self.chooser = chooser
        self.next_button = next_button  # the page after the push option has a Next button
        self.activity = {}  # account id: the CSV its download sends
        self.activity_requests = []  # (account id, from, to)
        self.pushes = 0
        self.app_sign_ins = 0
        self.logins = []
        self.paths = []
        self.server = None

    def _html(self, route, body):
        route.fulfill(status=200, content_type="text/html", body=f"<!doctype html>{body}")

    def _go(self, route, path):
        self._html(route, f"<script>location.replace('{HOST}{path}')</script>")

    def _sign_out_button(self):
        return SIGN_OUT.replace("__SIGN_OUT__",
                                "location='/logoff'" if self.sign_out_works else "")

    def _statements(self, route, account_id):
        kind, name, suffix, controls, years = ACCOUNTS[account_id]
        if self.new_year:
            years = [(years[0][0] + 1, []), *years]
        menu = "".join(f"<a href='#'>{n} (...{x})</a>" for _, n, x, _, _ in ACCOUNTS.values())
        page = (STATEMENTS_PAGE.replace("__SIGN_OUT_BUTTON__", self._sign_out_button())
                .replace("__MENU__", menu)
                .replace("__HEADING__", self.show.get(account_id, f"{name} (...{suffix})"))
                .replace("__YEARS__", json.dumps(years)).replace("__CONTROLS__", controls)
                .replace("__BASE__", self.server.base)
                .replace("__STANDARD__", "false" if self.no_standard else "true"))
        return self._html(route, page)

    def _activity_page(self, route, account_id):
        kind, name, suffix, _, _ = ACCOUNTS[account_id]
        options = "".join(f'<mds-select-option data-label="{label}"></mds-select-option>'
                          for label in ACTIVITY_OPTIONS[kind])
        menu = "".join(f"<a href='#'>{n} (...{x})</a>" for _, n, x, _, _ in ACCOUNTS.values())
        page = (ACTIVITY_PAGE.replace("__SIGN_OUT_BUTTON__", self._sign_out_button())
                .replace("__MENU__", menu)
                .replace("__ACCOUNT__", self.show.get(account_id, f"{name} (...{suffix})"))
                .replace("__FIRST__", ACTIVITY_OPTIONS[kind][0])
                .replace("__FILE_TYPE__", self.file_type)
                .replace("__OPTIONS__", options).replace("__ID__", account_id))
        return self._html(route, page)

    def _activity_csv(self, route, account_id, query):
        self.activity_requests.append((account_id, query["from"][0], query["to"][0]))
        return route.fulfill(status=200, content_type="text/csv", body=self.activity[account_id],
                             headers={"Content-Disposition": 'attachment; filename="x.CSV"'})

    def handle(self, route):
        request = route.request
        if self.server and request.url.startswith(self.server.base):
            return route.continue_()
        if request.url == "about:blank":
            return route.continue_()
        path = urlsplit(request.url).path
        self.paths.append(path)
        if path.startswith("/api/activity/") and self.signed_in:
            return self._activity_csv(route, path.rsplit("/", 1)[-1],
                                      parse_qs(urlsplit(request.url).query))
        if path == "/api/login":
            return self._api_login(route, json.loads(request.post_data))
        if path == "/logoff":
            self.signed_in = False
            return self._html(route, "<h1>You're signed out</h1>")
        if path == LOGIN:
            return self._go(route, DASHBOARD) if self.signed_in else self._html(route, LOGIN_PAGE)
        if path == "/logon-frame":
            return self._html(route, LOGON_FRAME.replace("__CHALLENGE__",
                                                         CHALLENGE if self.challenge else ""))
        if path == VERIFY:
            return self._html(route, self._chooser() if self.chooser else self._sent())
        if path == VERIFY + "/push":
            return self._html(route, NEXT_PAGE.replace(
                "__NEXT__", NEXT_BUTTON if self.next_button else ""))
        if path == VERIFY + "/sent":
            self.pushes += 1
            return self._html(route, self._sent())
        if path == VERIFY + "/app":
            self.app_sign_ins += 1
            return self._html(route, "<h1>Open our mobile app</h1>")
        if path.startswith("/web/"):
            if not self.signed_in:
                return self._go(route, LOGIN)
            account_id = path.rsplit("/", 1)[-1]
            if path.startswith("/web/statements/") and account_id not in self.expired:
                return self._statements(route, account_id)
            if path.startswith("/web/activity/") and account_id not in self.expired:
                return self._activity_page(route, account_id)
            if path != DASHBOARD:
                return self._go(route, DASHBOARD)
            return self._html(route, f"{self._sign_out_button()}<h1>Accounts</h1>")
        return self._html(route, "<h1>Other</h1>")

    def _sent(self):
        approve = f"<script>setTimeout(() => location = '{DASHBOARD}', 700)</script>"
        if self.approve:
            self.signed_in = True
        return ("<h1>Let's make sure it's you</h1><p>We sent a notification to your mobile "
                "app.</p>" + (approve if self.approve else ""))

    # Each chooser's list id, hidden copy's id, and (name, words under it, where it leads)
    CHOOSERS = {
        # As on the real page now
        "notification": ("listContainer", "INAPP", [
            ("Get a notification", "We&#39;ll send a push notification to your device.", "push"),
            ("Open our mobile app", "Sign in to our mobile app on your device.", "app")]),
        # As it was before the site renamed its options
        "push": ("optionsList", "inAppSend", [
            ("Confirm using our mobile app", "We will send a push notification to your device.",
             "push"),
            ("Sign into our mobile app", "Open our mobile app on your device.", "app")]),
        "other": ("listContainer", "TEXT", [
            ("Get a text message", "We&#39;ll text a code to your phone.", "push"),
            ("Open our mobile app", "Sign in to our mobile app on your device.", "app")]),
    }

    def _chooser(self):
        list_id, hidden_id, choices = self.CHOOSERS[self.chooser]
        # As on the real page: each option is a list item in mds-list's shadow root, its text
        # in a label that does nothing when clicked, beside a link holding only an arrow icon,
        # named by its aria-label. A hidden mds-list-item holds the first option's words
        options = "".join(
            f"<li><span class='accessible-text' style='position:absolute;clip:rect(0 0 0 0)'>"
            f"{name}, {about}</span><label>{name}</label><span>{about}</span>"
            f"<a href='{VERIFY}/{to}' aria-label='{name} , {about}'><span>&gt;</span></a></li>"
            for name, about, to in choices)
        return ("<h1>Let's make sure it's you</h1><p>For your security, we need to confirm "
                "your identity. Choose a confirmation method to continue.</p>"
                f"<mds-list id='{list_id}'></mds-list>"
                f"<mds-list-item id='{hidden_id}' hidden>{choices[0][0]}</mds-list-item>"
                "<a href='#'>Call us for a one-time code or use an existing code</a>"
                f"<script>document.getElementById('{list_id}').attachShadow({{mode: 'open'}})"
                f".innerHTML = \"<ul>{options}</ul>\"</script>")

    def _api_login(self, route, fields):
        self.logins.append(fields)
        answer = {}
        if not self.reject and fields == {"username": USER, "password": PASSWORD}:
            answer = {"go": VERIFY if self.verify else DASHBOARD}
            self.signed_in = not self.verify
        return route.fulfill(status=200, content_type="application/json",
                             body=json.dumps(answer))

    def use(self, server, pdfs):
        self.server = server
        server.files = pdfs


@pytest.fixture(scope="session")
def edge_installed():
    with sync_playwright() as pw:
        try:
            pw.chromium.launch(channel="msedge", headless=not HEADED).close()
            return True
        except PwError:
            return False


@pytest.fixture
def needs_edge(edge_installed):
    if not edge_installed:
        pytest.skip("Edge isn't installed here")


@pytest.fixture
def pdf_server():
    server = PdfServer()
    yield server
    server.close()


@pytest.fixture
def open_site(needs_edge, pdf_server):
    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=not HEADED)

        def opened(site):
            ctx = edge.new_context(accept_downloads=True)
            site.use(pdf_server, {})
            ctx.route("**/*", site.handle)
            ctx.set_default_timeout(ROOMY_MS)
            # Page loads get longer: a just-started Edge is slow to load its first page
            # when other tests are starting theirs. No test expects a load to time out
            ctx.set_default_navigation_timeout(15_000)
            return ctx.new_page()
        yield opened
        edge.close()


# ---------------------------------------------- sign-in

def test_a_sign_in_reaches_into_the_frame_and_shadow_roots_and_sends_once(open_site):
    site = FakeBank()
    page = open_site(site)
    sign_in(page, SITE, CRED, FAST)
    assert urlsplit(page.url).path == DASHBOARD
    assert site.logins == [{"username": USER, "password": PASSWORD}]


def test_mobile_app_words_on_the_sign_in_page_never_count_as_verification(open_site):
    asked = []
    sign_in(open_site(FakeBank()), SITE, CRED, FAST, on_verify=lambda: asked.append(1))
    assert asked == []


def test_a_profile_still_signed_in_types_nothing(open_site):
    site = FakeBank(signed_in=True)
    sign_in(open_site(site), SITE, CRED, FAST)
    assert site.logins == []


def test_a_rejected_password_is_sent_once_and_stays_out_of_the_message(open_site):
    site = FakeBank(reject=True)
    with pytest.raises(LoginError, match="did not accept") as e:
        sign_in(open_site(site), SITE, CRED, REJECTED)
    assert len(site.logins) == 1
    assert PASSWORD not in str(e.value)


def test_a_visible_challenge_fails_without_sending_anything(open_site):
    site = FakeBank(challenge=True)
    with pytest.raises(LoginError, match="CAPTCHA"):
        sign_in(open_site(site), SITE, CRED, FAST)
    assert site.logins == []


def test_verification_notifies_once_and_continues_when_approved(open_site):
    asked = []
    site = FakeBank(verify=True, approve=True)
    page = open_site(site)
    sign_in(page, SITE, CRED, FAST, on_verify=lambda: asked.append(1))
    assert asked == [1]
    assert (site.pushes, site.app_sign_ins) == (1, 0)
    assert urlsplit(page.url).path == DASHBOARD


def test_the_chooser_as_it_was_before_the_rename_still_works(open_site):
    asked = []
    site = FakeBank(verify=True, approve=True, chooser="push")
    page = open_site(site)
    sign_in(page, SITE, CRED, FAST, on_verify=lambda: asked.append(1))
    assert asked == [1]
    assert (site.pushes, site.app_sign_ins) == (1, 0)
    assert urlsplit(page.url).path == DASHBOARD


def test_no_next_button_after_the_push_option_fails_without_waiting(open_site):
    site = FakeBank(verify=True, approve=True, next_button=False)
    asked = []
    with pytest.raises(LoginError, match="no Next button"):
        sign_in(open_site(site), SITE, CRED, NO_CHOOSER, on_verify=lambda: asked.append(1))
    assert asked == []
    assert (site.pushes, site.app_sign_ins) == (0, 0)


def test_verification_without_a_chooser_just_waits(open_site):
    asked = []
    site = FakeBank(verify=True, chooser=None)
    page = open_site(site)

    def approve():
        # Someone gets the push and approves it. Only after the run notices the page,
        # so the test doesn't depend on how fast it does
        asked.append(1)
        site.signed_in = True
        page.evaluate(f"setTimeout(() => location = '{DASHBOARD}', 200)")

    # It waits out the chooser, which never shows
    sign_in(page, SITE, CRED, NO_CHOOSER, on_verify=approve)
    assert asked == [1]
    assert urlsplit(page.url).path == DASHBOARD


def test_a_chooser_without_the_push_option_fails_without_choosing(open_site):
    site = FakeBank(verify=True, approve=True, chooser="other")
    asked = []
    with pytest.raises(LoginError, match="no 'Get a notification' push option"):
        sign_in(open_site(site), SITE, CRED, NO_CHOOSER, on_verify=lambda: asked.append(1))
    assert asked == []
    assert (site.pushes, site.app_sign_ins) == (0, 0)


def test_verification_times_out_after_notifying(open_site):
    asked = []
    with pytest.raises(VerificationTimeout, match="verification timed out"):
        sign_in(open_site(FakeBank(verify=True)), SITE, CRED, NO_APPROVAL,
                on_verify=lambda: asked.append(1))
    assert asked == [1]


def test_sign_out_clicks_sign_out_and_waits_for_the_page_to_move(open_site):
    site = FakeBank()
    page = open_site(site)
    sign_in(page, SITE, CRED, FAST)
    sign_out(page, FAST)
    assert site.signed_in is False


# ---------------------------------------------- whole runs

SFTP_HOST = "sftp.example.invalid"
# Not "/bank1", which is also in the run folder's own path on Linux and macOS
SFTP_FOLDER = "/made-up-uploads"


class FakeSftp:
    """The SFTP folder the run uploads to, kept in memory."""

    def __init__(self):
        self.files = {}  # name: bytes
        self.sessions = []  # (config, key, known_hosts) for each connection

    def opener(self):
        @contextmanager
        def open_dir(cfg, key, known_hosts):
            self.sessions.append((cfg, key, known_hosts))
            yield self
        return open_dir

    def write(self, file_name, data):
        self.files[file_name] = data


CONFIG = f"""
[site]
login_url = "{HOST}{LOGIN}"
name_in_files = "{NAME}"

[[accounts]]
label = "entity1_checking"
kind = "checking"
statements_url = "{HOST}/web/statements/chk1"
suffix = "9871"

[[accounts]]
label = "personal_card_1"
kind = "card"
statements_url = "{HOST}/web/statements/card1"
suffix = "8972"
match = "FakeCard (...8972)"

[[accounts]]
label = "personal_invest_1"
kind = "investment"
statements_url = "{HOST}/web/statements/inv1"
suffix = "7983"

[sftp]
host = "{SFTP_HOST}"
user = "made-up-sftp-user"
folder = "{SFTP_FOLDER}"
"""

CHK = "entity1_checking"
CARD = "personal_card_1"
INV = "personal_invest_1"


@pytest.fixture
def whole_run(needs_edge, pdf_server, tmp_path, monkeypatch, pdf_of, letter_pdf):
    """Everything real but the network, the window, and the stored credential."""
    def launch(site):
        def launch_edge(pw, profile):
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile), channel="msedge", headless=not HEADED,
                accept_downloads=True)
            ctx.route("**/*", site.handle)
            ctx.set_default_timeout(ROOMY_MS)
            # Page loads get longer: a just-started Edge is slow to load its first page
            # when other tests are starting theirs. No test expects a load to time out
            ctx.set_default_navigation_timeout(15_000)
            return ctx
        return launch_edge

    notes = []
    letter = letter_pdf
    good = {
        "/chk1-oct-standard.pdf": pdf_of(suffix="9871", closing="10/31/2026"),
        "/chk1-oct-accessible.pdf": pdf_of(suffix="9871", closing="10/31/2026"),
        "/chk1-notice-standard.pdf": letter,
        "/card1-oct.pdf": pdf_of(suffix="8972", opening="Oct 1, 2026", closing="Oct 27, 2026"),
        "/inv1-oct-single.pdf": pdf_of(suffix="7983", closing="October 31, 2026"),
        "/inv1-oct-multi.pdf": pdf_of(suffix="7983", closing="October 31, 2026"),
        "/inv1-sep-multi-letter.pdf": letter,
        "/inv1-sep-single-letter.pdf": letter,
    }

    def start(site, *args, files=None, inline=False, timeouts=FAST, waits_out=()):
        site.use(pdf_server, good if files is None else good | files)
        pdf_server.inline = inline
        monkeypatch.setattr(session, "launch_edge", launch(site))
        monkeypatch.setattr(capture_module, "launch_edge", launch(site))
        monkeypatch.setattr(login_module, "Timeouts", lambda: timeouts)
        monkeypatch.setattr(statements_fetch, "POLL_MS", 100)
        for name, short in STATEMENT_WAITS.items():
            monkeypatch.setattr(statements_fetch, name, short if name in waits_out else ROOMY_MS)
        return main(list(args), notifier=lambda note, masker: notes.append(note) or True,
                    open_dir=sftp.opener())

    def credentials(name, user):
        if name == "automation/sftp-key":
            return SimpleNamespace(username="made-up-sftp-user", password="made-up-sftp-key")
        if name != "bank1/login":
            return None
        return SimpleNamespace(username=USER, password=PASSWORD)

    sftp = FakeSftp()

    monkeypatch.setenv("AUTOMATION_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(keyring, "get_credential", credentials)
    data = tmp_path / "bank1"
    data.mkdir()
    (data / "config.toml").write_text(CONFIG, encoding="utf-8")
    return SimpleNamespace(start=start, data=data, notes=notes, server=pdf_server, sftp=sftp)


def _run_dir(data):
    return sorted((data / "runs").iterdir())[-1]


def _report(data):
    return (_run_dir(data) / "report.txt").read_text(encoding="utf-8")


def _written(data):
    found = ""
    for path in (data / "runs").rglob("*"):
        if path.suffix in (".log", ".txt", ".json"):
            found += path.read_text(encoding="utf-8")
    return found


def _saved(data):
    root = data / "data" / "statements"
    if not root.exists():
        return []
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))  # all in one folder


LETTER = "2026-annual-disclosure-cover-letter"
FILES = {
    CHK: [f"2026-10-31_{NAME}_9871.pdf", f"2026-10-31_{NAME}_9871-privacy-notice.pdf"],
    CARD: [f"2026-10-27_{NAME}_8972.pdf"],
    INV: [f"2026-09-30_{NAME}_7983-multi-{LETTER}.pdf",
          f"2026-09-30_{NAME}_7983-single-{LETTER}.pdf",
          f"2026-10-31_{NAME}_7983-multi.pdf",
          f"2026-10-31_{NAME}_7983-single.pdf"],
}
EVERY_FILE = sorted(sum(FILES.values(), []))


def _files(*labels):
    return sorted(sum((FILES[label] for label in labels), []))


def _path(data, name):
    return data / "data" / "statements" / name


def test_a_normal_run_saves_each_accounts_newest_statement_and_signs_out(whole_run):
    site = FakeBank()
    assert whole_run.start(site) == 0
    assert _saved(whole_run.data) == EVERY_FILE
    assert site.logins == [{"username": USER, "password": PASSWORD}]
    assert site.signed_in is False
    assert whole_run.notes == [{"title": "bank1-statements", "message": "PASS"}]


def test_each_kind_downloads_its_own_statements_and_letters(whole_run):
    assert whole_run.start(FakeBank()) == 0
    assert sorted(whole_run.server.fetches) == [
        "/card1-oct.pdf",
        "/chk1-notice-standard.pdf",
        "/chk1-oct-standard.pdf",  # the standard PDF, not the accessible one
        "/inv1-oct-multi.pdf",
        "/inv1-oct-single.pdf",
        "/inv1-sep-multi-letter.pdf",
        "/inv1-sep-single-letter.pdf",
    ]  # and nothing opened for viewing
    report = _report(whole_run.data)
    for line in (f"OK        statement: {INV} single  (saved 2026-10-31)",
                 f"OK        statement: {INV} multi  (saved 2026-10-31)",
                 f"OK        statement: {INV} letter 1  (saved 2026-09-30)",
                 f"OK        statement: {CHK}  (saved 2026-10-31)",
                 f"OK        statement: {CHK} letter 1  (saved 2026-10-31)"):
        assert line in report


def test_pdfs_shown_in_the_page_are_saved_even_when_the_list_reloads_to_a_new_year(whole_run):
    # After a PDF shown in the page, the list reloads, back on the newest year, which is empty
    site = FakeBank(new_year=True)
    assert whole_run.start(site, "--account", INV, inline=True,
                           waits_out={"STEP_TIMEOUT_MS"}) == 0
    assert _saved(whole_run.data) == _files(INV)
    assert site.paths.count("/web/statements/inv1") == 5  # one load, then one per PDF


def test_a_page_that_moved_on_after_a_download_is_reopened(open_site):
    site = FakeBank()
    page = open_site(site)
    sign_in(page, SITE, CRED, FAST)
    account = SimpleNamespace(label=INV, statements_url=f"{HOST}/web/statements/inv1",
                              match="7983")
    assert statements_fetch.still_on_page(page, account) is True  # it was on the dashboard
    assert statements_fetch.still_on_page(page, account) is False  # now on the list


def test_every_saved_file_is_uploaded_after_sign_out(whole_run, tmp_path):
    site = FakeBank()
    assert whole_run.start(site) == 0
    sftp = whole_run.sftp
    assert sorted(sftp.files) == EVERY_FILE
    for name, body in sftp.files.items():
        assert body == (whole_run.data / "data" / "statements" / name).read_bytes()
    [(cfg, key, known_hosts)] = sftp.sessions  # one connection for every file
    assert (cfg.folder, key, known_hosts) == (SFTP_FOLDER, "made-up-sftp-key",
                                              tmp_path / "known_hosts")
    assert f"OK        upload: {INV} letter 1  (uploaded)" in _report(whole_run.data)


def test_a_second_run_uploads_only_what_it_saved(whole_run):
    assert whole_run.start(FakeBank()) == 0
    whole_run.sftp.files.clear()
    assert whole_run.start(FakeBank()) == 0
    # The older letters were already saved, so they weren't downloaded or uploaded again
    assert sorted(whole_run.sftp.files) == sorted(
        set(EVERY_FILE) - {FILES[INV][0], FILES[INV][1]})


def test_an_older_letter_is_saved_once_and_the_newest_ones_every_run(whole_run):
    assert whole_run.start(FakeBank()) == 0
    whole_run.server.fetches.clear()
    assert whole_run.start(FakeBank()) == 0
    fetched = whole_run.server.fetches
    assert "/chk1-notice-standard.pdf" in fetched  # in the newest group
    assert "/inv1-sep-multi-letter.pdf" not in fetched
    assert "/inv1-sep-single-letter.pdf" not in fetched
    assert f"UNCHANGED statement: {INV} letter 1  (already saved)" in _report(whole_run.data)
    assert _saved(whole_run.data) == EVERY_FILE


def test_a_new_year_with_no_statements_yet_looks_back_one_year(whole_run):
    # It waits out the newest year's statements, which never show
    assert whole_run.start(FakeBank(new_year=True), waits_out={"STEP_TIMEOUT_MS"}) == 0
    assert _saved(whole_run.data) == EVERY_FILE
    log = (_run_dir(whole_run.data) / "run.log").read_text(encoding="utf-8")
    assert "none in 2027 yet; viewing 2026" in log


def test_private_values_stay_out_of_the_run_folder(whole_run):
    # The suffixes are made-up values that can't appear in a date or time
    assert whole_run.start(FakeBank()) == 0
    written = _written(whole_run.data)
    for private in (SITE.login_url, "/web/statements/", "9871", "8972", "7983", "FakeCard",
                    NAME, "Disclosure", "Notice", USER, PASSWORD, SFTP_HOST, "made-up-sftp",
                    SFTP_FOLDER):
        assert private not in written
    assert CHK in written


def test_a_second_run_overwrites_the_first(whole_run, pdf_of):
    assert whole_run.start(FakeBank()) == 0
    target = _path(whole_run.data, FILES[CARD][0])
    newer = pdf_of(suffix="8972", closing="Oct 27, 2026", pad=7_000)
    assert whole_run.start(FakeBank(), files={"/card1-oct.pdf": newer}) == 0
    assert target.read_bytes() == newer


def test_verification_sends_a_push_and_the_run_continues_once_approved(whole_run):
    site = FakeBank(verify=True, approve=True)
    assert whole_run.start(site) == 0
    assert (site.pushes, site.app_sign_ins) == (1, 0)
    assert whole_run.notes[0] == {"title": "bank1-statements",
                                  "message": "Approve the sign-in on your phone"}
    assert _saved(whole_run.data) == EVERY_FILE


def test_a_verification_timeout_stops_everything_and_keeps_the_evidence(whole_run, pdf_of):
    target = _path(whole_run.data, FILES[CHK][0])
    target.parent.mkdir(parents=True)
    target.write_bytes(b"the good file from last month's run")
    site = FakeBank(verify=True)
    assert whole_run.start(site, timeouts=NO_APPROVAL) == 1
    assert target.read_bytes() == b"the good file from last month's run"
    assert _saved(whole_run.data) == [FILES[CHK][0]]
    assert not any(p.startswith("/web/statements/") for p in site.paths)
    assert whole_run.notes[-1] == {"title": "bank1-statements",
                                   "message": "FAIL: verification timed out"}
    report = _report(whole_run.data)
    assert "verification timed out" in report
    assert report.count("not attempted: login failed") == 3
    run_dir = _run_dir(whole_run.data)
    assert (run_dir / "fail_01.png").exists()
    assert "make sure it" in (run_dir / "fail_01_page.txt").read_text(encoding="utf-8")
    assert not (run_dir / "trace.zip").exists()  # never a trace near a sign-in


def test_a_wrong_password_fails_the_run_without_a_trace(whole_run):
    site = FakeBank(reject=True)
    assert whole_run.start(site, timeouts=REJECTED) == 1
    assert len(site.logins) == 1
    assert "did not accept" in _report(whole_run.data)
    assert whole_run.notes[-1]["message"] == "FAIL"
    assert not (_run_dir(whole_run.data) / "trace.zip").exists()


def test_a_missing_credential_fails_before_typing(whole_run, monkeypatch):
    monkeypatch.setattr(keyring, "get_credential", lambda name, user: None)
    site = FakeBank()
    assert whole_run.start(site) == 1
    assert "bank1/login" in _report(whole_run.data)
    assert site.logins == []


def test_an_expired_link_fails_only_that_account_and_says_so(whole_run):
    assert whole_run.start(FakeBank(expired={"card1"})) == 1
    report = _report(whole_run.data)
    assert "statements link no longer valid: landed on the dashboard" in report
    assert _saved(whole_run.data) == _files(CHK, INV)
    assert (_run_dir(whole_run.data) / "trace.zip").exists()


def test_a_page_for_another_account_is_never_downloaded(whole_run):
    # Its side menu lists every account, so only the heading counts
    site = FakeBank(show={"card1": "FakeSavings (...8972)", "chk1": "FakeCard (...8972)"})
    assert whole_run.start(site) == 1
    assert _report(whole_run.data).count("the page is for another account") == 2
    assert _saved(whole_run.data) == _files(INV)


def test_a_pdf_for_another_account_never_replaces_a_good_file(whole_run, pdf_of):
    assert whole_run.start(FakeBank()) == 0
    target = _path(whole_run.data, FILES[INV][3])  # the Single statement
    good = target.read_bytes()
    wrong = {"/inv1-oct-single.pdf": pdf_of(suffix="9999", closing="October 31, 2026")}
    assert whole_run.start(FakeBank(), files=wrong) == 1
    assert target.read_bytes() == good
    assert "check: StatementError: the PDF doesn't show this account's suffix" in _report(
        whole_run.data)
    assert (_run_dir(whole_run.data) / "downloads" / f"{INV}_1.pdf").exists()


def test_an_error_page_instead_of_a_pdf_fails_only_that_account(whole_run):
    assert whole_run.start(FakeBank(), files={"/card1-oct.pdf": b"<html>Try later</html>"}) == 1
    assert "download: PdfCaptureError" in _report(whole_run.data)
    assert _saved(whole_run.data) == _files(CHK, INV)


def test_a_download_menu_without_the_standard_pdf_fails_clearly(whole_run):
    assert whole_run.start(FakeBank(no_standard=True), waits_out={"STEP_TIMEOUT_MS"}) == 1
    assert "the download menu has no standard PDF choice" in _report(whole_run.data)
    assert _saved(whole_run.data) == _files(CARD, INV)
    assert "/chk1-oct-accessible.pdf" not in whole_run.server.fetches


def test_a_failed_sign_out_is_only_a_warning(whole_run):
    assert whole_run.start(FakeBank(sign_out_works=False), timeouts=NO_SIGN_OUT) == 0
    log = (_run_dir(whole_run.data) / "run.log").read_text(encoding="utf-8")
    assert "sign-out failed, which doesn't fail the run" in log
    assert whole_run.notes[-1]["message"] == "PASS"


def test_account_runs_only_that_one(whole_run):
    assert whole_run.start(FakeBank(), "--account", CARD) == 0
    assert _saved(whole_run.data) == _files(CARD)


def test_an_unknown_account_fails_without_opening_a_browser(whole_run):
    site = FakeBank()
    assert whole_run.start(site, "--account", "nope") == 1
    assert site.paths == []


def test_dump_saves_one_page_of_each_kind_and_downloads_nothing(whole_run):
    assert whole_run.start(FakeBank()) == 0  # a file already saved must be left alone
    before = _saved(whole_run.data)
    whole_run.server.fetches.clear()
    assert whole_run.start(FakeBank(), "--dump") == 0
    run_dir = _run_dir(whole_run.data)
    for name in ("site_login", "site_dashboard", f"{CHK}_statements", f"{CARD}_statements",
                 f"{INV}_statements"):
        assert (run_dir / f"dump_{name}_page.txt").exists()
        assert (run_dir / f"dump_{name}.png").exists()
    assert whole_run.server.fetches == []
    assert _saved(whole_run.data) == before
    report = _report(whole_run.data)
    assert "would save statement closing 2026-10-31 and 1 of 1 letter(s)" in report
    assert "would save single, multi closing 2026-10-31 and 0 of 2 letter(s)" in report
    assert PASSWORD not in _written(whole_run.data)


def test_dump_uploads_nothing(whole_run):
    assert whole_run.start(FakeBank(), "--dump") == 0
    assert whole_run.sftp.sessions == []


def test_dump_still_saves_a_page_it_cant_read(whole_run):
    assert whole_run.start(FakeBank(expired={"inv1"}), "--dump", "--account", INV) == 1
    assert (_run_dir(whole_run.data) / f"dump_{INV}_statements_page.txt").exists()


def test_capture_saves_snapshots_and_types_nothing(whole_run, monkeypatch):
    monkeypatch.setattr(capture_module, "CAPTURE_MINUTES", 0.05)
    monkeypatch.setattr(capture_module, "POLL_MS", 100)
    site = FakeBank()
    assert whole_run.start(site, "--capture") == 0
    run_dir = _run_dir(whole_run.data)
    assert (run_dir / "capture_001_page.txt").exists()
    assert site.logins == []
    assert not list(run_dir.glob("trace*"))


# ---------------------------------------------- bank1-activity

ACTIVITY_CONFIG = CONFIG.replace('suffix = "9871"\n', '''suffix = "9871"
activity_url = "https://bank.example.invalid/web/activity/chk1"
activity_start = "2026-07-01"
abbreviation = "CHK-A"
activity_sheet = { sheet = "recon", tab = "Made-up checking tab", start_cell = "A5" }
''').replace('match = "FakeCard (...8972)"\n', '''match = "FakeCard (...8972)"
activity_url = "https://bank.example.invalid/web/activity/card1"
activity_start = "2026-07-01"
abbreviation = "CARD-A"
''') + '''
[sheets.recon]
spreadsheet_id = "made-up-spreadsheet-id"
updated_tab = "Made-up dashboard"
updated_cell = "B2"
'''

CHECKING_CSV = """Details,Posting Date,Description,Amount,Type,Balance,Check or Slip #
DEBIT,11/10/2026,"EXAMPLE VENDOR, INC",-12.50,ACH_DEBIT,100.00,
CREDIT,07/02/2026,EXAMPLE DEPOSIT,500.00,ACH_CREDIT,112.50,
"""
CARD_CSV = """Transaction Date,Post Date,Description,Category,Type,Amount,Memo
11/09/2026,11/10/2026,EXAMPLE STORE,Shopping,Sale,-20.00,
"""
ACTIVITY_TODAY = dt.date(2026, 11, 11)


class ActivityBook:
    def __init__(self):
        self.writes = {}
        self.stamps = {}

    def open(self, spreadsheet_id, tab, masker):
        book = self

        class Tab:
            def replace_block(self, start_cell, rows, date_columns=None, trim=False,
                              width=None):
                book.writes[tab] = (spreadsheet_id, start_cell, rows, width)

            def write_cell(self, cell, value, pattern=None):
                book.stamps[tab] = (spreadsheet_id, cell, value, pattern)
        return Tab()


@pytest.fixture
def activity_run(whole_run, monkeypatch):
    (whole_run.data / "config.toml").write_text(ACTIVITY_CONFIG, encoding="utf-8")
    book = ActivityBook()

    def start(site, *args, waits_out=()):
        site.activity = {"chk1": CHECKING_CSV, "card1": CARD_CSV} | site.activity
        site.use(whole_run.server, {})

        def launch_edge(pw, profile):
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile), channel="msedge", headless=not HEADED,
                accept_downloads=True)
            ctx.route("**/*", site.handle)
            ctx.set_default_timeout(ROOMY_MS)
            # Page loads get longer: a just-started Edge is slow to load its first page
            # when other tests are starting theirs. No test expects a load to time out
            ctx.set_default_navigation_timeout(15_000)
            return ctx

        monkeypatch.setattr(session, "launch_edge", launch_edge)
        monkeypatch.setattr(login_module, "Timeouts", lambda: FAST)
        monkeypatch.setattr(activity_fetch, "POLL_MS", 100)
        for name, short in ACTIVITY_WAITS.items():
            monkeypatch.setattr(activity_fetch, name, short if name in waits_out else ROOMY_MS)
        return activity_module.main(
            list(args), notifier=lambda note, masker: whole_run.notes.append(note) or True,
            today=ACTIVITY_TODAY, open_ws=book.open)

    return SimpleNamespace(start=start, data=whole_run.data, notes=whole_run.notes, book=book)


ABBREVIATIONS = {CHK: ("CHK-A", "9871"), CARD: ("CARD-A", "8972")}


def _activity_files(data, label):
    abbreviation, suffix = ABBREVIATIONS[label]
    stamp = _run_dir(data).name.replace("_", "-")  # the run's start time
    return sorted(p.name for p in (data / "data" / "activity").glob(f"{abbreviation}_*")), (
        f"{abbreviation}_{suffix}_{stamp}_Activity.csv")


def _activity_text(data, label):
    names, expected = _activity_files(data, label)
    assert names == [expected]
    return (data / "data" / "activity" / expected).read_text(encoding="utf-8")


def test_an_activity_run_downloads_each_range_saves_it_and_writes_the_sheet(activity_run):
    site = FakeBank()
    assert activity_run.start(site) == 0
    assert site.activity_requests == [("chk1", "07/01/2026", "11/11/2026"),
                                      ("card1", "07/01/2026", "11/11/2026")]
    assert _activity_text(activity_run.data, CHK) == CHECKING_CSV
    assert _activity_text(activity_run.data, CARD) == CARD_CSV
    spreadsheet_id, cell, rows, width = activity_run.book.writes["Made-up checking tab"]
    assert (spreadsheet_id, cell, width) == ("made-up-spreadsheet-id", "A5", 7)
    assert [row[1] for row in rows] == [dt.date(2026, 7, 2), dt.date(2026, 11, 10)]
    assert list(activity_run.book.writes) == ["Made-up checking tab"]  # the card: no sheet
    spreadsheet_id, cell, value, pattern = activity_run.book.stamps["Made-up dashboard"]
    assert (spreadsheet_id, cell, pattern) == ("made-up-spreadsheet-id", "B2",
                                               "yyyy-mm-dd hh:mm:ss")
    assert f"{value:%Y%m%d_%H%M%S}" == _run_dir(activity_run.data).name
    assert site.logins == [{"username": USER, "password": PASSWORD}]
    assert site.signed_in is False
    assert activity_run.notes == [{"title": "bank1-activity", "message": "PASS"}]
    written = _written(activity_run.data)
    for private in ("made-up-spreadsheet-id", "Made-up checking tab", "Made-up dashboard",
                    "/web/activity/", "EXAMPLE"):
        assert private not in written


def test_a_stale_link_or_another_accounts_form_fails_only_that_account(activity_run):
    site = FakeBank(expired={"chk1"}, show={"card1": "FakeCard (...1111)"})
    assert activity_run.start(site) == 1
    report = _report(activity_run.data)
    assert "activity link no longer valid: landed on the dashboard" in report
    assert "activity link no longer valid: the form is for another account" in report
    assert site.activity_requests == [] and activity_run.book.writes == {}
    assert activity_run.book.stamps == {}  # its account failed, so its time stays
    assert not (activity_run.data / "data" / "activity").exists()
    assert activity_run.notes == [{"title": "bank1-activity", "message": "FAIL"}]


def test_a_changed_header_saves_nothing_and_writes_nothing(activity_run):
    site = FakeBank()
    site.activity = {"chk1": "Card," + CHECKING_CSV}
    assert activity_run.start(site, "--account", CHK) == 1
    assert "added Card" in _report(activity_run.data)
    assert not (activity_run.data / "data" / "activity").exists()
    assert activity_run.book.writes == {}


def test_a_file_type_other_than_csv_fails_before_download(activity_run):
    site = FakeBank()
    site.file_type = "Quicken Web Connect (QFX)"
    assert activity_run.start(site, "--account", CHK) == 1
    assert 'the File type shows "Quicken Web Connect (QFX)", not a CSV' in _report(
        activity_run.data)
    assert site.activity_requests == []
    assert not (activity_run.data / "data" / "activity").exists()


def test_activity_dump_fills_in_each_form_but_downloads_nothing(activity_run):
    site = FakeBank()
    assert activity_run.start(site, "--dump") == 0
    assert site.activity_requests == []
    run_dir = _run_dir(activity_run.data)
    for label in (CHK, CARD):
        assert (run_dir / f"dump_{label}_form_page.txt").exists()
        assert (run_dir / f"dump_{label}_activity_page.txt").exists()
    assert "form filled for 07/01/2026 to 11/11/2026" in _report(activity_run.data)


def test_download_only_keeps_the_file_in_the_run_folder(activity_run):
    site = FakeBank()
    assert activity_run.start(site, "--download-only") == 0
    assert len(site.activity_requests) == 2
    assert not (activity_run.data / "data" / "activity").exists()
    assert activity_run.book.writes == {}
    assert (_run_dir(activity_run.data) / "downloads" / f"{CHK}.csv").exists()
