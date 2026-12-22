"""Is this machine ready? And how to open a terminal on it, to start the agent from the local page."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

# (program, arguments placed before the command). The first one found wins; $TERMINAL comes first.
TERMINALS = (
    ("x-terminal-emulator", ["-e"]),
    ("gnome-terminal", ["--"]),
    ("kgx", ["--"]),
    ("cosmic-term", ["-e"]),
    ("konsole", ["-e"]),
    ("xfce4-terminal", ["-x"]),
    ("tilix", ["-e"]),
    ("kitty", []),
    ("alacritty", ["-e"]),
    ("wezterm", ["start", "--"]),
    ("foot", []),
    ("xterm", ["-e"]),
)


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""
    required: bool = True  # False: only some features need it

    def to_dict(self) -> dict:
        return asdict(self)


def find_terminal() -> list[str] | None:
    """Terminal program and the arguments that precede the command to run in it."""
    preferred = os.environ.get("TERMINAL")
    if preferred and (path := shutil.which(preferred)):
        args = dict(TERMINALS).get(Path(preferred).name, ["-e"])
        return [path, *args]
    for name, args in TERMINALS:
        if path := shutil.which(name):
            return [path, *args]
    return None


def in_terminal(argv: list[str], title: str = "shadowmap") -> list[str]:
    """Command opening a terminal that runs `argv`, then stays open so its last lines remain readable."""
    terminal = find_terminal()
    if terminal is None:
        raise OSError("no terminal program found: set $TERMINAL, or install one (for instance xterm)")
    script = f"printf '\\033]0;%s\\007' {shlex.quote(title)}; {shlex.join(argv)}; code=$?; " + (
        'echo; echo "[exit code $code] Press Enter to close."; read -r _'
    )
    return [*terminal, "bash", "-c", script]


def shadowmap_argv() -> list[str]:
    """How to run this very installation of shadowmap."""
    return [sys.executable, "-m", "shadowmap"]


def _sandbox_works() -> tuple[bool, str]:
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return False, "bubblewrap is not installed"
    try:
        run = subprocess.run(
            [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-all", "true"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    if run.returncode != 0:
        return False, (run.stderr.strip().splitlines() or ["bubblewrap failed"])[-1]
    return True, bwrap


def checks() -> list[Check]:
    out = [
        Check(
            "Python",
            sys.version_info >= (3, 11),
            f"{sys.version.split()[0]} at {sys.executable}",
            "Python 3.11 or newer is needed",
        )
    ]
    ok, detail = _sandbox_works()
    fix = "sudo apt install bubblewrap"
    if shutil.which("bwrap") and not ok:
        fix = (
            "unprivileged user namespaces are blocked. On Ubuntu 24.04 and derivatives: "
            "sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0 "
            "(add it to /etc/sysctl.d/ to keep it)"
        )
    out.append(Check("Sandbox (bubblewrap)", ok, detail, "" if ok else fix))
    socat = shutil.which("socat")
    out.append(
        Check("socat", bool(socat), socat or "not installed", "" if socat else "sudo apt install socat")
    )
    terminal = find_terminal()
    out.append(
        Check(
            "Terminal",
            terminal is not None,
            terminal[0] if terminal else "none found",
            "" if terminal else "install a terminal, or set $TERMINAL",
            required=False,
        )
    )
    return out
