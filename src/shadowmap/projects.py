"""Projects known to this machine, and project creation from one or several databases.

The registry only stores paths. It lives in the user's configuration directory, never in a workspace.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .ddl_import import draft_mapping
from .errors import ConfigError
from .mapping_file import MappingFile, doc_queries

NAME = re.compile(r"^[\w][\w .-]{0,62}$")


def registry_path() -> Path:
    root = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(root) / "shadowmap" / "projects.json"


@dataclass
class Project:
    name: str
    config: str  # absolute path of the private mapping file
    workspace: str  # absolute path of the agent workspace

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = asdict(self)
        out["exists"] = Path(self.config).is_file()
        out["generated"] = (Path(self.workspace) / "manifest.json").is_file()
        return out


class Registry:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or registry_path()

    def load(self) -> list[Project]:
        if not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return [Project(**p) for p in data.get("projects", [])]
        except (ValueError, TypeError) as e:
            raise ConfigError(f"{self.path} is not a valid project list: {e}") from e

    def _save(self, projects: list[Project]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps({"projects": [asdict(p) for p in projects]}, indent=2) + "\n"
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".projects-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def get(self, name: str) -> Project:
        for project in self.load():
            if project.name == name:
                return project
        raise ConfigError(f"no project named {name!r}")

    def find(self, config: Path) -> Project | None:
        target = str(config.resolve())
        return next((p for p in self.load() if p.config == target), None)

    def add(self, name: str, config: Path, workspace: Path) -> Project:
        name = name.strip()
        if not NAME.match(name):
            raise ConfigError("project names use letters, digits, spaces, dots, dashes and _ (63 at most)")
        config, workspace = config.expanduser().resolve(), workspace.expanduser().resolve()
        if not config.is_file():
            raise ConfigError(f"{config} does not exist")
        if workspace == config.parent or config.is_relative_to(workspace):
            raise ConfigError("the workspace must not contain the mapping file")
        projects = self.load()
        if any(p.name == name for p in projects):
            raise ConfigError(f"a project is already named {name!r}")
        if any(p.config == str(config) for p in projects):
            raise ConfigError(f"{config} is already registered")
        project = Project(name, str(config), str(workspace))
        self._save([*projects, project])
        return project

    def ensure(self, config: Path, workspace: Path) -> Project:
        """The project of this mapping file, registered under its folder name if needed."""
        found = self.find(config)
        if found:
            return found
        taken = {p.name for p in self.load()}
        base = re.sub(r"[^\w .-]", "_", config.resolve().parent.name)[:50] or "project"
        name, n = base, 1
        while name in taken:
            n += 1
            name = f"{base} {n}"
        return self.add(name, config, workspace)

    def remove(self, name: str) -> None:
        """Forget the project. Its files are left untouched."""
        projects = self.load()
        if not any(p.name == name for p in projects):
            raise ConfigError(f"no project named {name!r}")
        self._save([p for p in projects if p.name != name])


def create_project(
    registry: Registry,
    name: str,
    directory: Path,
    databases: list[dict[str, Any]],
    queries: list[dict[str, Any]] | None = None,
) -> tuple[Project, list[str]]:
    """Create `directory/shadowmap.yaml` from the DDL of one or several databases and register it.

    `databases` holds `{ddl, dialect, default_schema}`: the first database's dialect becomes the default.
    """
    if not databases:
        raise ConfigError("add at least one database (a DDL file with CREATE TABLE statements)")
    directory = directory.expanduser().resolve()
    config = directory / "shadowmap.yaml"
    if config.exists():
        raise ConfigError(f"{config} already exists: add it as an existing project instead")
    if not NAME.match(name.strip()):
        raise ConfigError("project names use letters, digits, spaces, dots, dashes and _ (63 at most)")
    if any(p.name == name.strip() for p in registry.load()):
        raise ConfigError(f"a project is already named {name.strip()!r}")
    sources = []
    for db in databases:
        ddl = Path(str(db.get("ddl", ""))).expanduser()
        if not ddl.is_file():
            raise ConfigError(f"DDL file {ddl} does not exist")
        sources.append(
            (
                ddl.read_text(encoding="utf-8"),
                str(db.get("dialect") or "postgres"),
                str(db.get("default_schema") or "public"),
            )
        )
    first = draft_mapping(*sources[0])
    notes = list(first.notes)
    directory.mkdir(parents=True, exist_ok=True)
    config.write_text(first.to_yaml(), encoding="utf-8")
    os.chmod(config, 0o600)
    try:
        mapping = MappingFile(config)
        for sql, dialect, schema in sources[1:]:
            _, more = mapping.import_ddl(sql, dialect, schema, mapping.read()[1])
            notes += more
        if queries:
            mapping._edit(mapping.read()[1], lambda doc: doc_queries(doc, queries))
        project = registry.add(name, config, directory / "workspace")
    except BaseException:
        config.unlink(missing_ok=True)
        raise
    return project, notes


def browse(path: str, show: str = "all") -> dict[str, Any]:
    """Folder listing for the path pickers of the local page (the real side, on the user's machine)."""
    folder = Path(path or Path.home()).expanduser()
    if folder.is_file():
        folder = folder.parent
    folder = folder.resolve()
    if not folder.is_dir():
        raise ConfigError(f"{folder} is not a folder")
    suffixes = {"sql": (".sql", ".ddl", ".json"), "yaml": (".yaml", ".yml")}.get(show)
    entries = []
    try:
        children = sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except PermissionError as e:
        raise ConfigError(f"{folder} cannot be read") from e
    for child in children:
        if child.name.startswith("."):
            continue
        is_dir = child.is_dir()
        if not is_dir and suffixes and not child.name.lower().endswith(suffixes):
            continue
        entries.append({"name": child.name, "dir": is_dir})
        if len(entries) >= 500:
            break
    return {"path": str(folder), "parent": str(folder.parent), "home": str(Path.home()), "entries": entries}
