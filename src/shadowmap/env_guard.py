"""Mock environment variables and anti-leak guardrail."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

import duckdb

from .config import ShadowConfig
from .errors import ConfigError, LeakError

MIN_VALUE_LENGTH = 4
PASSTHROUGH = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "SHELL", "USER")

SECRET_PATTERNS: dict[str, re.Pattern[str]] = {
    "aws-access-key": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "private-key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "github-token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"),
    "gitlab-token": re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),
    "slack-token": re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}"),
    "api-key": re.compile(r"\bsk[-_][A-Za-z0-9_-]{20,}"),
    "google-api-key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+"),
    "url-credentials": re.compile(r"[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s/@]+@", re.I),
}


@dataclass(frozen=True)
class Finding:
    """`detail` names the rule or the fake variable, never the leaked value."""

    location: str
    kind: str
    detail: str

    def __str__(self) -> str:
        return f"{self.location}: {self.kind} ({self.detail})"


def mock_env(config: ShadowConfig) -> dict[str, str]:
    """Deterministic fake environment: same seed, same values."""
    out = {}
    for var in config.env:
        digest = hashlib.sha256(f"{config.seed}:env:{var.fake}".encode()).hexdigest()
        out[var.fake] = (
            var.value
            if var.value is not None
            else {
                "string": f"mock_{digest[:8]}",
                "int": str(1024 + int(digest[:8], 16) % 60000),
                "bool": "true" if int(digest[0], 16) % 2 else "false",
                "url": f"https://mock-{digest[:8]}.invalid/",
                "secret": f"mock_secret_{digest[:24]}",
                "duckdb_path": "shadow.duckdb",
            }[var.kind]
        )
    return out


def render_env(values: Mapping[str, str]) -> str:
    return "".join(f"{k}={json.dumps(v)}\n" for k, v in values.items())


def parse_env_file(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip().removeprefix("export ").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def real_env_values(
    config: ShadowConfig, base: Path, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Real values keyed by FAKE variable name. Kept in memory for scanning, never written."""
    source = dict(os.environ if environ is None else environ)
    if config.real_env_file:
        path = base / config.real_env_file
        if not path.is_file():
            raise ConfigError("real_env_file is declared but missing: the guard cannot look for real values")
        source |= parse_env_file(path)
    return {v.fake: source[v.real] for v in config.env if v.sensitive and source.get(v.real)}


@lru_cache(maxsize=1)
def _sql_words() -> frozenset[str]:
    """Words legitimately present in any SQL text (keywords, types, builtin functions)."""
    rows = (
        duckdb.connect()
        .sql(
            "SELECT keyword_name FROM duckdb_keywords() UNION SELECT type_name FROM duckdb_types() "
            "UNION SELECT function_name FROM duckdb_functions()"
        )
        .fetchall()
    )
    return frozenset(str(r[0]).lower() for r in rows)


# Words of the files shadowmap writes itself (workspace.py): a real table called `agents` would otherwise
# block every workspace because of AGENTS.md.
BOILERPLATE = frozenset(
    "agents md manifest json schema sql shadow duckdb env generator tables table rows columns name type "
    "nullable primary key references allowed mock workspace everything here synthetic names values data "
    "database queries work dialect variables environment rules one statement per file only from no "
    "templating are col collection collections compare constants dotted fields files find its jsonl "
    "keys lists masked mongo mongodb nested other outside projection refused rely run shadowmap sort stages "
    "the their them way lacks live oracle there which put new too elsewhere not reviewed".split()
)


_RUN = re.compile(r"[^\W_]+")


def _compile(terms: Iterable[str]) -> re.Pattern[str] | None:
    terms = sorted(set(terms), key=lambda t: (-len(t), t))
    if not terms:
        return None
    body = "|".join(re.escape(t) for t in terms)
    # Underscore counts as a separator, so a real table name is found inside a compound alias.
    return re.compile(rf"(?<![^\W_])(?:{body})(?![^\W_])", re.I)


class _Matcher:
    """Counts whole-word occurrences like `_compile(terms).findall`, without one giant alternation.

    A term that starts with a letter or digit can only match where a run of letters and digits starts,
    and its own first run must equal that whole run: terms are indexed by it, so a scan costs one dict
    lookup per distinct term length instead of trying thousands of alternatives at each position.
    """

    def __init__(self, terms: Iterable[str]) -> None:
        terms = {t.lower() for t in terms}
        self.terms = terms
        # first run -> [(length, terms of that length)], longest first: a lookup per length, not per term.
        groups: dict[str, dict[int, set[str]]] = {}
        other = set()
        for t in terms:
            m = _RUN.match(t)
            if m:
                groups.setdefault(m.group(), {}).setdefault(len(t), set()).add(t)
            else:
                other.add(t)
        self.by_run = {run: sorted(by_len.items(), reverse=True) for run, by_len in groups.items()}
        self.other = _compile(other)
        self._fallback: re.Pattern[str] | None = None

    def count(self, text: str) -> int:
        if not self.terms:
            return 0
        low = text.lower()
        if len(low) != len(text) or self.other is not None:
            # Rare: case folding changes lengths, or terms start with punctuation. Keep exact semantics.
            if self._fallback is None:
                self._fallback = _compile(self.terms)
            fallback = self._fallback
            assert fallback is not None
            return len(fallback.findall(text))
        n, end, size = 0, 0, len(low)
        for m in _RUN.finditer(low):
            start = m.start()
            if start < end:
                continue
            for length, group in self.by_run.get(m.group(), ()):
                stop = start + length
                if low[start:stop] in group and not (stop < size and _RUN.match(low, stop)):
                    n, end = n + 1, stop
                    break
        return n


