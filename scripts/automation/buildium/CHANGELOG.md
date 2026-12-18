# Changelog: buildium-portal

Versions follow [Semantic Versioning](https://semver.org/). The robot runs
`main`; release tags are on hold.

## Unreleased

- When the site's bot check (reCAPTCHA) stops a sign-in, the final notification now says
  `FAIL: reCAPTCHA` instead of `FAIL`. `[notifications.bot_check_failed]` changes its words.
- After an entity signs out, the next one signs in on the sign-in form the site landed on,
  instead of loading the sign-in address again, which made sign-ins fail. A page without a
  usable form still loads the address. This covers every command in this package.
- Sign in through the site's authenticator-code page. The code is made from each entity's key in
  Credential Manager as `buildium/<key>/totp`, typed once, and never retried, so the run stays
  unattended. It checks `Remember my device`. With no key stored, the run stops with
  `FAIL: MFA setup needed`. This covers every command in this package. Tested on the real site.
- When the site asks to set up two-factor authentication after the password, the run now stops
  at once without clicking anything or sending the MFA push, and the final notification says
  `FAIL: MFA setup needed`. `[notifications.mfa_setup_needed]` changes its words. This covers
  every command in this package.
- Add `buildium-gl`: for each entity it signs in, exports the general ledger as CSV for each
  accounting method, and cleans it. Once every entity has worked, it replaces the master tab in a
  Google Sheet. Writing an entity's Cash view to its own tab is off unless that entity's
  `gl_write_tab` is `true`, because the sheet now builds those rows from the master. The first
  failure stops the run and writes nothing. A run that writes opens each tab it will write
  before signing in, so a wrong or deleted spreadsheet fails in seconds. `--dump` also saves the page structure and a masked profile of each export, and `--dump` and
  `--entity` never write. It needs a new `[gl]` section in `config.toml`, and `gl_` values in
  each `[[entities]]` block.
- Fix sign-out failing when the Account button's tooltip covers `Sign out`. It now moves the
  mouse off the button and escalates the click, which also covers `buildium-statements`.
- Fix every sign-in failing with `no Account menu` since the site moved its sign-in form to a
  separate sign-in server. The app address it passes through on the way looked like a session
  left open. The app now counts only once its Account menu shows, and the new form's fields and
  `Sign in` button are found first. This covers every command in this package.
- `buildium-gl` can write the run's start time to a dashboard cell once the master is written,
  shown like `2026-11-13 12:43:40`. It's the time in the run folder's name. Set it with the
  optional `dashboard_tab` and `master_updated_cell` in `[gl]`.
- Add `buildium-gl --interactive`, for runs watched on screen: when the site's bot check stops a
  sign-in, the run waits up to 10 minutes for you to sign in by hand as the entity it names, then
  carries on. Without it, a bot check fails the run as before.
- `buildium-gl` now also saves every export to `data\ledgers\<abbreviation>_<method>.csv`,
  replacing the last run's files, whenever it writes the sheet. Empty exports replace nothing,
  and each saved file must read back the same as the export. The run folder keeps its own copy,
  now also named by abbreviation instead of key.
- A sign-in the site refuses now fails as soon as the sign-in server shows its error. A refusal
  by its reCAPTCHA says so, instead of `the site did not accept the email and password`.
- `[statements]` is now only required by `buildium-statements`.
- The MFA push now names the entity's abbreviation instead of its key.
- The push notifications' words can now be set in `config.toml`, as optional
  `[notifications.<event>]` blocks with `{variables}`.

## 0.1.0 (unreleased)

- First version. A shared sign-in signs out any session still open, enters the email and
  password once, and waits 5 minutes for an emailed MFA link, sending a push when one is
  needed. A visible CAPTCHA fails the entity. A rejected password is never sent again.
- All entities share one browser profile and sign in one at a time. A failed sign-out stops
  the rest of the run, because it can't tell who is still signed in.
- `buildium-statements` opens the rental owner ledger, chooses the last period from the
  Statement menu, and saves the PDF with `capture_pdf` as
  `<period end>_<system>_Ledger_<abbreviation>.pdf`.
- A statement is only saved if its header names this entity and the previous calendar month.
  A run replaces any file already there.
- Every failure saves a screenshot and page outline to the run folder.
- `--dump` saves page structure and reports the names, saving nothing under `data`.
- `--capture` saves page structure while a person signs in and clicks around.
- `--entity` runs one entity, for testing.
- Tested on the real site, including an unattended run on the robot that completed MFA. MFA
  timing out and a failed sign-out haven't been tested there.
