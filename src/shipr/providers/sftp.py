"""SFTP provider (paramiko).

Settings: host, port=22, username, password | key_file [+ passphrase] (neither: ssh-agent),
timeout=15, retries=3, known_hosts (extra file, optional), host_key (pinned fingerprint(s)),
parallel=4 (channels for reading files to hash them when the server has no shell).
Host keys are always verified. A pinned `host_key` is the trust anchor and wins over
known_hosts. Otherwise an unknown host is only accepted with `trust_new_host` *and* an explicit
confirmation of its fingerprint (a terminal prompt), then saved to shipr's own known_hosts.
"""

from __future__ import annotations

import codecs
import hashlib
import logging
import os
import posixpath
import re
import shlex
import socket
import stat as statmod
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

import paramiko
from paramiko.sftp import CMD_HANDLE, CMD_OPEN, SFTP_FLAG_CREATE, SFTP_FLAG_EXCL, SFTP_FLAG_WRITE
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator

from ..errors import (
    AmbiguousOperation,
    CommandTimeout,
    ConnectionLost,
    ExecNotSupported,
    ProviderError,
    UnsafePath,
)
from ..paths import app_dir
from .base import Provider, RemoteStat, park_name, tmp_name

# paramiko's transport thread logs its own tracebacks (a slow or missing SSH banner, say). With no
# logging configured, Python would print them to the terminal; shipr reports the error itself.
logging.getLogger("paramiko").addHandler(logging.NullHandler())

T = TypeVar("T")
TRANSIENT = (paramiko.SSHException, EOFError, socket.timeout, ConnectionError)
SHA256_BATCH = 200
SHA256_TIMEOUT = 300  # seconds per batch; on timeout those files are hashed by downloading
PROBE_COMMAND = "echo shipr-ok"
# what servers that refuse shell commands answer: OpenSSH's `ForceCommand internal-sftp`
# (verified against the atmoz/sftp image) and a nologin shell
REFUSALS = ("this service allows sftp connections only", "this account is currently not available")


class SFTPSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    host: str
    port: int = Field(22, ge=1, le=65535)
    username: str
    password: SecretStr | None = None  # SecretStr: never shown by repr() or tracebacks
    key_file: str | None = None
    passphrase: SecretStr | None = None
    timeout: float = Field(15, gt=0)
    retries: int = Field(3, ge=0)
    # SFTP channels used at once to read files when the server can't hash them itself
    parallel: int = Field(4, ge=1, le=16)
    known_hosts: str | None = None
    # pinned server key fingerprint(s), as `ssh-keygen -lf` prints them; a list while rotating
    host_key: list[str] | None = None

    @field_validator("host_key", mode="before")
    @classmethod
    def _pins(cls, v: object) -> object:
        pins = [v] if isinstance(v, str) else v
        if pins is not None and not (isinstance(pins, list) and pins and all(
                isinstance(p, str) and _PIN.fullmatch(p) for p in pins)):
            raise ValueError("must be a fingerprint like SHA256:<43 base64 characters> (as "
                             "printed by `ssh-keygen -lf <host key>.pub`), or a list of them")
        return pins


_PIN = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")


def describe_key(key: paramiko.PKey) -> str:
    """`ssh-ed25519 SHA256:...`: the form `ssh-keygen -lf` prints, to compare by eye."""
    return f"{key.get_name()} {key.fingerprint}"  # paramiko's fingerprint includes "SHA256:"


class _HostKeyPolicy(paramiko.MissingHostKeyPolicy):
    """Decides about a host key that isn't in any known_hosts file.

    A pin (`host_key`) decides alone. Without one, the key is trusted only when `trust` was
    requested (--trust) *and* `confirm` (a terminal prompt showing the fingerprint) says yes;
    it is then saved. Refusals are ProviderErrors, so the connect loop doesn't retry them.
    """

    def __init__(self, store: Path, pins: Sequence[str], trust: bool,
                 confirm: Callable[[str, str], bool] | None):
        self.store, self.pins, self.trust, self.confirm = store, list(pins), trust, confirm

    def missing_host_key(self, client, hostname, key):
        shown = describe_key(key)
        if self.pins:
            if key.fingerprint not in self.pins:
                raise _pin_mismatch(hostname, key, self.pins)
            client.get_host_keys().add(hostname, key.get_name(), key)  # in memory only
            return
        pin_hint = (f"After verifying it with your server provider, pin it in shipr.yml with "
                    f"`host_key: {key.fingerprint}` (best for CI)")
        if not self.trust:
            raise ProviderError(f"{hostname} is not a known host (it presented {shown}). "
                                f"{pin_hint}, or run `shipr test -e <env> --trust` in a "
                                "terminal to confirm and remember it.")
        if self.confirm is None or not self.confirm(hostname, shown):
            raise ProviderError(f"{hostname}'s host key ({shown}) was not confirmed, so it is "
                                f"not trusted. {pin_hint}; `--trust` asks for confirmation in "
                                "a terminal and never trusts a key on its own.")
        client.get_host_keys().add(hostname, key.get_name(), key)
        _remember(self.store, f"{hostname} {key.get_name()} {key.get_base64()}\n")


