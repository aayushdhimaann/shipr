"""A server that stops answering must end in a clean error, not an endless wait or a traceback
printed by paramiko's own thread. Real paramiko server on localhost that stalls at one stage."""

import contextlib
import socket
import subprocess
import sys
import threading
import time

import paramiko
import pytest

from shipr.errors import ProviderError
from shipr.providers.sftp import SFTPProvider

# the fake server's own thread may be writing when the client gives up and hangs up
pytestmark = pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")

class _Stalling(paramiko.ServerInterface):
    def __init__(self, stage, release):
        self.stage, self.release = stage, release

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_subsystem_request(self, channel, name):
        if self.stage == "subsystem":
            self.release.wait()
        if self.stage == "handshake":
            return True  # accepted, then not one SFTP reply
        return super().check_channel_subsystem_request(channel, name)

    def check_channel_exec_request(self, channel, command):
        self.release.wait()
        return False


@pytest.fixture(scope="module")
def host_key():
    return paramiko.RSAKey.generate(2048)


@pytest.fixture
def stall(host_key):
    """stall(stage) -> sftp settings for a server that goes silent at `stage`."""
    release, opened = threading.Event(), []

    def serve(listener, stage):
        conn, _ = listener.accept()
        opened.append(conn)
        if stage == "banner":
            return  # TCP connected, then silence
        transport = paramiko.Transport(conn)
        opened.append(transport)
        transport.add_server_key(host_key)
        transport.set_subsystem_handler("sftp", paramiko.SFTPServer, paramiko.SFTPServerInterface)
        with contextlib.suppress(EOFError, OSError, paramiko.SSHException):  # client gave up
            transport.start_server(server=_Stalling(stage, release))

    def stop():
        release.set()
        for o in opened:
            o.close()

    def start(stage):
        listener = socket.create_server(("127.0.0.1", 0))
        opened.append(listener)
        threading.Thread(target=serve, args=(listener, stage), daemon=True).start()
        return {"host": "127.0.0.1", "port": listener.getsockname()[1], "username": "u",
                "password": "p", "timeout": 3, "retries": 0, "host_key": host_key.fingerprint}

    guard = threading.Timer(40, stop)  # a regression fails instead of hanging the test run
    guard.start()
    yield start
    guard.cancel()
    stop()


@pytest.mark.parametrize("stage", ["subsystem", "handshake"])
def test_sftp_that_never_starts_times_out(stall, stage):
    started = time.monotonic()
    with pytest.raises(ProviderError, match="no SFTP session could be started"):
        SFTPProvider(stall(stage)).connect()
    assert time.monotonic() - started < 20


def test_command_the_server_never_acknowledges_times_out(stall):
    with SFTPProvider(stall("exec")) as p:
        started = time.monotonic()
        with pytest.raises(ProviderError, match="could not run remote command"):
            p.exec("true", timeout=10)
        assert time.monotonic() - started < 9


def test_missing_banner_prints_no_paramiko_traceback(stall):
    # a new process: pytest's log capture would hide what Python prints with logging unconfigured
    code = ("from shipr.providers.sftp import SFTPProvider\n"
            "from shipr.errors import ProviderError\n"
            f"try: SFTPProvider({stall('banner')!r}).connect()\n"
            "except ProviderError as e: print(e)\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    # paramiko's banner and handshake timeouts race: either one may be the error reported
    assert "could not connect" in r.stdout, r.stdout + r.stderr
    assert "handshake" in r.stdout or "banner" in r.stdout, r.stdout
    assert "Traceback" not in r.stderr, r.stderr
