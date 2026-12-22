import shutil
import subprocess

import pytest

from shadowmap.errors import ConfigError
from shadowmap.sandbox import run_sandboxed, sandbox_command


def _usable():
    if not shutil.which("bwrap"):
        return False
    probe = ["bwrap", "--unshare-all", "--ro-bind", "/", "/", "true"]
    return subprocess.run(probe, capture_output=True, check=False).returncode == 0


pytestmark = pytest.mark.skipif(not _usable(), reason="bubblewrap is not usable here")


@pytest.fixture
def dirs(tmp_path):
    workspace, private = tmp_path / "ws", tmp_path / "private"
    workspace.mkdir()
    private.mkdir()
    (private / "shadowmap.yaml").write_text("secret")
    return workspace, private


def test_private_files_home_and_network_are_out_of_reach(dirs, monkeypatch):
    workspace, private = dirs
    monkeypatch.setenv("REAL_TOKEN", "x")
    (workspace / "link").symlink_to(private / "shadowmap.yaml")
    script = (
        f"test ! -e {private} && test ! -e {workspace} && ! cat link 2>/dev/null "
        '&& test -z "$(ls -A $HOME)" && test -z "$REAL_TOKEN" && test "$MODE" = mock '
        "&& test $(tail -n +3 /proc/net/dev | wc -l) -le 1 && ! touch /usr/x 2>/dev/null && echo done > out"
    )
    command = sandbox_command(
        ["sh", "-c", script], workspace, private, {"PATH": "/usr/bin:/bin", "MODE": "mock"}
    )
    assert run_sandboxed(command) == 0
    assert (workspace / "out").read_text() == "done\n"


def test_workspace_inside_the_private_directory(tmp_path):
    private = tmp_path / "private"
    workspace = private / "workspace"
    workspace.mkdir(parents=True)
    (private / "shadowmap.yaml").write_text("secret")
    script = "test ! -e ../shadowmap.yaml && test ! -e /workspace/../shadowmap.yaml && test -w ."
    assert (
        run_sandboxed(sandbox_command(["sh", "-c", script], workspace, private, {"PATH": "/usr/bin:/bin"}))
        == 0
    )
    with pytest.raises(ConfigError, match="expose"):
        sandbox_command(["true"], private, private / "x", {})


def test_mounts_that_expose_private_files_are_refused(dirs, tmp_path):
    workspace, private = dirs
    for path in (tmp_path, private, private / "shadowmap.yaml"):
        with pytest.raises(ConfigError, match="expose"):
            sandbox_command(["true"], workspace, private, {}, read_only=[path])


def test_agent_reaches_only_allowed_hosts(dirs, tmp_path):
    import shutil as sh
    import socket

    from shadowmap.proxy import AllowlistProxy

    if not sh.which("socat"):
        pytest.skip("needs socat")
    workspace, private = dirs
    # A local service, standing for a database on the host: it must stay out of reach.
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    proxy = AllowlistProxy(tmp_path / "p.sock", ["allowed.invalid"])
    proxy.start()
    probe = f"""
import os, socket, sys
def ask(target):
    s = socket.create_connection(("127.0.0.1", 3128), timeout=5)
    s.sendall(f"CONNECT {{target}} HTTP/1.1\\r\\n\\r\\n".encode())
    return s.recv(64).split()[1]
assert ask("example.com:443") == b"403"
assert ask("127.0.0.1:{port}") == b"403"
try:
    socket.create_connection(("127.0.0.1", {port}), timeout=2)
    sys.exit(4)
except OSError:
    pass
assert os.environ["HTTPS_PROXY"].endswith(":3128") and not os.path.exists("/etc/passwd")
"""
    home = tmp_path / "home"
    home.mkdir()
    env = {"PATH": "/usr/bin:/bin"}
    command = sandbox_command(
        ["/usr/bin/python3", "-c", probe], workspace, private, env, proxy=proxy.socket_path, home=home
    )
    try:
        assert run_sandboxed(command) == 0
    finally:
        proxy.close()
        server.close()
    assert proxy.denied == {"example.com:443", f"127.0.0.1:{port}"}