class LeakGuard:
    """Finds real names, real values and secrets in text meant for the agent.

    Translators build it from the mapping alone (real names); entry points add the real environment values
    (`real_env_values`), which only they know.
    """

    def __init__(self, config: ShadowConfig, real_values: Mapping[str, str] | None = None) -> None:
        self.real_values = {k: v for k, v in (real_values or {}).items() if len(v) >= MIN_VALUE_LENGTH}
        #: Variables whose real value is too short to be searched without flooding false positives.
        self.unchecked = sorted(set(real_values or {}) - set(self.real_values))
        ignored = _sql_words() | BOILERPLATE | {t.lower() for t in config.allow_terms}
        terms = {n for n in config.sensitive_names if len(n) > 2 and n not in ignored}
        #: Real names left to the AST checks only: SQL words, words of shadowmap's own files, allow_terms.
        self.unscanned = sorted(n for n in config.sensitive_names if n in ignored)
        fwd, rev = config.value_pairs
        values = {v.lower() for v in fwd if len(v) > 2 and v not in rev} - ignored
        self._terms = _Matcher(terms)
        self._categories = _Matcher(values)

    def scan_text(self, text: str, location: str = "text") -> list[Finding]:
        found = [Finding(location, "secret-pattern", n) for n, p in SECRET_PATTERNS.items() if p.search(text)]
        for name, value in self.real_values.items():
            raw = value.encode()
            variants = {
                value,
                quote(value, safe=""),
                json.dumps(value)[1:-1],
                base64.b64encode(raw).decode().rstrip("="),
                base64.urlsafe_b64encode(raw).decode().rstrip("="),
            }
            if any(v in text for v in variants):
                found.append(Finding(location, "real-env-value", f"real value behind {name}"))
        if n := self._terms.count(text):
            found.append(Finding(location, "real-name", f"{n} occurrence(s) of declared real names"))
        if n := self._categories.count(text):
            found.append(Finding(location, "real-value", f"{n} occurrence(s) of declared real values"))
        return found

    def scan_duckdb(self, path: Path, location: str) -> list[Finding]:
        """Read the content logically: strings are compressed on disk, a byte scan would miss them."""
        found: list[Finding] = []
        with duckdb.connect(str(path), read_only=True) as con:
            # The agent can write this file: its views must not read ours.
            con.execute("SET enable_external_access = false")
            columns = con.execute(
                "SELECT table_schema, table_name, column_name FROM information_schema.columns"
            ).fetchall()
            found += self.scan_text("\n".join(" ".join(c) for c in columns), f"{location}:catalog")
            for i, (s, t, c) in enumerate(columns):
                s, t, c = (n.replace('"', '""') for n in (s, t, c))
                cursor = con.execute(f'SELECT DISTINCT CAST("{c}" AS VARCHAR) FROM "{s}"."{t}"')
                while rows := cursor.fetchmany(10_000):
                    text = "\n".join(r[0] for r in rows if r[0] is not None)
                    found += self.scan_text(text, f"{location}:column#{i}")
        return found

    def scan_tree(self, root: Path) -> list[Finding]:
        found: list[Finding] = []
        for i, path in enumerate(sorted(root.rglob("*"))):
            rel = path.relative_to(root).as_posix()
            # A leaking path must not be echoed by the finding that reports it.
            location = f"entry#{i}" if self.scan_text(rel) else rel
            if location != rel:
                found += self.scan_text(rel, f"{location}:path")
            if path.is_symlink():
                found.append(Finding(location, "symlink", "links may escape the workspace"))
            elif path.is_file():
                if path.suffix == ".duckdb":
                    try:
                        found += self.scan_duckdb(path, location)
                    except duckdb.Error as e:
                        raise LeakError(f"{location} cannot be scanned ({type(e).__name__})") from None
                else:
                    found += self.scan_text(path.read_bytes().decode("utf-8", errors="replace"), location)
        return found

    @staticmethod
    def enforce(findings: Iterable[Finding]) -> None:
        findings = list(findings)
        if findings:
            raise LeakError("leak guard blocked the output:\n" + "\n".join(f"  {f}" for f in findings))


def wrapped_env(config: ShadowConfig, real_values: Mapping[str, str]) -> dict[str, str]:
    """Environment for a child process: a short allowlist plus mock values, nothing else inherited."""
    mock = mock_env(config)
    LeakGuard.enforce(LeakGuard(config, real_values).scan_text(render_env(mock), "mock env"))
    return {k: os.environ[k] for k in PASSTHROUGH if k in os.environ} | mock
