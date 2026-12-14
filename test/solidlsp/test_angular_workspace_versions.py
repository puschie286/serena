# SPDX-License-Identifier: MIT

import json
import os
import shutil
from pathlib import Path

import pytest

from solidlsp.language_servers import angular_workspace
from solidlsp.language_servers.angular_language_server import (
    DEFAULT_ANGULAR_LANGUAGE_SERVER_VERSION,
    DEFAULT_ANGULAR_LANGUAGE_SERVICE_VERSION,
    DEFAULT_TYPESCRIPT_LANGUAGE_SERVER_VERSION,
    DEFAULT_TYPESCRIPT_VERSION,
    AngularLanguageServer,
)
from solidlsp.language_servers.angular_workspace import AngularWorkspaceVersions, discover_angular_workspace_versions
from solidlsp.language_servers.common import RuntimeDependencyCollection
from solidlsp.settings import SolidLSPSettings


def _write_manifest(directory: Path, manifest: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "package.json").write_text(json.dumps(manifest), encoding="utf-8")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required to exercise workspace package resolution")
@pytest.mark.parametrize("pnp", [False, True], ids=["hoisted-node-modules", "pnp-loader"])
def test_resolves_installed_versions_from_owning_workspace(tmp_path: Path, caplog: pytest.LogCaptureFixture, pnp: bool) -> None:
    app = tmp_path / "packages" / "web"
    _write_manifest(tmp_path, {"workspaces": ["packages/*"], "devDependencies": {"typescript": "6.0.1"}})
    _write_manifest(app, {"name": "web", "dependencies": {"@angular/core": "^22.2.0"}})
    package_home = tmp_path / (".pnp-packages" if pnp else "node_modules")
    packages = {"@angular/core": "22.2.7", "@angular/language-service": "21.2.10", "typescript": "6.0.3"}

    for name, version in packages.items():
        # Exercise package-manifest discovery even when package exports hide package.json.
        package = package_home / name
        _write_manifest(package, {"name": name, "version": version, "exports": {".": "./index.js"}})
        (package / "index.js").write_text('throw new Error("The project resolver must not run this module");', encoding="utf-8")

    if pnp:
        # Model the workspace loader's alternate module resolution without installing a package manager.
        mapping = {name: str(package_home / name / "index.js") for name in packages}
        (tmp_path / ".pnp.cjs").write_text(
            'const Module = require("node:module");\n'
            "const originalResolve = Module._resolveFilename;\n"
            f"const packagePaths = {json.dumps(mapping)};\n"
            "Module._resolveFilename = function (request, ...args) {\n"
            "  return packagePaths[request] || originalResolve.call(this, request, ...args);\n"
            "};\n",
            encoding="utf-8",
        )

    result = discover_angular_workspace_versions(str(app), is_project_trusted=True)

    assert result == AngularWorkspaceVersions("22.2.7", "6.0.3", has_angular_core=True)
    assert "resolves typescript to 6.0.3 but its package.json pins 6.0.1" in caplog.text
    assert "resolves core to 22.2.7 and language-service to 21.2.10" in caplog.text


@pytest.mark.parametrize(
    ("typescript_spec", "expected_typescript"),
    [("6.0.3", "6.0.3"), ("^6.0.0", None)],
)
def test_falls_back_to_nearest_exact_declarations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_spec: str, expected_typescript: str | None
) -> None:
    app = tmp_path / "packages" / "web"
    _write_manifest(tmp_path, {"workspaces": ["packages/*"], "devDependencies": {"typescript": "6.0.1"}})
    _write_manifest(app, {"dependencies": {"@angular/core": "22.2.7"}, "devDependencies": {"typescript": typescript_spec}})
    monkeypatch.setattr(angular_workspace, "_resolve_installed_versions", lambda *_args: {})

    result = discover_angular_workspace_versions(str(app), is_project_trusted=True)

    assert result == AngularWorkspaceVersions("22.2.7", expected_typescript)


def test_untrusted_workspace_never_loads_its_project_resolver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_manifest(tmp_path, {"dependencies": {"@angular/core": "22.2.7", "typescript": "6.0.3"}})
    (tmp_path / ".pnp.cjs").touch()

    def unexpected_execution(*_args, **_kwargs):
        pytest.fail("A resolver for an untrusted workspace must not execute")

    monkeypatch.setattr(angular_workspace, "subprocess_run", unexpected_execution)

    result = discover_angular_workspace_versions(str(tmp_path), is_project_trusted=False)

    assert result == AngularWorkspaceVersions()


