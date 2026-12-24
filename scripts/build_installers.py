"""Build the Claude Desktop bundle (.mcpb) and the Windows installer.

    uv run python scripts/build_installers.py mcpb      # dist/freecad-mcp-<version>.mcpb
    uv run python scripts/build_installers.py windows   # dist/FreeCAD-MCP-Setup-<version>.exe (also builds the .mcpb)

The release version is ``<upstream version>.<this fork's revision>``, for example 0.1.33.2:
upstream's version comes from ``addon/FreeCADMCP/package.xml``, the revision from
``installer/VERSION`` (a file only this fork owns). This fork never edits package.xml or
server.json, which upstream also edits; that is what used to cause merge conflicts. Instead
the release version is stamped into copies made at build time, so the wheel, the bundled
addon, the bundle and the installer all report it.

Both artifacts embed the wheel built from this checkout so the MCP server and the
FreeCAD addon always match.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bump_version import METADATA, ROOT, read_version  # noqa: E402

INSTALLER_DIR = ROOT / "installer"
MCPB_SOURCE = INSTALLER_DIR / "mcpb"
PROJECTS_SOURCE = INSTALLER_DIR / "projects"
INNO_SCRIPT = INSTALLER_DIR / "windows" / "FreeCADMCP.iss"
VERSION_FILE = INSTALLER_DIR / "VERSION"
ADDON_SOURCE = METADATA.parent
BUILD_DIR = ROOT / "build" / "installer"
DIST_DIR = ROOT / "dist"
MCPB_CLI = "@anthropic-ai/mcpb@2.1.2"
# Zip entries get a fixed timestamp so the same inputs give the same bytes.
FIXED_ZIP_TIME = (2020, 1, 1, 0, 0, 0)


class BuildError(RuntimeError):
    """A build step failed in a way the caller should report without a traceback."""


def mcpb_filename(version: str) -> str:
    return f"freecad-mcp-{version}.mcpb"


def installer_filename(version: str) -> str:
    # Must match OutputBaseFilename in installer/windows/FreeCADMCP.iss.
    return f"FreeCAD-MCP-Setup-{version}.exe"


def package_version() -> str:
    """Upstream's freecad-mcp version (X.Y.Z), from package.xml. This fork never edits that file."""
    version = read_version(METADATA)
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise BuildError(f"{METADATA} must have a version like 1.2.3 for the release version to build on it, found {version!r}")
    return version


def stored_release_version(path: Path = VERSION_FILE) -> str:
    """The last release version recorded in installer/VERSION, which is ``<upstream>.<revision>``."""
    try:
        version = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise BuildError(f"Cannot read the release version from {path}: {error}") from error
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", version):
        raise BuildError(f"{path} must contain a version like 0.1.33.1 (upstream version, then your revision), found {version!r}")
    return version


def release_version(path: Path = VERSION_FILE, upstream: str | None = None) -> str:
    """``<upstream version>.<revision>`` for the checkout.

    The revision is the one in installer/VERSION while it belongs to the current upstream version;
    once upstream has moved on (a merge changed package.xml) the revision starts again at 1.
    """
    upstream = upstream or package_version()
    stored = stored_release_version(path)
    return stored if stored.startswith(f"{upstream}.") else f"{upstream}.1"


def run(command: list[str], **kwargs) -> None:
    print("+", " ".join(command), flush=True)
    try:
        subprocess.run(command, check=True, **kwargs)
    except FileNotFoundError as error:
        raise BuildError(f"Cannot run {command[0]!r}: {error}") from error
    except subprocess.CalledProcessError as error:
        raise BuildError(f"{command[0]} failed with exit code {error.returncode}") from error


PACKAGE_XML_VERSION = re.compile(r"<version>[^<]*</version>")
SKIP_BYTECODE = shutil.ignore_patterns("__pycache__", "*.pyc")


def stamped_package_xml(version: str, source: Path = METADATA) -> str:
    """Upstream's package.xml with ``version`` in its <version> element. The tracked file is not changed."""
    text, count = PACKAGE_XML_VERSION.subn(f"<version>{version}</version>", source.read_text(encoding="utf-8"), count=1)
    if count != 1:
        raise BuildError(f"No <version> element found in {source}")
    return text


def stage_wheel_source(stage: Path, version: str) -> None:
    """Copy what the wheel needs into ``stage``, with the release version in package.xml.

    hatchling reads the wheel's version from package.xml, so building from this copy gives the
    wheel (and the server's reported version) the release version without editing the real file.
    """
    if stage.exists():
        shutil.rmtree(stage)
    shutil.copytree(ROOT / "src", stage / "src", ignore=SKIP_BYTECODE)
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy2(ROOT / name, stage / name)
    package_xml = stage / METADATA.relative_to(ROOT)
    package_xml.parent.mkdir(parents=True)
    package_xml.write_text(stamped_package_xml(version), encoding="utf-8")