def _pin_mismatch(hostname: str, key: paramiko.PKey, pins: Sequence[str]) -> ProviderError:
    return ProviderError(
        f"HOST KEY MISMATCH for {hostname}: the server presented {describe_key(key)}, but "
        f"shipr.yml pins {', '.join(pins)}. This can mean a man-in-the-middle attack. If the "
        "server's key was rotated, verify the new fingerprint and update `host_key`.")


def _remember(store: Path, line: str) -> None:
    """Append one known_hosts line in a single O_APPEND write (no interleaving with another
    shipr process on POSIX), skipping lines already present."""
    store.parent.mkdir(parents=True, exist_ok=True)
    existing = store.read_text(encoding="utf-8") if store.is_file() else ""
    if line.strip() in existing.splitlines():
        return
    if existing and not existing.endswith("\n"):  # hand-edited: don't glue onto its last line
        line = "\n" + line
    fd = os.open(store, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if hasattr(os, "fchmod"):  # a file others can write could add keys shipr then trusts
            os.fchmod(fd, 0o600)
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def _remote_stat(a: paramiko.SFTPAttributes) -> RemoteStat:
    return RemoteStat(a.st_size or 0, int(a.st_mtime or 0),
                      statmod.S_IMODE(a.st_mode) if a.st_mode else None)


def _kind(a: paramiko.SFTPAttributes) -> str:
    mode = a.st_mode or 0
    if statmod.S_ISLNK(mode):
        return "symlink"
    if statmod.S_ISDIR(mode):
        return "dir"
    return "file" if statmod.S_ISREG(mode) else "special"


def _attrs(sftp: paramiko.SFTPClient, path: str) -> paramiko.SFTPAttributes | None:
    """stat() that returns None for a missing path (follows symlinks: only used at or above a
    configured root)."""
    try:
        return sftp.stat(path)
    except FileNotFoundError:
        return None


@contextmanager
def _close_after(chan: paramiko.Channel, seconds: float) -> Iterator[None]:
    """paramiko waits forever for the server's answer to a channel request (start SFTP, run a
    command). Closing the channel after `seconds` ends that wait with an SSHException."""
    timer = threading.Timer(seconds, chan.close)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


class _Expired(Exception):
    """The deadline passed before the channel's output ended."""


def _recv_all(chan: paramiko.Channel, deadline: float | None) -> Iterator[bytes]:
    """The channel's data until its end, or _Expired once `deadline` (None: no limit) passes."""
    while True:
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 0:
            raise _Expired
        chan.settimeout(1.0 if left is None else min(1.0, left))
        try:
            data = chan.recv(65536)
        except TimeoutError:
            continue
        if not data:
            return
        yield data


def _read_lines(chan: paramiko.Channel, deadline: float | None,
                on_output: Callable[[str], None] | None) -> str | None:
    """Read a channel to its end until `deadline` (None: no limit). With `on_output`, each
    line goes there as it arrives and "" is returned; without, the output is returned exactly
    as sent. None if the deadline passed first."""
    decode = codecs.getincrementaldecoder("utf-8")("replace").decode
    kept: list[str] = []
    pending = ""
    try:
        for data in _recv_all(chan, deadline):
            text = decode(data)
            if not on_output:
                kept.append(text)
                continue
            *lines, pending = (pending + text).split("\n")
            for line in lines:
                on_output(line.rstrip("\r"))
    except _Expired:
        return None
    rest = pending + decode(b"", True)
    if not on_output:
        return "".join(kept) + rest
    if rest:
        on_output(rest.rstrip("\r"))
    return ""


def _rename_state(src: str, dst: str, here: str | bool | None,
                  there: str | bool | None) -> str:
    """Why a move whose reply was lost can't be judged, from what exists at each end."""
    if here and there:
        return f"both {src} and {dst} exist"
    if not here and not there:
        return f"neither {src} nor {dst} exists"
    return f"{src if here else dst} is not a regular file"


def _sort_listing(entries: list[paramiko.SFTPAttributes], d: str, rel: str,
                  out: dict[str, RemoteStat], skip: str | None,
                  descend: Callable[[str], bool] | None) -> list[tuple[str, str]]:
    """Put the files (and symlinks, special files) of one listing into `out`; return the
    folders to list next. READDIR attrs are lstat attrs: a symlink is reported as one."""
    folders = []
    for a in entries:
        path = posixpath.join(d, a.filename)
        kind = _kind(a)
        if kind == "dir":
            if path != skip and (descend is None or descend(rel + a.filename)):
                folders.append((path, f"{rel}{a.filename}/"))
        elif kind == "file":
            out[rel + a.filename] = _remote_stat(a)
        else:
            out[rel + a.filename] = RemoteStat(a.st_size or 0, int(a.st_mtime or 0), kind=kind)
    return folders


_SHA256_LINE = re.compile(r"([0-9a-f]{64}) [ *](.*)")


def _sha256_line(line: str, path: str) -> str | None:
    """The digest from one `sha256sum` output line, only if it is for exactly `path`."""
    m = _SHA256_LINE.fullmatch(line)
    return m.group(1) if m and m.group(2) == path else None


class SFTPProvider(Provider):
    name = "sftp"

    def __init__(self, settings: dict[str, Any], trust_new_host: bool = False):
        super().__init__(settings, trust_new_host)
        self.cfg = self._parse(settings)
        self.client: paramiko.SSHClient | None = None
        self._sftp: paramiko.SFTPClient | None = None
        self._exec_ok: bool | None = None
        self.host_fingerprint = ""
        self._reconnected = False  # set by _retry: an earlier attempt of this op may have run
        self._exec_problem: str | None = None  # why the shell probe gave no clear answer
        self._default_modes: dict[str, int] = {}  # directory -> mode of a new file there

    @staticmethod
    def _parse(settings: dict[str, Any]) -> SFTPSettings:
        try:
            return SFTPSettings.model_validate(settings)
        except ValidationError as e:  # hide_input_in_errors: names settings, never values
            raise ProviderError(f"invalid sftp settings:\n{e}") from None

    @classmethod
    def validate_settings(cls, settings: dict[str, Any]) -> None:
        cls._parse(settings)

    # connection ------------------------------------------------------------
    def connect(self) -> None:
        last: Exception | None = None
        for attempt in range(self.cfg.retries + 1):
            try:
                self._connect_once()
                return
            except paramiko.AuthenticationException:
                raise ProviderError(f"authentication failed for {self.describe()}") from None
            except paramiko.BadHostKeyException as e:
                raise ProviderError(
                    f"HOST KEY MISMATCH for {e.hostname}: the server's key changed. This can mean "
                    "a man-in-the-middle attack. Verify it, then fix your known_hosts.") from None
            except paramiko.SSHException as e:
                last = e
            except (OSError, EOFError) as e:
                last = e
            if attempt < self.cfg.retries:
                self._backoff(attempt)
        why = str(last) or type(last).__name__
        if why == "No existing session":  # paramiko's words for a handshake that never finished
            why = f"the server did not complete the SSH handshake within {self.cfg.timeout:g}s"
        raise ProviderError(f"could not connect to {self.describe()}: {why}")

    def _connect_once(self) -> None:
        self.close()
        client = paramiko.SSHClient()
        own = app_dir() / "known_hosts"
        if not self.cfg.host_key:  # a pin is the only trust anchor: a stale entry can't veto it
            client.load_system_host_keys()
            extra = Path(self.cfg.known_hosts).expanduser() if self.cfg.known_hosts else None
            for f in (own, extra):
                if f and f.is_file():
                    client.load_host_keys(str(f))
        client.set_missing_host_key_policy(_HostKeyPolicy(
            own, self.cfg.host_key or [], self.trust_new_host, self.confirm_host_key))
        secret = lambda s: s.get_secret_value() if s else None  # noqa: E731
        try:
            client.connect(
                self.cfg.host, port=self.cfg.port, username=self.cfg.username,
                password=secret(self.cfg.password),
                key_filename=str(Path(self.cfg.key_file).expanduser())
                if self.cfg.key_file else None,
                passphrase=secret(self.cfg.passphrase), timeout=self.cfg.timeout,
                banner_timeout=self.cfg.timeout, auth_timeout=self.cfg.timeout,
                allow_agent=not secret(self.cfg.password), look_for_keys=False,
            )
            key = client.get_transport().get_remote_server_key()
            self._check_pin(key)  # a pin wins even when known_hosts accepted the key
            sftp = self._open_sftp(client)
        except BaseException:
            client.close()
            raise
        self.host_fingerprint = describe_key(key)
        self.client, self._sftp = client, sftp

    def _open_sftp(self, client: paramiko.SSHClient) -> paramiko.SFTPClient:
        """client.open_sftp(), but a server that never answers fails after `timeout` instead of
        hanging: on opening the channel, starting the subsystem, or the SFTP handshake."""
        limit, start = self.cfg.timeout, time.monotonic()
        try:
            chan = client.get_transport().open_session(timeout=limit)
            chan.settimeout(limit)
            with _close_after(chan, limit):
                chan.invoke_subsystem("sftp")
                sftp = paramiko.SFTPClient(chan)
        except (paramiko.SSHException, OSError, EOFError) as e:
            why = (f"no answer within {limit:g}s" if time.monotonic() - start >= limit
                   else str(e) or type(e).__name__)
            raise paramiko.SSHException(
                f"SSH login worked, but no SFTP session could be started ({why}). Check that "
                "SFTP is enabled and working on the server") from e
        chan.settimeout(max(limit, 30))  # per request from here on
        return sftp

    def _check_pin(self, key: paramiko.PKey) -> None:
        if self.cfg.host_key and key.fingerprint not in self.cfg.host_key:
            raise _pin_mismatch(self.cfg.host, key, self.cfg.host_key)

    def close(self) -> None:
        if self.client:
            self.client.close()
        self.client = self._sftp = None

    def _alive(self) -> bool:
        t = self.client.get_transport() if self.client else None
        return bool(t and t.is_active())

    @staticmethod
    def _backoff(attempt: int) -> None:
        time.sleep(min(2 ** attempt, 10))

    def _retry(self, op: Callable[[paramiko.SFTPClient], T]) -> T:
        """Run `op(sftp)`; if the connection drops, reconnect and run it again.

        `op` receives the *current* client on each attempt, so nothing keeps a handle to a
        dead connection across a reconnect. A dropped connection can hide a request the server
        already carried out (only its reply was lost), so `self._reconnected` tells an op that
        an earlier attempt may have happened: reads, uploads and directory creation simply run
        again; rename and delete check what the server holds before acting (see below).
        """
        for attempt in range(self.cfg.retries + 1):
            self._reconnected = attempt > 0
            try:
                if self._sftp is None:
                    raise ConnectionError("not connected")
                return op(self._sftp)
            except (*TRANSIENT, OSError) as e:
                # A dead transport surfaces as plain OSError("Socket is closed"); real SFTP
                # errors (permission denied, no such file) leave the transport alive.
                if not isinstance(e, TRANSIENT) and self._alive():
                    raise
                if attempt == self.cfg.retries:
                    raise ConnectionLost(f"connection to {self.describe()} lost: {e}") from e
                self._backoff(attempt)
                try:
                    self._connect_once()
                except (*TRANSIENT, OSError):
                    pass  # the next attempt fails fast and counts against retries
        raise AssertionError("unreachable")

    # confinement primitives (checks live in Provider) ---------------------------
    # SFTP is path-based: there is no O_NOFOLLOW or openat, so every check below is a fresh
    # lstat made right before the request it guards. A process that can write to the tree can
    # still swap a symlink in between the two (see docs/security.md).
    def _lkind(self, path: str) -> str | None:
        try:
            return _kind(self._sftp.lstat(path))
        except FileNotFoundError:
            return None

    def _mkdir(self, path: str) -> None:
        self._sftp.mkdir(path)

    def _mkdir_tree(self, path: str) -> None:
        missing = []
        while path not in ("/", "") and _attrs(self._sftp, path) is None:
            missing.append(path)
            path = posixpath.dirname(path)
        for m in reversed(missing):
            try:
                self._sftp.mkdir(m)
            except OSError:
                a = _attrs(self._sftp, m)
                if not (a and statmod.S_ISDIR(a.st_mode or 0)):  # concurrent mkdir is fine
                    raise

    def _usable(self, path: str) -> bool:
        """Parents are real directories and `path` is a regular file."""
        return self._check_dirs(path) and self._check_target(path) == "file"

    # Every op below runs inside _retry, so its checks are redone after a reconnect.

    # files -----------------------------------------------------------------
    def stat(self, path: str) -> RemoteStat | None:
        def op(sftp: paramiko.SFTPClient) -> RemoteStat | None:
            if not self._check_dirs(path):
                return None
            try:
                a = sftp.lstat(path)
            except FileNotFoundError:
                return None
            return _remote_stat(a) if _kind(a) == "file" else None
        return self._retry(op)

    def _listdir(self, d: str) -> list[paramiko.SFTPAttributes]:
        def op(sftp: paramiko.SFTPClient) -> list[paramiko.SFTPAttributes]:
            try:
                return sftp.listdir_attr(d)
            except FileNotFoundError:
                return []
        return self._retry(op)

    def walk(self, root: str, skip: str | None = None,
             descend: Callable[[str], bool] | None = None) -> dict[str, RemoteStat]:
        if not self._retry(lambda _sftp: self._walk_root_ok(root)):
            return {}
        out: dict[str, RemoteStat] = {}
        pending = [(root, "")]
        while pending:
            d, rel = pending.pop()
            try:
                entries = self._listdir(d)
            except OSError as e:
                if not rel:
                    raise ProviderError(f"cannot list {root}: {e}") from None
                # permission denied (or a server-side failure): report it, never guess
                out[rel[:-1]] = RemoteStat(0, 0, kind="unreadable")
                continue
            pending += _sort_listing(entries, d, rel, out, skip, descend)
        return out

    def _walk_root_ok(self, root: str) -> bool:
        if not self._check_dirs(root):
            return False
        if self.roots and root not in self.roots and self._lkind(root) not in (None, "dir"):
            raise UnsafePath(f"refusing to list {root}: it is not a directory")
        return True

    @staticmethod
    def _replace(sftp: paramiko.SFTPClient, src: str, dst: str) -> None:
        """Move src over dst. Atomic where the server supports posix-rename; otherwise dst is
        parked under a unique name and put back if the swap fails, so it is never simply lost.
        A park left by a crash here is judged by the engine, never deleted blindly."""
        try:
            sftp.posix_rename(src, dst)  # OpenSSH extension
            return
        except OSError:
            sftp.stat(src)  # src gone? then the failure was real, not "unsupported": re-raise
        parked: str | None = park_name(dst)
        try:
            sftp.rename(dst, parked)
        except FileNotFoundError:
            parked = None
        try:
            sftp.rename(src, dst)
        except OSError as e:
            if parked:
                try:
                    sftp.rename(parked, dst)
                except OSError as restore:
                    raise ProviderError(f"could not replace {dst} ({e}) nor put it back "
                                        f"({restore}); its previous content is kept at "
                                        f"{parked}") from e
            raise
        if parked:
            sftp.remove(parked)

    def upload(self, local: Path, remote: str, mode: int | None = None) -> RemoteStat:
        """The temp file is created 0600 and only gets its final mode (`mode`, else the
        server's default for a new file) once it is complete."""
        def op(sftp: paramiko.SFTPClient) -> RemoteStat:
            self._ensure_dirs(remote)
            self._check_target(remote)
            tmp = tmp_name(remote)
            self._clear_tmp(sftp, remote, tmp)
            if mode is None and posixpath.dirname(tmp) not in self._default_modes:
                self._learn_default_mode(sftp, tmp)
                self._ensure_dirs(remote)  # fresh checks again, right before the real write
                self._check_target(remote)
            final = mode if mode is not None else self._default_modes[posixpath.dirname(tmp)]
            with local.open("rb") as src, self._create_private(sftp, tmp) as f:
                f.set_pipelined(True)
                while chunk := src.read(32768):
                    f.write(chunk)
            size = local.stat().st_size
            if (sftp.lstat(tmp).st_size or 0) != size:
                raise OSError(f"size mismatch uploading {remote}")
            sftp.chmod(tmp, final)
            if not self._check_dirs(remote):  # re-check right before the swap
                raise FileNotFoundError(remote)
            self._check_target(remote)
            self._replace(sftp, tmp, remote)
            return _remote_stat(sftp.lstat(remote))
        return self._retry(op)

    def _clear_tmp(self, sftp: paramiko.SFTPClient, remote: str, tmp: str) -> None:
        """A link at the temp path is removed itself, never its target; a file is a partial
        copy of a repo file from an earlier attempt: recreated, so it is private from the
        start. A directory there is refused."""
        tmp_kind = self._lkind(tmp)
        if tmp_kind == "dir":
            raise UnsafePath(f"refusing {remote}: {tmp} is a directory")
        if tmp_kind is not None:
            sftp.remove(tmp)

    @staticmethod
    def _create_private(sftp: paramiko.SFTPClient, path: str,
                        perm: int = 0o600) -> paramiko.SFTPFile:
        """Create `path` (O_CREAT|O_EXCL, so never through a symlink) with `perm` in the OPEN
        request itself, so no one else can open it before its content is written. paramiko's
        open() sends no attributes, so the request is built like open() builds it. If the
        server ignored the mode, it is fixed before the first byte (a narrower window)."""
        attrs = paramiko.SFTPAttributes()
        attrs.st_mode = perm
        kind, msg = sftp._request(CMD_OPEN, path,
                                  SFTP_FLAG_WRITE | SFTP_FLAG_CREATE | SFTP_FLAG_EXCL, attrs)
        if kind != CMD_HANDLE:
            raise ProviderError(f"cannot create {path}: unexpected server reply")
        f = paramiko.SFTPFile(sftp, msg.get_binary(), "wb")
        try:
            if statmod.S_IMODE(f.stat().st_mode or 0) & ~perm:
                f.chmod(perm)
        except BaseException:
            f.close()
            raise
        return f

    def _learn_default_mode(self, sftp: paramiko.SFTPClient, tmp: str) -> None:
        """The mode the server gives a new file in tmp's directory (its umask), learned once per
        directory from an empty probe file at the temp path, so files written without a mode
        (shipr's records) keep the mode they always had."""
        with sftp.open(tmp, "wx"):  # O_EXCL; empty, so there is nothing to read
            pass
        try:
            self._default_modes[posixpath.dirname(tmp)] = \
                statmod.S_IMODE(sftp.lstat(tmp).st_mode or 0o644)
        finally:
            sftp.remove(tmp)

    def download(self, remote: str, local: Path) -> None:
        def op(sftp: paramiko.SFTPClient) -> None:
            if not self._usable(remote):
                raise FileNotFoundError(remote)
            sftp.get(remote, str(local))
        self._retry(op)

    def delete(self, path: str) -> None:
        def op(sftp: paramiko.SFTPClient) -> None:
            if not self._usable(path):
                if self._reconnected:
                    return  # absent is the goal: an earlier attempt's reply was lost
                raise FileNotFoundError(path)
            sftp.remove(path)
        self._retry(op)

    def delete_if_content(self, path: str, expected: str) -> str:
        """Every attempt, including one after a reconnect, re-reads the file right before
        removing it: a retry never deletes a file that someone else wrote in the meantime."""
        sent = False  # a remove request went out, so its reply may have been lost

        def op(sftp: paramiko.SFTPClient) -> str:
            nonlocal sent
            try:
                if not self._usable(path):
                    return "deleted" if sent and self._reconnected else "missing"
                with sftp.open(path, "r") as f:
                    if f.read().decode("utf-8", "replace") != expected:
                        return "changed"
                sent = True
                sftp.remove(path)
                return "deleted"
            except FileNotFoundError:
                return "missing"  # removed by someone else between the check and our request
        return self._retry(op)

    def rename(self, src: str, dst: str) -> None:
        """Move a regular file; `dst` must not exist. Before moving, the source's size and
        (where the server can run sha256sum) hash are recorded, so that after a lost reply the
        move counts as done only if `dst` provably holds the same content and `src` is gone.
        Anything else raises AmbiguousOperation and leaves both paths untouched."""
        def fingerprint(sftp: paramiko.SFTPClient) -> tuple[int, str | None]:
            if not self._usable(src):
                raise FileNotFoundError(src)
            return sftp.lstat(src).st_size or 0, self._sha256sum([src]).get(src)
        before = self._retry(fingerprint)

        def op(sftp: paramiko.SFTPClient) -> None:
            if self._reconnected and self._renamed(src, dst, before):
                return
            if not self._usable(src):
                raise FileNotFoundError(src)
            self._ensure_dirs(dst)
            if not (self._usable(src) and self._check_dirs(dst)):  # re-check both sides
                raise FileNotFoundError(src)
            sftp.rename(src, dst)  # plain SFTP rename refuses to overwrite: intended
        self._retry(op)

    def _renamed(self, src: str, dst: str, before: tuple[int, str | None]) -> bool:
        """After a lost reply: True if the move provably happened, False if it provably
        didn't (so it is safe to do now); otherwise AmbiguousOperation. Never guesses."""
        here = self._check_dirs(src) and self._lkind(src)  # guards: UnsafePath on a symlink
        there = self._check_dirs(dst) and self._lkind(dst)
        if here == "file" and not there:
            return False
        if not here and there == "file":
            why = self._moved_mismatch(src, dst, before)
            if why is None:
                return True
        else:
            why = _rename_state(src, dst, here, there)
        raise AmbiguousOperation(
            f"could not confirm whether moving {src} to {dst} completed: the connection dropped "
            f"before the server replied, and {why}. Nothing was repeated or undone; check both "
            "paths, then deploy again.")

    def _moved_mismatch(self, src: str, dst: str, before: tuple[int, str | None]) -> str | None:
        """None if `dst` provably holds what `src` held before the move; otherwise why not."""
        size, digest = before
        if digest is None:
            return "the server can't run sha256sum, so the moved content can't be checked"
        if self._sftp.lstat(dst).st_size != size or self._sha256sum([dst]).get(dst) != digest:
            return f"{dst} doesn't hold the content {src} had"
        return None

    def rmdir_if_empty(self, path: str) -> bool:
        def op(sftp: paramiko.SFTPClient) -> bool:
            if not self._check_dirs(path) or self._lkind(path) != "dir":
                return False
            sftp.rmdir(path)
            return True
        try:
            return self._retry(op)
        except (OSError, UnsafePath):
            return False

    def create_exclusive(self, path: str, text: str) -> bool:
        def op(sftp: paramiko.SFTPClient) -> bool:
            self._ensure_dirs(path)
            try:
                # "wx" = WRITE|CREATE|EXCL; paramiko's bare "x" opens without WRITE. O_EXCL
                # also fails on an existing symlink, without following it.
                with sftp.open(path, "wx") as f:
                    f.write(text.encode("utf-8"))
                return True
            except OSError:
                if self._check_target(path) is None:
                    raise ProviderError(f"cannot create {path}") from None
                with sftp.open(path, "r") as f:
                    existing = f.read().decode("utf-8", "replace")
                # equal content = our own earlier attempt whose reply was lost in a reconnect
                return existing == text
        return self._retry(op)

    # commands --------------------------------------------------------------
    def supports_exec(self) -> bool:
        """Probe once per connection. False both when the server explicitly refuses shell
        commands and when the probe gave no clear answer; exec_probe_error() tells them apart."""
        if self._exec_ok is None:
            self._exec_ok, self._exec_problem = self._probe_exec()
        return self._exec_ok

    def exec_probe_error(self) -> str | None:
        self.supports_exec()
        return self._exec_problem

    def _probe_exec(self) -> tuple[bool, str | None]:
        """(works, why it's unknown). Only a recognisable refusal counts as "no shell": a
        timeout or a dropped connection says nothing about the server's policy."""
        try:
            code, out, _ = self.exec(PROBE_COMMAND, timeout=self.cfg.timeout)
        except ExecNotSupported:
            return False, None
        except (CommandTimeout, ProviderError) as e:
            return False, str(e)
        if code == 0 and "shipr-ok" in out:
            return True, None
        if any(refusal in out.lower() for refusal in REFUSALS):
            return False, None
        return False, (f"`{PROBE_COMMAND}` exited {code} with unexpected output "
                       f"{out.strip()[:200]!r}")

    def exec(self, command: str, cwd: str | None = None, timeout: float | None = None,
             on_output: Callable[[str], None] | None = None) -> tuple[int, str, str]:
        """Run `command` on the server. stderr is merged into stdout and read as it arrives:
        reading two streams one after the other can deadlock once the unread one fills the
        SSH window (2 MiB). Lines go to `on_output` as they arrive (then not returned).

        On timeout shipr stops waiting and closes the channel, but SSH can't promise the
        command stops: it may still be running on the server (CommandTimeout says so)."""
        if self.client is None:
            raise ProviderError("not connected")
        full = f"cd {shlex.quote(cwd)} && {command}" if cwd else command
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            transport = self.client.get_transport()
            if transport is None:
                raise paramiko.SSHException("the connection is closed")
            chan = transport.open_session(timeout=self.cfg.timeout)
            try:
                chan.set_combine_stderr(True)
                with _close_after(chan, self.cfg.timeout):  # the server's "started", not the run
                    chan.exec_command(full)
                out = _read_lines(chan, deadline, on_output)
                left = None if deadline is None else deadline - time.monotonic()
                if out is None or not chan.status_event.wait(left):
                    raise CommandTimeout(
                        f"remote command timed out after {timeout:g}s: {command}. shipr stopped "
                        "waiting and closed its channel, but the command may still be running "
                        "on the server; check it before deploying again.")
                return chan.recv_exit_status(), out, ""
            finally:
                chan.close()
        except paramiko.ChannelException as e:
            if e.code == paramiko.common.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED:
                raise ExecNotSupported(f"{self.describe()} refuses shell sessions") from None
            raise ProviderError(f"could not run remote command on {self.describe()}: "
                                f"{e} ({command})") from None
        except (paramiko.SSHException, OSError, EOFError) as e:
            raise ProviderError(f"could not run remote command on {self.describe()}: "
                                f"{e or type(e).__name__} ({command})") from None

    def sha256(self, paths: list[str]) -> dict[str, str]:
        """Hash with `sha256sum` over SSH where possible, else by reading the files."""
        out = self._sha256sum(paths)
        missing = [p for p in paths if p not in out]
        if missing:
            out.update(self._read_hashes(missing))
        return out

    def _read_hashes(self, paths: list[str]) -> dict[str, str]:
        """Hash files by reading them on up to `parallel` extra SFTP channels of this
        connection at once. Each file streams straight into the hash: nothing is written to
        disk. Whatever a channel can't do (the server refuses extra channels, a read fails, a
        path isn't a plain file under real directories) is done one by one on the main
        channel, which keeps its retries, checks and errors."""
        clients = self._open_readers(min(self.cfg.parallel, len(paths)))
        out = self._hash_parallel(clients, paths) if clients else {}
        rest = [p for p in paths if p not in out]
        if rest:
            out.update(super().sha256(rest))
        return out

    def _hash_parallel(self, clients: list[paramiko.SFTPClient],
                       paths: list[str]) -> dict[str, str]:
        """Each client takes the next path until none are left; closes the clients."""
        todo, lock = iter(paths), threading.Lock()
        out: dict[str, str] = {}

        def work(sftp: paramiko.SFTPClient) -> dict[str, str]:
            done: dict[str, str] = {}
            while True:
                with lock:
                    path = next(todo, None)
                if path is None:
                    return done
                digest = self._hash_with(sftp, path)
                if digest:
                    done[path] = digest
        try:
            with ThreadPoolExecutor(len(clients)) as pool:
                for done in pool.map(work, clients):
                    out.update(done)
        finally:
            for c in clients:
                c.close()
        return out

    def _open_readers(self, n: int) -> list[paramiko.SFTPClient]:
        if n < 2 or self.client is None:
            return []
        clients: list[paramiko.SFTPClient] = []
        for _ in range(n):
            try:
                clients.append(self._open_sftp(self.client))
            except (paramiko.SSHException, OSError, EOFError):
                break  # the server allows fewer sessions: use the ones it gave
        if len(clients) < 2:
            for c in clients:
                c.close()
            return []
        return clients

    def _hash_with(self, sftp: paramiko.SFTPClient, path: str) -> str | None:
        """sha256 of `path` read on `sftp`, or None (then it is read on the main channel). The
        same confinement as every read: real directories from the root down, a regular file."""
        try:
            for d in self.confined(path):
                if not statmod.S_ISDIR(sftp.lstat(d).st_mode or 0):
                    return None
            st = sftp.lstat(path)
            if not statmod.S_ISREG(st.st_mode or 0):
                return None
            h = hashlib.sha256()
            with sftp.open(path, "rb") as f:
                f.prefetch(st.st_size)
                while chunk := f.read(1 << 18):
                    h.update(chunk)
            return h.hexdigest()
        except Exception:  # anything at all: the main channel redoes it, with its retries
            return None

    def _sha256sum(self, paths: list[str]) -> dict[str, str]:
        """Hashes from the server's `sha256sum`, without any download fallback (paths it
        can't vouch for are simply missing). The output is trusted only when it is exactly one
        `<64 hex>  <path>` line per requested path, in order, with exit status 0: a crafted
        file name (BusyBox doesn't escape newlines), an unreadable file or a missing binary
        all make the batch count as unhashed."""
        if not paths or not self.can_exec():
            return {}
        out: dict[str, str] = {}
        plain = [p for p in paths if "\n" not in p and "\\" not in p]  # never escaped
        for i in range(0, len(plain), SHA256_BATCH):
            batch = plain[i:i + SHA256_BATCH]
            try:
                code, stdout, _ = self.exec("sha256sum -- " + " ".join(map(shlex.quote, batch)),
                                            timeout=SHA256_TIMEOUT)
            except (CommandTimeout, ProviderError):
                continue  # unhashed: the caller downloads, or treats the hash as unknown
            lines = stdout.splitlines()
            if code != 0 or len(lines) != len(batch):
                continue
            digests = [_sha256_line(line, path) for line, path in zip(lines, batch, strict=True)]
            if all(digests):
                out.update(zip(batch, digests, strict=True))
        return out

    # info ------------------------------------------------------------------
    def describe(self) -> str:
        return f"sftp://{self.cfg.username}@{self.cfg.host}:{self.cfg.port}"

    def diagnostics(self) -> list[str]:
        home = self._retry(lambda sftp: sftp.normalize("."))
        return [f"host key: {self.host_fingerprint}", f"login directory: {home}"]