@pytest.mark.parametrize(
    ("workspace", "overrides", "expected", "warns"),
    [
        pytest.param(
            AngularWorkspaceVersions("22.2.7", "6.0.3"),
            {},
            ("22.2.7", "22.2.7", "6.0.3", DEFAULT_TYPESCRIPT_LANGUAGE_SERVER_VERSION),
            False,
            id="discovered",
        ),
        pytest.param(
            AngularWorkspaceVersions("22.2.7"),
            {"typescript": {"typescript_version": "6.0.3"}},
            ("22.2.7", "22.2.7", "6.0.3", DEFAULT_TYPESCRIPT_LANGUAGE_SERVER_VERSION),
            False,
            id="typescript-override-completes-pair",
        ),
        pytest.param(
            AngularWorkspaceVersions(typescript="6.0.3"),
            {"angular": {"angular_language_server_version": "22.2.7", "angular_language_service_version": "22.2.7"}},
            ("22.2.7", "22.2.7", "6.0.3", DEFAULT_TYPESCRIPT_LANGUAGE_SERVER_VERSION),
            False,
            id="angular-overrides-complete-pair",
        ),
        pytest.param(
            AngularWorkspaceVersions("22.2.7", "6.0.3"),
            {
                "angular": {
                    "angular_language_server_version": "21.2.10",
                    "angular_language_service_version": "21.2.11",
                    "typescript_version": "5.9.3",
                },
                "typescript": {"typescript_version": "5.9.2", "typescript_language_server_version": "5.0.0"},
            },
            ("21.2.10", "21.2.11", "5.9.3", "5.0.0"),
            False,
            id="explicit-settings",
        ),
        pytest.param(
            AngularWorkspaceVersions("22.2.7"),
            {},
            (
                DEFAULT_ANGULAR_LANGUAGE_SERVER_VERSION,
                DEFAULT_ANGULAR_LANGUAGE_SERVICE_VERSION,
                DEFAULT_TYPESCRIPT_VERSION,
                DEFAULT_TYPESCRIPT_LANGUAGE_SERVER_VERSION,
            ),
            True,
            id="partial-discovery-keeps-compatible-defaults",
        ),
    ],
)
def test_bootstraps_one_managed_stack(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    workspace: AngularWorkspaceVersions,
    overrides: dict,
    expected: tuple[str, str, str, str],
    warns: bool,
) -> None:
    settings = SolidLSPSettings(solidlsp_dir=str(tmp_path), ls_specific_settings=overrides)
    monkeypatch.setattr(shutil, "which", lambda name: name)
    installed_specs: list[str] = []

    def install_stack(packages: RuntimeDependencyCollection, target_dir: str) -> None:
        for dependency in packages.get_dependencies_for_current_platform():
            command = dependency.command
            assert isinstance(command, list)
            installed_specs.append(command[-1])

        executable_suffix = ".cmd" if os.name == "nt" else ""
        for relative_path in (
            f".bin/ngserver{executable_suffix}",
            f".bin/typescript-language-server{executable_suffix}",
            "@angular/language-service/package.json",
            "typescript/lib/tsserverlibrary.js",
        ):
            installed_file = Path(target_dir, "node_modules", relative_path)
            installed_file.parent.mkdir(parents=True, exist_ok=True)
            installed_file.touch()

    monkeypatch.setattr(RuntimeDependencyCollection, "install", install_stack)

    _, ts_sdk, _, _, install_dir = AngularLanguageServer._setup_runtime_dependencies(settings, workspace)

    server, service, typescript, companion = expected
    assert Path(install_dir).name == "angular-lsp-" + "-".join(expected)
    assert Path(ts_sdk) == Path(install_dir, "node_modules", "typescript", "lib")
    assert installed_specs == [
        f"typescript@{typescript}",
        f"@angular/language-service@{service}",
        f"@angular/language-server@{server}",
        f"typescript-language-server@{companion}",
    ]
    assert ("Incomplete Angular and TypeScript version discovery" in caplog.text) is warns
