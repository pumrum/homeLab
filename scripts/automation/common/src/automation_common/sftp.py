"""SFTP sessions: read and write files in one folder, signing in with a key held in memory.

Every automation that uses the SFTP server shares one login, one private key, and one host
key file:

    automation/sftp-key       the private key, in Credential Manager; it never touches disk
    <data root>\\known_hosts   the server's host key, recorded once per machine

The server's host key must already be in that file. An unknown or changed host key is
refused, never accepted automatically. A file is written under a temporary name and then
renamed over the real one, so a half-written file never sits under the real name.
"""

import io
import logging
import posixpath
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import paramiko

from automation_common.config import ConfigError, data_root, reject_unknown_keys, require_str

log = logging.getLogger(__name__)

KEY_SECRET = "automation/sftp-key"
CONNECT_TIMEOUT_SECONDS = 20  # each of: network connection, server greeting, sign-in
OPERATION_TIMEOUT_SECONDS = 60  # each wait on the server once connected
DEFAULT_PORT = 22
_PLACEHOLDERS = ("...", "<", ">")


class SftpError(Exception):
    """The connection can't be set up, or a file didn't arrive. The message says why."""


@dataclass(frozen=True)
class Sftp:
    """The [sftp] section of a process's config."""

    host: str
    port: int
    user: str
    folder: str  # absolute, as the SFTP login sees it, after any chroot


class SftpFolder(Protocol):
    """What a run needs from the server's folder (tests use a fake)."""

    def read(self, file_name: str) -> bytes: ...

    def write(self, file_name: str, data: bytes) -> None: ...


def known_hosts_path(env: Mapping[str, str] | None = None) -> Path:
    """The one host key file every SFTP job on this machine uses."""
    return data_root(env) / "known_hosts"


def _text(table: Mapping[str, Any], key: str, where: str) -> str:
    value = require_str(table, key, where)
    if any(p in value for p in _PLACEHOLDERS):
        raise ConfigError(f"{where}: still has placeholder values from config.example.toml")
    return value


def parse_sftp(table: Any, where: str = "[sftp]") -> Sftp:
    """Validate an [sftp] section: host, an optional port, user, and folder."""
    if not isinstance(table, dict):
        raise ConfigError(f"a {where} section is required")
    reject_unknown_keys(table, {"host", "port", "user", "folder"}, where)
    port = table.get("port", DEFAULT_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError(f'{where}: "port" must be a number from 1 to 65535')
    folder = _text(table, "folder", where)
    if not folder.startswith("/"):
        raise ConfigError(f'{where}: "folder" must start with / (as the SFTP login sees it)')
    return Sftp(_text(table, "host", where), port, _text(table, "user", where), folder)


class _Folder:
    def __init__(self, sftp: paramiko.SFTPClient, folder: str) -> None:
        self._sftp = sftp
        self._folder = folder

    def read(self, file_name: str) -> bytes:
        with self._sftp.open(posixpath.join(self._folder, file_name), "rb") as f:
            return f.read()

    def write(self, file_name: str, data: bytes) -> None:
        final = posixpath.join(self._folder, file_name)
        part = posixpath.join(self._folder, f".{file_name}.part")
        with self._sftp.open(part, "wb") as f:
            f.write(data)
        try:
            self._sftp.posix_rename(part, final)  # replaces any file already there
        except OSError:
            # A server without the posix-rename extension can't rename over a file
            try:
                self._sftp.remove(final)
            except OSError:
                pass  # there was no earlier copy
            self._sftp.rename(part, final)
        size = self._sftp.stat(final).st_size
        if size != len(data):
            raise SftpError(f"the server has {size} bytes of {len(data)} after the upload")


def load_private_key(text: str) -> paramiko.PKey:
    """Parse a private key from text. Errors never include any of the key."""
    for key_class in paramiko.key_classes:
        try:
            return key_class.from_private_key(io.StringIO(text))
        except paramiko.PasswordRequiredException:
            raise SftpError(
                "the stored SSH key has a passphrase; jobs run unattended, "
                "so it needs a key without one"
            ) from None
        except (paramiko.SSHException, ValueError, TypeError, IndexError):
            continue  # not this type of key: try the next one
    raise SftpError("the stored SSH key can't be read as a private key")


@contextmanager
def open_folder(cfg: Sftp, key_text: str, known_hosts: Path) -> Iterator[SftpFolder]:
    """Connect, yield the config's folder, and always disconnect."""
    if not known_hosts.is_file():
        raise SftpError(f"no trusted host key: {known_hosts} doesn't exist; see the README")
    key = load_private_key(key_text)
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    client = paramiko.SSHClient()
    try:
        client.load_host_keys(str(known_hosts))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        client.connect(
            cfg.host,
            port=cfg.port,
            username=cfg.user,
            pkey=key,
            allow_agent=False,
            look_for_keys=False,
            timeout=CONNECT_TIMEOUT_SECONDS,
            banner_timeout=CONNECT_TIMEOUT_SECONDS,
            auth_timeout=CONNECT_TIMEOUT_SECONDS,
            channel_timeout=CONNECT_TIMEOUT_SECONDS,
        )
        sftp = client.open_sftp()
        try:
            sftp.get_channel().settimeout(OPERATION_TIMEOUT_SECONDS)
            yield _Folder(sftp, cfg.folder)
        finally:
            sftp.close()
    finally:
        client.close()
