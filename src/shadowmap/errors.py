"""Exceptions. Rewriter messages only quote names from the side being read, never their translation."""


class ShadowmapError(Exception):
    """Base class for every expected failure."""


class ConfigError(ShadowmapError):
    """Invalid shadowmap.yaml."""


class CollisionError(ShadowmapError):
    """Two names would become indistinguishable after translation."""


class UnknownIdentifierError(ShadowmapError):
    """An identifier is not declared in the mapping."""


class AmbiguousIdentifierError(ShadowmapError):
    """An identifier matches several declared objects."""


class NotGeneratedError(ConfigError):
    """The workspace does not exist yet."""


class UnsupportedSQLError(ShadowmapError):
    """The statement uses a construct that cannot be translated safely."""


class LeakError(ShadowmapError):
    """A real value, real name or secret pattern was found in a mock artifact."""


class SynthesisError(ShadowmapError):
    """Synthetic data cannot satisfy the declared constraints."""


class ReplayError(ShadowmapError):
    """A replay request was refused."""


def describe(e: Exception) -> str:
    """An OS error in plain words: `path: no such file`, not `[Errno 2] ...`."""
    if isinstance(e, OSError) and e.filename is not None and e.strerror:
        reason = {FileNotFoundError: "no such file", IsADirectoryError: "is a folder, not a file",
                  PermissionError: "permission denied"}.get(type(e), e.strerror.lower())  # fmt: skip
        return f"{e.filename}: {reason}"
    return str(e)
