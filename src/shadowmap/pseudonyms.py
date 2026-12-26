"""Pseudonyms for query-local names and string literals, with their private store."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import zoneinfo
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Literal

from .config import GENERATED, ShadowConfig
from .errors import CollisionError, ConfigError, UnknownIdentifierError, UnsupportedSQLError

Direction = Literal["forward", "reverse"]
ISO_DATE = re.compile(r"^\d{4}-\d\d-\d\d([ T][\d:.+Z-]*)?$")
UNITS = frozenset(
    "microsecond millisecond second minute hour day week month quarter year decade century millennium "
    "centurie millennia epoch dow doy isodow isoyear us ms min mon mi hr h m d y w q".split()
)


# Oracle and PostgreSQL datetime format elements, longest first.
DATE_TOKENS = re.compile(
    r"(?i)\b(?:FM|FX|TH|SP)?(?:SYYYY|YYYY|IYYY|RRRR|YYY|IYY|YY|IY|RR|MONTH|MON|MM|DDD|DD|DAY|DY|D|HH24|HH12|HH|MI|SSSSS|SS"
    r"|FF[1-9]?|AM|PM|A\.M\.|P\.M\.|TZH|TZM|TZR|TZD|WW|IW|W|Q|J|CC|SCC|US|MS|TZ|OF)(?:TH|SP)?\b"
)


@lru_cache(maxsize=1)
def _zones() -> frozenset[str]:
    return frozenset(zoneinfo.available_timezones())


@dataclass
class PseudonymStore:
    """Private, real-side memory of pseudonyms given to query-local names and literals."""

    path: Path | None = None
    aliases: dict[str, str] = field(default_factory=dict)
    literals: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> PseudonymStore:
        if not path.is_file():
            return cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(path, dict(data["aliases"]), dict(data["literals"]))
        except (ValueError, KeyError, TypeError) as e:
            raise ConfigError(f"corrupted pseudonym store {path}") from e

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"aliases": self.aliases, "literals": self.literals}, f, indent=2, sort_keys=True)
        tmp.replace(self.path)


def _only(mapping: dict[str, str] | None) -> str | None:
    return next(iter(mapping.values())) if mapping and len(mapping) == 1 else None


class Names:
    """Translation of query-local names (aliases, CTEs, parameters) and string literals."""

    def __init__(self, config: ShadowConfig, direction: Direction, store: PseudonymStore) -> None:
        self.config, self.store = config, store
        self.forward = direction == "forward"
        r2f, f2r = config.real_to_fake, config.fake_to_real
        self.there, self.back = (r2f, f2r) if self.forward else (f2r, r2f)
        fwd, rev = config.value_pairs
        self.v_there, self.v_back = (fwd, rev) if self.forward else (rev, fwd)
        self.safe_ids = {n.lower() for n in config.safe_identifiers}

    def _pseudonym(self, prefix: str, text: str, memory: dict[str, str]) -> str:
        digest = hmac.new(str(self.config.seed).encode(), f"{prefix}:{text}".encode(), hashlib.sha256)
        fake = f"{prefix}_{digest.hexdigest()[:12]}"
        if memory.setdefault(fake, text) != text:
            raise CollisionError("pseudonym collision: change the seed")
        return fake

    def alias(self, name: str, quoted: bool = False) -> str:
        low = name.lower()
        target = _only(self.there.get(low))
        if target is not None and len(self.back[target.lower()]) == 1:
            return target
        if self.forward:
            if (len(low) <= 2 or low in self.safe_ids) and not (
                low in self.config.fake_to_real or low in self.config.sensitive_names
            ):
                return name
            # A quoted name is case-sensitive: remember its exact spelling.
            return self._pseudonym("x", name if quoted else low, self.store.aliases)
        if low in self.store.aliases:
            return self.store.aliases[low]
        if GENERATED.match(low):
            raise UnknownIdentifierError(
                f"pseudonym {name!r} is unknown: the pseudonym store is missing or stale"
            )
        if low in self.config.sensitive_names:
            raise CollisionError(f"alias {name!r} cannot be used here, choose another one")
        return name

    def literal(self, text: str, column_values: dict[str, str] | None) -> str:
        if column_values:
            table = column_values if self.forward else {f: r for r, f in column_values.items()}
            if text in table:
                return table[text]
        targets = self.v_there.get(text, set())
        if len(targets) == 1 and len(self.v_back[next(iter(targets))]) == 1:
            return next(iter(targets))
        if not self.forward:
            if GENERATED.match(text) and text not in self.store.literals:
                raise UnknownIdentifierError(
                    f"literal {text!r} is unknown: the pseudonym store is missing or stale"
                )
            return self.store.literals.get(text, text)
        mapped = text in self.v_there or text in self.v_back
        harmless = text in self.config.safe_literals or ISO_DATE.match(text) or not re.search(r"\w", text)
        if harmless and not mapped:
            return text
        return self._pseudonym("lit", text, self.store.literals)

    def number(self, text: str) -> str:
        """Numbers compared to data are business values too. Pseudonyms keep the number of decimals only."""
        if not self.config.mask_numbers or text in self.config.safe_literals:
            return text
        if not self.forward:
            return self.store.literals.get(text, text)
        digest = hmac.new(str(self.config.seed).encode(), f"num:{text}".encode(), hashlib.sha256).hexdigest()
        digits = str(int(digest, 16))
        whole, _, fraction = text.partition(".")
        fake = str(100_000_000 + int(digits[:12]) % 900_000_000)
        if fraction:
            fake += "." + digits[12 : 12 + len(fraction)].ljust(len(fraction), "7")
        if self.store.literals.setdefault(fake, text) != text:
            raise CollisionError("pseudonym collision: change the seed")
        return fake

    def technical(self, text: str, role: str) -> str:
        """Literals that drive a function (format, unit...) must stay readable, so they are vetted instead."""
        if text in self.config.safe_literals:
            return text
        if role == "format":
            stripped = DATE_TOKENS.sub(" ", re.sub(r"%[-#]?[A-Za-z]", " ", text))
            valid = not re.search(r"[^\W\d_]{2,}", stripped)
        elif role == "zone":
            valid = text in _zones()
        elif role == "flags":
            valid = re.fullmatch(r"[a-z]{0,6}", text) is not None
        else:
            words = re.findall(r"[^\W\d_]+", text)
            valid = all(w.lower().removesuffix("s") in UNITS for w in words)
        if not valid:
            raise UnsupportedSQLError(f"literal {text!r} is not a recognised {role}, add it to safe_literals")
        return text
