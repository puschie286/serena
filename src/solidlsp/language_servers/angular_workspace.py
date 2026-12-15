# SPDX-License-Identifier: MIT

import json
import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from subprocess import TimeoutExpired

from solidlsp.util.subprocess_util import subprocess_run

log = logging.getLogger(__name__)

_ANGULAR_CORE = "@angular/core"
_ANGULAR_SERVICE = "@angular/language-service"
_TYPESCRIPT = "typescript"
_PACKAGES = (_ANGULAR_CORE, _ANGULAR_SERVICE, _TYPESCRIPT)
_EXACT_VERSION = re.compile(
    r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
    re.ASCII,
)

# Read resolved manifests without loading any of the packages' entry points.
_RESOLVE_VERSIONS = """
const fs = require("node:fs");
const path = require("node:path");
const {createRequire} = require("node:module");
const [root, ...packages] = process.argv.slice(1);
const projectRequire = createRequire(path.join(root, "package.json"));
const versions = {};
const readManifest = file => JSON.parse(fs.readFileSync(file, "utf8"));

for (const name of packages) {
    try {
        let manifest;
        try {
            manifest = readManifest(projectRequire.resolve(name + "/package.json"));
        } catch {
            // Some packages export their entry point but not package.json.
            let directory = path.dirname(projectRequire.resolve(name));
            for (;;) {
                const candidate = path.join(directory, "package.json");
                if (fs.existsSync(candidate)) {
                    const contents = readManifest(candidate);
                    if (contents.name === name) {
                        manifest = contents;
                        break;
                    }
                }
                const parent = path.dirname(directory);
                if (directory === parent) break;
                directory = parent;
            }
        }
        if (manifest && manifest.name === name) versions[name] = manifest.version;
    } catch {
        // The resolver cannot supply an installed version of this dependency.
    }
}
process.stdout.write(JSON.stringify(versions));
"""


@dataclass(frozen=True)
class AngularWorkspaceVersions:
    angular: str | None = None
    typescript: str | None = None
    has_angular_core: bool = False


def _exact_version(value: object) -> str | None:
    return value if isinstance(value, str) and _EXACT_VERSION.fullmatch(value) else None


def _resolve_installed_versions(project_root: Path, pnp_loader: Path | None) -> dict[str, str]:
    node = shutil.which("node")
    if node is None:
        return {}

    command = [node, "--input-type=commonjs"]
    if pnp_loader is not None:
        command.extend(["--require", str(pnp_loader)])
    command.extend(["-e", _RESOLVE_VERSIONS, "--", str(project_root), *_PACKAGES])
    try:
        result = subprocess_run(command, cwd=project_root, encoding="utf-8", timeout=10)
        if result.returncode != 0:
            log.warning("Could not resolve installed Angular workspace packages in %s (Node exited %d)", project_root, result.returncode)
            return {}
        versions = json.loads(result.stdout)
    except (OSError, ValueError, TimeoutExpired) as exc:
        log.warning("Could not resolve installed Angular workspace packages in %s: %s", project_root, exc)
        return {}

    return {
        package: version
        for package in _PACKAGES
        if isinstance(versions, dict) and (version := _exact_version(versions.get(package))) is not None
    }


def discover_angular_workspace_versions(repository_root_path: str, *, is_project_trusted: bool) -> AngularWorkspaceVersions:
    """Find exact Angular tooling and TypeScript versions for the activated workspace."""
    if not is_project_trusted:
        return AngularWorkspaceVersions()

    # Find the nearest declarations and the package resolver for this workspace.
    project_root = Path(repository_root_path).resolve()
    requirements: dict[str, str] = {}
    pnp_loader = None
    has_manifest = False
    device = project_root.stat().st_dev
    for directory in (project_root, *project_root.parents):
        try:
            if directory.stat().st_dev != device:
                break
        except OSError:
            break

        try:
            manifest = json.loads((directory / "package.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            manifest = None
        if isinstance(manifest, dict):
            has_manifest = True
            for section in ("optionalDependencies", "dependencies", "devDependencies", "peerDependencies"):
                dependencies = manifest.get(section)
                if isinstance(dependencies, dict):
                    for package in _PACKAGES:
                        if isinstance(spec := dependencies.get(package), str):
                            requirements.setdefault(package, spec)
        candidate = directory / ".pnp.cjs"
        if candidate.is_file():
            pnp_loader = candidate
            break
        if (isinstance(manifest, dict) and "workspaces" in manifest) or (directory / "pnpm-workspace.yaml").is_file():
            break

    if not has_manifest and pnp_loader is None:
        return AngularWorkspaceVersions()

    installed = _resolve_installed_versions(project_root, pnp_loader)
    pins = {package: version for package, spec in requirements.items() if (version := _exact_version(spec)) is not None}
    for package, installed_version in installed.items():
        pin = pins.get(package)
        if pin is not None and pin != installed_version:
            log.warning("Angular workspace resolves %s to %s but its package.json pins %s", package, installed_version, pin)

    core = installed.get(_ANGULAR_CORE)
    service = installed.get(_ANGULAR_SERVICE)
    if core is not None and service is not None and core != service:
        log.warning("Angular workspace resolves core to %s and language-service to %s; inferring tooling from core", core, service)

    return AngularWorkspaceVersions(
        angular=core or service or pins.get(_ANGULAR_CORE) or pins.get(_ANGULAR_SERVICE),
        typescript=installed.get(_TYPESCRIPT) or pins.get(_TYPESCRIPT),
        has_angular_core=core is not None,
    )
