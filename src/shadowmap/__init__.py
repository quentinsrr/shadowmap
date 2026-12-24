"""shadowmap: let agents work on a data project through a fake but executable twin."""

import logging

from .config import ShadowConfig, load_config
from .pseudonyms import PseudonymStore
from .rewriter import Rewriter

# sqlglot logs fragments of the SQL it reads, which may come from the real side.
logging.getLogger("sqlglot").addHandler(logging.NullHandler())
logging.getLogger("sqlglot").propagate = False

__version__ = "0.8.0"
__all__ = ["PseudonymStore", "Rewriter", "ShadowConfig", "load_config", "__version__"]