def stage_addon(stage: Path, version: str) -> None:
    """Copy the FreeCAD addon into ``stage`` with the release version in its package.xml."""
    if stage.exists():
        shutil.rmtree(stage)
    shutil.copytree(ADDON_SOURCE, stage, ignore=SKIP_BYTECODE)
    (stage / METADATA.name).write_text(stamped_package_xml(version), encoding="utf-8")


def build_wheel(version: str, out_dir: Path) -> Path:
    """Build the freecad-mcp wheel, versioned ``version``, and return its path."""
    uv = shutil.which("uv")
    if not uv:
        raise BuildError("uv is required to build the wheel: https://docs.astral.sh/uv/")
    source = BUILD_DIR / "wheel-source"
    stage_wheel_source(source, version)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    run([uv, "build", "--wheel", "--out-dir", str(out_dir)], cwd=source)
    wheels = sorted(out_dir.glob(f"freecad_mcp-{version}-*.whl"))
    if len(wheels) != 1:
        raise BuildError(f"Expected one freecad_mcp-{version} wheel in {out_dir}, found {len(wheels)}")
    return wheels[0]


def stamped_manifest(version: str, source: Path = MCPB_SOURCE / "manifest.json") -> str:
    """Return the bundle manifest with the release version filled in."""
    manifest = json.loads(source.read_text(encoding="utf-8"))
    manifest["version"] = version
    return json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"


def stamped_pyproject(version: str, source: Path = MCPB_SOURCE / "pyproject.toml.in") -> str:
    """Return the bundle's pyproject.toml with the release version filled in."""
    return source.read_text(encoding="utf-8").replace("@VERSION@", version)


