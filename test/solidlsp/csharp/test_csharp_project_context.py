# SPDX-License-Identifier: MIT
"""Implementation lookups across Roslyn project contexts."""

from pathlib import Path

import pytest

from serena.symbol import LanguageServerSymbol
from solidlsp import SolidLanguageServer
from solidlsp.language_servers.csharp_language_server import CSharpLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_types import SymbolKind
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo
from solidlsp.settings import SolidLSPSettings


@pytest.mark.parametrize("default_is_net8", [False, True], ids=["netstandard-default", "net8-default"])
def test_implementation_from_another_project_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, default_is_net8: bool) -> None:
    sources = {
        "Runner.cs": "interface IRunner { void Run(); }",
        "Ordinary.cs": "class Ordinary : IRunner { public void Run() {} }",
        "Modern.cs": "#if NET8_0_OR_GREATER\nclass Modern : IRunner { public void Run() {} }\n#endif",
    }
    uris = {}
    ranges = {}
    for path, source in sources.items():
        file = tmp_path / path
        file.write_text(source, encoding="utf-8")
        uris[path] = file.as_uri()
        line, text = next((index, line) for index, line in enumerate(source.splitlines()) if "Run()" in line)
        column = text.index("Run()")
        ranges[path] = {"start": {"line": line, "character": column}, "end": {"line": line, "character": column + len("Run")}}

    netstandard = {"_vs_id": "standard", "_vs_label": "Project (netstandard2.0)", "_vs_kind": 2}
    net8 = {"_vs_id": "modern", "_vs_label": "Project (net8.0)", "_vs_kind": 2}
    default_context = net8 if default_is_net8 else netstandard

    def request(method: str, params: dict):
        if method == "textDocument/_vs_getProjectContexts":
            assert params["_vs_textDocument"]["uri"] == uris["Modern.cs"]
            return {"_vs_projectContexts": [netstandard, net8], "_vs_defaultIndex": int(default_is_net8)}

        document = params["textDocument"]
        if method == "textDocument/implementation":
            assert document["uri"] == uris["Runner.cs"]
            return [{"uri": uris[path], "range": ranges[path]} for path in ("Ordinary.cs", "Modern.cs")]

        assert method == "textDocument/documentSymbol"
        path = next(path for path, uri in uris.items() if uri == document["uri"])
        if path == "Modern.cs" and document.get("_vs_projectContext", default_context) != net8:
            return []
        return [{"name": "Run() : void", "kind": SymbolKind.Method, "range": ranges[path], "selectionRange": ranges[path]}]

    monkeypatch.setattr(CSharpLanguageServer, "_create_process_launch_info", lambda _: ProcessLaunchInfo(cmd=["unused"]))
    server = SolidLanguageServer.create(
        LanguageServerConfig(ls_id=LanguageServerId.CSHARP, has_file_system_sync=True),
        str(tmp_path),
        solidlsp_settings=SolidLSPSettings(solidlsp_dir=str(tmp_path / "solidlsp"), project_data_path=str(tmp_path / "data")),
    )
    monkeypatch.setattr(server.server, "send_request", request)
    monkeypatch.setattr(server, "_get_wait_time_for_cross_file_referencing", lambda: 0.0)
    server.server_started = True

    implementations = [
        LanguageServerSymbol(symbol) for symbol in server.request_implementing_symbols("Runner.cs", 0, sources["Runner.cs"].index("Run()"))
    ]
    assert {(symbol.get_name_path(), symbol.relative_path) for symbol in implementations} == {
        ("Run", "Ordinary.cs"),
        ("Run", "Modern.cs"),
    }
    ordinary_symbols = server.request_document_symbols("Modern.cs").iter_symbols()
    assert [symbol["name"] for symbol in ordinary_symbols] == (["Run"] if default_is_net8 else [])
