"""Claude Desktop entry point for the FreeCAD MCP bundle.

Claude Desktop runs ``uv run --directory <bundle> src/server.py`` as a real process
whose stdin/stdout carry the MCP protocol. uv builds an environment from the bundle's
pyproject.toml (the bundled freecad-mcp wheel plus its dependencies) on first start.

This script only translates the extension settings into freecad-mcp's own options:

* an optional setting the user left empty reaches us as the literal text
  ``${user_config.name}``, which must never be forwarded as a token or host;
* flags such as ``--only-text-feedback`` are only added when enabled;
* the auth token goes through the environment, not argv, so it is not visible in
  the process list;
* a default Windows FreeCAD install is not on PATH, so ``FreeCADCmd.exe`` is looked
  up in the standard folders for ``execute_code_headless``;
* the instructions of this fork's Claude projects (``projects/`` in the bundle) are added
  as MCP prompts, which Claude Desktop lists under "Add from FreeCAD MCP". They are added
  here and not in the server so that the upstream server module stays untouched.

Standard library only: it must work before anything else is imported.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

PREFIX = "FREECAD_MCP_BUNDLE_"
PROJECTS_DIR = Path(__file__).resolve().parent.parent / "projects"


def setting(env: Mapping[str, str], name: str) -> str:
    """Return a setting, treating empty values and unfilled ``${...}`` placeholders as unset."""
    value = env.get(PREFIX + name, "").strip()
    if not value or re.fullmatch(r"\$\{[^}]*\}", value):
        return ""
    return value


def flag(env: Mapping[str, str], name: str) -> bool:
    return setting(env, name).lower() in {"true", "1", "yes", "on"}


def detect_freecadcmd(env: Mapping[str, str]) -> str:
    """Find a headless FreeCAD the server would not find itself, or return ''."""
    path = env.get("PATH")
    if any(shutil.which(name, path=path) for name in ("FreeCADCmd", "freecadcmd")):
        return ""  # the server finds it by itself
    if sys.platform != "win32":
        return ""
    bases = [env.get("ProgramFiles"), env.get("ProgramFiles(x86)")]
    if env.get("LOCALAPPDATA"):
        bases.append(os.path.join(env["LOCALAPPDATA"], "Programs"))
    found: list[tuple[list[int], str]] = []
    for base in filter(None, bases):
        try:
            entries = os.listdir(base)
        except OSError:
            continue
        for entry in entries:
            exe = os.path.join(base, entry, "bin", "FreeCADCmd.exe")
            if entry.lower().startswith("freecad") and os.path.isfile(exe):
                found.append(([int(part) for part in re.findall(r"\d+", entry)], exe))
    return max(found)[1] if found else ""


def prepare(env: Mapping[str, str]) -> tuple[list[str], str]:
    """Return freecad-mcp's command-line arguments and the RPC auth token ('' if none)."""
    argv: list[str] = []
    host = setting(env, "HOST")
    if host:
        argv += ["--host", host]
    if flag(env, "ONLY_TEXT"):
        argv.append("--only-text-feedback")
    freecadcmd = setting(env, "FREECADCMD") or detect_freecadcmd(env)
    if freecadcmd:
        argv += ["--freecadcmd", freecadcmd]
    return argv, setting(env, "AUTH_TOKEN")


def load_projects(directory: Path = PROJECTS_DIR) -> list[dict[str, str]]:
    """The Claude projects listed in ``projects.json``: id, name, goal, file and the instruction ``text``."""
    entries = json.loads((directory / "projects.json").read_text(encoding="utf-8"))
    return [{**entry, "text": (directory / entry["file"]).read_text(encoding="utf-8")} for entry in entries]


def register_prompts(server: Any, directory: Path = PROJECTS_DIR) -> list[str]:
    """Offer each project's instructions as an MCP prompt on ``server``; return the prompt names.

    A problem with the project files must never keep the FreeCAD tools from starting, so it is
    reported on stderr (stdout carries the MCP protocol) and the server runs without the prompts.
    """
    added: list[str] = []
    try:
        for project in load_projects(directory):
            server.prompt(name=project["id"], title=project["name"], description=project["goal"])(_constant(project["text"]))
            added.append(project["id"])
    except Exception as error:  # noqa: BLE001 - see docstring
        print(f"freecad-mcp: the Claude project prompts were not added: {error}", file=sys.stderr)
    return added


def _constant(text: str) -> Any:
    """A no-argument function returning ``text`` (FastMCP turns every parameter into a prompt argument)."""

    def prompt() -> str:
        return text

    return prompt


def main() -> None:
    argv, token = prepare(os.environ)
    for key in [key for key in os.environ if key.startswith(PREFIX)]:
        del os.environ[key]
    if token:
        os.environ["FREECAD_MCP_TOKEN"] = token
    sys.argv = ["freecad-mcp", *argv]

    from freecad_mcp.server import main as run_server
    from freecad_mcp.server import mcp

    register_prompts(mcp)
    run_server()


if __name__ == "__main__":
    main()