def load_projects(source: Path = PROJECTS_SOURCE) -> list[dict[str, str]]:
    """The Claude projects this fork ships (``projects.json``), each checked to have its instruction file."""
    try:
        entries = json.loads((source / "projects.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BuildError(f"Cannot read the Claude projects from {source / 'projects.json'}: {error}") from error
    for entry in entries:
        missing = {"id", "name", "goal", "file"} - set(entry)
        if missing:
            raise BuildError(f"{source / 'projects.json'}: a project lacks {sorted(missing)}")
        if not (source / entry["file"]).is_file():
            raise BuildError(f"{source / 'projects.json'}: {entry['file']} does not exist")
    return entries


def projects_readme(projects: list[dict[str, str]]) -> str:
    """README.txt for the folder of instruction files that the Windows installer puts on the computer."""
    lines = [
        "FreeCAD MCP - Claude projects",
        "=============================",
        "",
        "These are ready-made instructions for Claude projects that model in FreeCAD through the",
        "FreeCAD MCP. Claude keeps projects in your Claude account, so Setup cannot create them for",
        "you. Add each one once:",
        "",
        "  1. In Claude Desktop, open Projects and start a new project.",
        "  2. Use the name and the description (\"What do you want to work on?\") given below.",
        "  3. Open the instruction file from this folder, copy all of it and paste it into the",
        "     project's instructions.",
        "",
    ]
    for number, project in enumerate(projects, 1):
        lines += [
            f"Project {number}: {project['name']}",
            f"  Name:         {project['name']}",
            f"  Description:  {project['goal']}",
            f"  Instructions: {project['file']}",
            "",
        ]
    lines += [
        "Without a project: when the Claude Desktop extension (.mcpb) is installed, the same",
        "instructions are offered as prompts by the FreeCAD MCP server. Look for them in the",
        "attachment (+) menu of a chat.",
        "",
    ]
    return "\n".join(lines)


def stage_projects(stage: Path, source: Path = PROJECTS_SOURCE) -> list[dict[str, str]]:
    """Copy the instruction files and ``projects.json`` into ``stage`` (the bundle's own copy)."""
    projects = load_projects(source)
    stage.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source / "projects.json", stage / "projects.json")
    for project in projects:
        shutil.copy2(source / project["file"], stage / project["file"])
    return projects


def stage_claude_projects(stage: Path, source: Path = PROJECTS_SOURCE) -> None:
    """Lay out the instruction files and a README for the Windows installer to copy to {app}."""
    projects = load_projects(source)
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    for project in projects:
        shutil.copy2(source / project["file"], stage / project["file"])
    (stage / "README.txt").write_text(projects_readme(projects), encoding="utf-8")


def stage_mcpb(
    stage: Path, wheel: Path, version: str, source: Path = MCPB_SOURCE, projects: Path = PROJECTS_SOURCE
) -> None:
    """Lay out the bundle: manifest, project file, entry point, Claude projects, wheel and license."""
    if wheel.name != f"freecad_mcp-{version}-py3-none-any.whl":
        raise BuildError(f"Bundle expects freecad_mcp-{version}-py3-none-any.whl, got {wheel.name}")
    if stage.exists():
        shutil.rmtree(stage)
    (stage / "server").mkdir(parents=True)
    (stage / "src").mkdir()
    (stage / "manifest.json").write_text(stamped_manifest(version, source / "manifest.json"), encoding="utf-8")
    (stage / "pyproject.toml").write_text(stamped_pyproject(version, source / "pyproject.toml.in"), encoding="utf-8")
    shutil.copy2(source / "src" / "server.py", stage / "src" / "server.py")
    stage_projects(stage / "projects", projects)
    shutil.copy2(wheel, stage / "server" / wheel.name)
    shutil.copy2(ROOT / "LICENSE", stage / "LICENSE")


def write_archive(stage: Path, output: Path) -> None:
    """Zip ``stage`` deterministically with manifest.json first, as required by MCPB."""
    files = sorted(
        (p for p in stage.rglob("*") if p.is_file()),
        key=lambda p: (p.relative_to(stage).as_posix() != "manifest.json", p.relative_to(stage).as_posix()),
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for path in files:
                info = zipfile.ZipInfo(path.relative_to(stage).as_posix(), FIXED_ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                archive.writestr(info, path.read_bytes())
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)


def validate_manifest(manifest: Path) -> None:
    """Validate with Anthropic's mcpb CLI (downloaded through npx on first use)."""
    npx = shutil.which("npx")
    if not npx:
        raise BuildError("--validate needs Node.js (npx) on PATH")
    run([npx, "--yes", MCPB_CLI, "validate", str(manifest)])


def build_mcpb(version: str, wheel: Path, output_dir: Path = DIST_DIR, validate: bool = False) -> Path:
    stage = BUILD_DIR / "mcpb"
    stage_mcpb(stage, wheel, version)
    if validate:
        validate_manifest(stage / "manifest.json")
    output = output_dir / mcpb_filename(version)
    write_archive(stage, output)
    print(f"Built {output} ({output.stat().st_size / 1024:.0f} kB)")
    return output


def find_iscc(explicit: str | None = None) -> Path:
    """Locate the Inno Setup 6 command-line compiler."""
    candidates: list[str | None] = [explicit, os.environ.get("ISCC"), shutil.which("ISCC")]
    for variable, suffix in (
        ("LOCALAPPDATA", "Programs"),
        ("ProgramFiles(x86)", ""),
        ("ProgramFiles", ""),
    ):
        base = os.environ.get(variable)
        if base:
            candidates.append(str(Path(base, suffix, "Inno Setup 6", "ISCC.exe")))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise BuildError("Inno Setup 6 not found. Install it (winget install JRSoftware.InnoSetup) or pass --iscc PATH.")


def build_windows_installer(
    version: str, wheel: Path, mcpb: Path, output_dir: Path = DIST_DIR, iscc: str | None = None,
    whats_new: Path | None = None,
) -> Path:
    compiler = find_iscc(iscc)
    stage = BUILD_DIR / "windows"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    shutil.copy2(wheel, stage / wheel.name)
    shutil.copy2(mcpb, stage / mcpb.name)
    stage_addon(stage / "addon" / "FreeCADMCP", version)
    stage_claude_projects(stage / "claude-projects")
    extra: list[str] = []
    if whats_new:
        shutil.copy2(whats_new, stage / "whats-new.txt")
        extra.append("/DWhatsNewFile=whats-new.txt")
    output_dir.mkdir(parents=True, exist_ok=True)
    run(
        [
            str(compiler),
            f"/DAppVersion={version}",
            f"/DStageDir={stage}",
            f"/DWheelFile={wheel.name}",
            f"/DMcpbFile={mcpb.name}",
            *extra,
            f"/O{output_dir}",
            str(INNO_SCRIPT),
        ]
    )
    output = output_dir / installer_filename(version)
    if not output.is_file():
        raise BuildError(f"Inno Setup finished but {output} is missing")
    print(f"Built {output} ({output.stat().st_size / 1024 / 1024:.1f} MB)")
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("target", choices=["mcpb", "windows", "all"], help="what to build ('all' = mcpb + windows)")
    parser.add_argument("--output-dir", type=Path, default=DIST_DIR, help="where to write artifacts (default: dist)")
    parser.add_argument("--iscc", help="path to ISCC.exe (default: auto-detect)")
    parser.add_argument("--validate", action="store_true", help="validate the manifest with the mcpb CLI (needs Node.js and network)")
    parser.add_argument("--whats-new", type=Path, help="UTF-8 text the Windows installer shows before installing")
    args = parser.parse_args(argv)
    output_dir = args.output_dir.resolve()
    try:
        upstream = package_version()
        version = release_version(upstream=upstream)
        print(
            f"Release version {version} = upstream {upstream} (from {METADATA.relative_to(ROOT)}) + revision "
            f"{version.rpartition('.')[2]} (from {VERSION_FILE.relative_to(ROOT)}) at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC"
        )
        wheel = build_wheel(version, BUILD_DIR / "wheel")
        mcpb = build_mcpb(version, wheel, output_dir, args.validate)
        if args.target in ("windows", "all"):
            build_windows_installer(version, wheel, mcpb, output_dir, args.iscc, args.whats_new)
    except (BuildError, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
