"""Command line interface. Exit codes: 0 success, 1 failed validation, 2 refused or invalid input.

The commands live in submodules by theme; importing them registers them on `app`, in the order of
`shadowmap --help`.
"""
# ruff: noqa: I001 - the import order of the command modules is the order of the help

from ..project import Context
from .base import app
from . import translate, manage, agent  # noqa: F401 - registers the commands

__all__ = ["Context", "app"]
