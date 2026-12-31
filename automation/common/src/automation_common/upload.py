"""Upload the files a run saved to the SFTP folder in its config.

Call upload_stage once the browser has closed, so a slow server never holds a site's
session open. Each file is its own line in the report. One that doesn't upload fails on
that line, the others still go, and its local copy stays.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from automation_common.run import Run, Status
from automation_common.secrets import SecretMasker, get_secret
from automation_common.sftp import KEY_SECRET, Sftp, SftpFolder, known_hosts_path, open_folder

GetSecret = Callable[[str, SecretMasker], str | None]
OpenFolder = Callable[[Sftp, str, Path], AbstractContextManager[SftpFolder]]
Saved = list[tuple[str, Path]]  # each file to upload: its name in the report, and where it is


def _why(e: Exception) -> str:
    """One short line for the summary. The run masks private values when it's written."""
    first_line = (str(e).splitlines() or [""])[0][:200]
    return f"{type(e).__name__}: {first_line}"


def upload_stage(run: Run, sftp: Sftp | None, saved: Saved, get_key: GetSecret = get_secret,
                 open_dir: OpenFolder = open_folder) -> None:
    """One SFTP session to upload each saved file under its own name. Never raises."""
    if not saved:
        return

    def fail_rest(detail: str) -> None:
        for name, _ in saved[done:]:
            run.summary.record("upload", name, Status.FAILED, f"not uploaded: {detail}")

    done = 0
    if sftp is None:
        fail_rest("no [sftp] section in config.toml")
        return
    key = get_key(KEY_SECRET, run.masker)
    if key is None:
        fail_rest(f"no {KEY_SECRET} in Credential Manager")
        return
    try:
        with open_dir(sftp, key, known_hosts_path()) as folder:
            for name, path in saved:
                try:
                    folder.write(path.name, path.read_bytes())
                    run.summary.record("upload", name, Status.OK, "uploaded")
                except Exception as e:  # noqa: BLE001 - one file's failure must not stop the others
                    run.summary.record("upload", name, Status.FAILED, _why(e))
                done += 1
    except Exception as e:  # noqa: BLE001 - record and let the summary report it
        run.summary.record("upload", "sftp session", Status.FAILED, _why(e))
        fail_rest("SFTP session failed")
