# SPDX-License-Identifier: GPL-3.0-or-later

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from serena.util.windows_file_change_source import WindowsFileChangeSource


def test_directory_changes_are_available_after_setup_thread_exits(tmp_path: Path) -> None:
    with ThreadPoolExecutor(max_workers=1) as startup:
        source = startup.submit(WindowsFileChangeSource.try_create, str(tmp_path)).result()
    if source is None:
        pytest.skip("Windows directory notifications on a local NTFS volume are unavailable")

    try:
        assert source.drain() == []

        (tmp_path / "Caller.cs").write_text("class Caller {}", encoding="utf-8")

        paths = source.drain()
        assert paths is not None and "Caller.cs" in paths
    finally:
        source.close()
