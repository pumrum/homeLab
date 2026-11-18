"""The command line, which accounts a run works on, its uploads, and its final notification."""

from contextlib import contextmanager

import pytest

from automation_common.run import Run, Status
from bank1_portal import session
from bank1_portal.config import parse_config
from bank1_portal.login import LoginError, asks_to_verify, on_dashboard
from bank1_portal.main import chosen_accounts, final_event, parse_args, upload_stage


def _cfg(sftp=None):
    accounts = [
        {"label": label, "kind": kind, "suffix": f"987{n}",
         "statements_url": f"https://bank.example.invalid/statements/{label}"}
        for n, (label, kind) in enumerate([
            ("entity1_checking", "checking"), ("entity2_checking", "checking"),
            ("personal_card_1", "card"), ("personal_invest_1", "investment"),
            ("personal_card_2", "card")])
    ]
    doc = {"site": {"login_url": "https://bank.example.invalid/logon",
                    "name_in_files": "FakeBank"},
           "accounts": accounts}
    return parse_config(doc | ({"sftp": sftp} if sftp else {}))


@pytest.fixture
def run(tmp_path):
    with Run.start("test", tmp_path, notifier=lambda s, m: False) as r:
        yield r


def test_a_job_run_with_no_arguments_never_waits_for_a_person():
    args = parse_args([])
    assert not args.capture and not args.dump and args.account is None


def test_dump_and_capture_cannot_be_combined():
    with pytest.raises(SystemExit):
        parse_args(["--dump", "--capture"])


def test_a_normal_run_works_on_every_account_in_order(run):
    labels = [a.label for a in chosen_accounts(run, _cfg(), None, dump=False)]
    assert labels == ["entity1_checking", "entity2_checking", "personal_card_1",
                      "personal_invest_1", "personal_card_2"]


def test_dump_takes_the_first_account_of_each_kind(run):
    labels = [a.label for a in chosen_accounts(run, _cfg(), None, dump=True)]
    assert labels == ["entity1_checking", "personal_card_1", "personal_invest_1"]


def test_a_named_account_wins_even_for_dump(run):
    assert [a.label for a in chosen_accounts(run, _cfg(), "personal_card_2", dump=True)] == [
        "personal_card_2"]


def test_an_unknown_label_is_recorded_as_a_failure(run):
    assert chosen_accounts(run, _cfg(), "nope", dump=False) == ()
    assert run.summary.exit_code == 1


def test_the_final_event_names_the_verification_only_when_it_timed_out(run):
    run.summary.record("login", "site", Status.OK)
    assert final_event(run.summary) == "pass"
    run.summary.record("statement", "x", Status.FAILED, "verification timed out, but elsewhere")
    assert final_event(run.summary) == "fail"
    run.summary.record("login", "site", Status.FAILED,
                       "VerificationTimeout: verification timed out after 300 seconds")
    assert final_event(run.summary) == "mfa_failed"


def test_a_missing_credential_fails_before_the_page_is_touched(run):
    with pytest.raises(LoginError, match="bank1/login"):
        with session.signed_in_page(run, None, _cfg().site, get_cred=lambda name, masker: None):
            pass


def test_one_profile_per_machine(tmp_path):
    assert session.profile_dir(tmp_path) == tmp_path / "profiles" / "edge"


@pytest.mark.parametrize(("text", "asks"), [
    ("Let’s make sure it’s you", True),
    ("We don't recognize this device", True),
    ("Confirm your identity", True),
    ("Accounts Overview", False),
])
def test_the_verification_words(text, asks):
    assert asks_to_verify(text) is asks


def test_the_dashboard_is_known_by_its_address():
    assert on_dashboard("https://bank.example.invalid/web/auth/dashboard#/overview")
    assert not on_dashboard("https://bank.example.invalid/logon")


# ---------------------------------------------- uploads


class FakeFolder:
    def __init__(self, fail=()):
        self.files = {}
        self.fail = set(fail)

    def write(self, file_name, data):
        if file_name in self.fail:
            raise OSError("Permission denied")
        self.files[file_name] = data


def _opener(folder, error=None):
    @contextmanager
    def open_dir(cfg, key, known_hosts):
        if error:
            raise error
        yield folder
    return open_dir


def _saved(tmp_path, *names):
    saved = []
    for name in names:
        path = tmp_path / f"2026-10-31_FakeBank_{name}.pdf"
        path.write_bytes(b"%PDF " + name.encode())
        saved.append((f"label {name}", path))
    return saved


def _uploads(tmp_path, cfg, saved, get_key=lambda n, m: "made-up-key", open_dir=None):
    with Run.start("test", tmp_path / "data", notifier=lambda s, m: False) as run:
        upload_stage(run, cfg, saved, get_key, open_dir or _opener(FakeFolder()))
    return run, {(i.item, i.status, i.detail) for i in run.summary.items}


SFTP = {"host": "sftp.example.invalid", "user": "made-up", "folder": "/bank1"}


def test_each_saved_file_uploads_under_its_own_name(tmp_path):
    folder = FakeFolder()
    saved = _saved(tmp_path, "1111", "2222")
    run, items = _uploads(tmp_path, _cfg(sftp=SFTP), saved, open_dir=_opener(folder))
    assert folder.files == {"2026-10-31_FakeBank_1111.pdf": b"%PDF 1111",
                            "2026-10-31_FakeBank_2222.pdf": b"%PDF 2222"}
    assert items == {("label 1111", Status.OK, "uploaded"), ("label 2222", Status.OK, "uploaded")}
    assert run.exit_code == 0


def test_a_failed_upload_fails_only_that_file_and_keeps_the_local_copy(tmp_path):
    folder = FakeFolder(fail={"2026-10-31_FakeBank_1111.pdf"})
    saved = _saved(tmp_path, "1111", "2222")
    run, items = _uploads(tmp_path, _cfg(sftp=SFTP), saved, open_dir=_opener(folder))
    assert ("label 1111", Status.FAILED, "OSError: Permission denied") in items
    assert ("label 2222", Status.OK, "uploaded") in items
    assert saved[0][1].exists()
    assert run.exit_code == 1


def test_a_failed_session_fails_every_file(tmp_path):
    saved = _saved(tmp_path, "1111", "2222")
    run, items = _uploads(tmp_path, _cfg(sftp=SFTP), saved,
                          open_dir=_opener(None, OSError("Connection refused")))
    assert ("sftp session", Status.FAILED, "OSError: Connection refused") in items
    assert ("label 1111", Status.FAILED, "not uploaded: SFTP session failed") in items
    assert ("label 2222", Status.FAILED, "not uploaded: SFTP session failed") in items


def test_no_key_or_no_sftp_section_fails_every_file_without_connecting(tmp_path):
    def must_not_connect(cfg, key, known_hosts):
        raise AssertionError("connected")

    saved = _saved(tmp_path, "1111")
    _, items = _uploads(tmp_path, _cfg(sftp=SFTP), saved, get_key=lambda n, m: None,
                        open_dir=must_not_connect)
    assert items == {("label 1111", Status.FAILED,
                      "not uploaded: no automation/sftp-key in Credential Manager")}
    _, items = _uploads(tmp_path, _cfg(), saved, open_dir=must_not_connect)
    assert items == {("label 1111", Status.FAILED,
                      "not uploaded: no [sftp] section in config.toml")}


def test_nothing_saved_means_no_connection(tmp_path):
    def must_not_connect(cfg, key, known_hosts):
        raise AssertionError("connected")

    run, items = _uploads(tmp_path, _cfg(sftp=SFTP), [], open_dir=must_not_connect)
    assert items == set()
