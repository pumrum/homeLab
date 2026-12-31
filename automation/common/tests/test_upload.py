"""Uploading what a run saved: a fake SFTP folder and made-up files only."""

from contextlib import contextmanager

from automation_common.run import Run, Status
from automation_common.sftp import Sftp
from automation_common.upload import upload_stage

SFTP = Sftp("sftp.example.invalid", 22, "made-up", "/made-up-uploads")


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


def _must_not_connect(cfg, key, known_hosts):
    raise AssertionError("connected")


def _saved(tmp_path, *names):
    saved = []
    for name in names:
        path = tmp_path / f"2026-10-31_{name}.pdf"
        path.write_bytes(b"%PDF " + name.encode())
        saved.append((f"label {name}", path))
    return saved


def _uploads(tmp_path, sftp, saved, get_key=lambda n, m: "made-up-key", open_dir=None):
    with Run.start("test", tmp_path / "data", notifier=lambda s, m: False) as run:
        upload_stage(run, sftp, saved, get_key, open_dir or _opener(FakeFolder()))
    return run, {(i.item, i.status, i.detail) for i in run.summary.items}


def test_each_saved_file_uploads_under_its_own_name(tmp_path):
    folder = FakeFolder()
    saved = _saved(tmp_path, "1111", "2222")
    run, items = _uploads(tmp_path, SFTP, saved, open_dir=_opener(folder))
    assert folder.files == {"2026-10-31_1111.pdf": b"%PDF 1111",
                            "2026-10-31_2222.pdf": b"%PDF 2222"}
    assert items == {("label 1111", Status.OK, "uploaded"), ("label 2222", Status.OK, "uploaded")}
    assert run.exit_code == 0


def test_every_file_goes_over_one_connection_with_the_shared_key(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOMATION_DATA_ROOT", str(tmp_path))
    asked, sessions = [], []

    @contextmanager
    def open_dir(cfg, key, known_hosts):
        sessions.append((cfg, key, known_hosts))
        yield FakeFolder()

    _uploads(tmp_path, SFTP, _saved(tmp_path, "1111", "2222"),
             get_key=lambda name, masker: asked.append(name) or "made-up-key", open_dir=open_dir)
    assert asked == ["automation/sftp-key"]
    assert sessions == [(SFTP, "made-up-key", tmp_path / "known_hosts")]


def test_a_failed_upload_fails_only_that_file_and_keeps_the_local_copy(tmp_path):
    folder = FakeFolder(fail={"2026-10-31_1111.pdf"})
    saved = _saved(tmp_path, "1111", "2222")
    run, items = _uploads(tmp_path, SFTP, saved, open_dir=_opener(folder))
    assert ("label 1111", Status.FAILED, "OSError: Permission denied") in items
    assert ("label 2222", Status.OK, "uploaded") in items
    assert saved[0][1].exists()
    assert run.exit_code == 1


def test_a_failed_session_fails_every_file(tmp_path):
    _, items = _uploads(tmp_path, SFTP, _saved(tmp_path, "1111", "2222"),
                        open_dir=_opener(None, OSError("Connection refused")))
    assert ("sftp session", Status.FAILED, "OSError: Connection refused") in items
    assert ("label 1111", Status.FAILED, "not uploaded: SFTP session failed") in items
    assert ("label 2222", Status.FAILED, "not uploaded: SFTP session failed") in items


def test_no_key_or_no_sftp_section_fails_every_file_without_connecting(tmp_path):
    saved = _saved(tmp_path, "1111")
    _, items = _uploads(tmp_path, SFTP, saved, get_key=lambda n, m: None,
                        open_dir=_must_not_connect)
    assert items == {("label 1111", Status.FAILED,
                      "not uploaded: no automation/sftp-key in Credential Manager")}
    _, items = _uploads(tmp_path, None, saved, open_dir=_must_not_connect)
    assert items == {("label 1111", Status.FAILED,
                      "not uploaded: no [sftp] section in config.toml")}


def test_nothing_saved_means_no_connection(tmp_path):
    _, items = _uploads(tmp_path, SFTP, [], open_dir=_must_not_connect)
    assert items == set()
