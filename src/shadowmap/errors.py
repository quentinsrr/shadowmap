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
