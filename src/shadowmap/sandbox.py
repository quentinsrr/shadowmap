"""Filesystem isolation with bubblewrap: the command only sees the workspace and system directories."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

from .errors import ConfigError

SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64")
# /etc holds host names, users and service settings: only what TLS and clocks need is mounted.
ETC = (
    "/etc/ssl",
    "/etc/ca-certificates",
    "/etc/pki",
    "/etc/localtime",
    "/etc/alternatives",
    "/etc/ld.so.cache",
)
NETWORK = ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/run/systemd/resolve")
MOUNT = "/workspace"
HOME = "/home/agent"
PROXY_SOCKET = "/run/shadowmap/proxy.sock"
PROXY_PORT = 3128


def _checked(path: Path, private_dir: Path, nested_ok: bool = False) -> Path:
    """A mount must not contain the private directory. Extra mounts must not sit inside it either.

    The workspace may live inside the private directory: only the workspace itself is mounted.
    """
    path = path.resolve()
    if not path.exists():
        raise ConfigError(f"{path} does not exist")
    private = private_dir.resolve()
    if private.is_relative_to(path) or (path.is_relative_to(private) and not nested_ok):
        raise ConfigError(f"{path} would expose the private configuration directory")
    return path


def sandbox_command(
    argv: list[str],
    workspace: Path,
    private_dir: Path,
    env: Mapping[str, str],
    read_only: Iterable[Path] = (),
    read_write: Iterable[Path] = (),
    network: bool = False,
    proxy: Path | None = None,
    home: Path | None = None,
) -> list[str]:
    """bwrap command line. Nothing is mounted unless it is listed here.

    `proxy`: Unix socket of an AllowlistProxy; the command then reaches only the allowed hosts.
    `home`: persistent directory used as the agent's home (its own config, never the user's).
    """
    bwrap = shutil.which("bwrap")
    if sys.platform != "linux" or bwrap is None:
        raise ConfigError("the sandbox needs Linux and bubblewrap (bwrap)")
    cmd = [bwrap, "--unshare-all", "--die-with-parent", "--clearenv"]
    cmd += ["--share-net"] if network else []
    cmd += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    cmd += ["--bind", str(_checked(home, private_dir)), HOME] if home else ["--tmpfs", HOME]
    for path in SYSTEM + ETC + (NETWORK if network else ()):
        cmd += ["--ro-bind-try", path, path]
    if proxy is not None:
        if network:
            raise ConfigError("choose either the full network or the allowlist proxy")
        socat = shutil.which("socat")
        if socat is None or not socat.startswith("/usr/"):
            raise ConfigError("the allowlist proxy needs socat installed under /usr")
        cmd += ["--ro-bind", str(proxy), PROXY_SOCKET]
        url = f"http://127.0.0.1:{PROXY_PORT}"
        env = {**env, "HTTPS_PROXY": url, "https_proxy": url, "HTTP_PROXY": url, "http_proxy": url}
        listen = f"TCP-LISTEN:{PROXY_PORT},bind=127.0.0.1,fork,reuseaddr UNIX-CONNECT:{PROXY_SOCKET}"
        probe = f"{socat} -u OPEN:/dev/null TCP:127.0.0.1:{PROXY_PORT} 2>/dev/null"
        # Start the bridge, wait until it accepts connections, then become the agent.
        bridge = f'{socat} {listen} & for i in $(seq 50); do {probe} && break; sleep 0.1; done; exec "$@"'
        argv = ["/bin/sh", "-c", bridge, "sh", *argv]
    cmd += ["--bind", str(_checked(workspace, private_dir, nested_ok=True)), MOUNT]
    for flag, paths in (("--ro-bind", read_only), ("--bind", read_write)):
        for path in paths:
            cmd += [flag, str(_checked(path, private_dir)), str(_checked(path, private_dir))]
    for key, value in {**env, "HOME": HOME, "TMPDIR": "/tmp"}.items():
        cmd += ["--setenv", key, value]
    if _tty_injection_possible():
        cmd.append("--new-session")
    return [*cmd, "--chdir", MOUNT, "--", *argv]


def _tty_injection_possible() -> bool:
    """Before Linux 6.2, or when re-enabled, a child can type into the parent terminal (TIOCSTI)."""
    try:
        return Path("/proc/sys/dev/tty/legacy_tiocsti").read_text().strip() != "0"
    except OSError:
        return True


def run_sandboxed(command: list[str]) -> int:
    return subprocess.run(command, check=False).returncode
