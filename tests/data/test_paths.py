from __future__ import annotations

from pathlib import Path
from subprocess import CompletedProcess

import pytest

from aitorio import data
from aitorio.util import write_json


def test_windows_steam_library_and_overrides(tmp_path, monkeypatch):
    steam = tmp_path / "Steam"
    library = tmp_path / "Steam Library"
    game = library / "steamapps/common/Factorio"
    binary = game / "bin/x64/factorio.exe"
    install_data = game / "data"
    binary.parent.mkdir(parents=True)
    binary.touch()
    install_data.mkdir()
    (steam / "steamapps").mkdir(parents=True)
    escape_path = str(library).replace("\\", "\\\\")
    (steam / "steamapps/libraryfolders.vdf").write_text(
        f'"libraryfolders" {{ "1" {{ "path" "{escape_path}" }} }}', encoding="utf-8",
    )
    monkeypatch.setattr(data.sys, "platform", "win32")
    monkeypatch.setattr(data, "_windows_steam_roots", lambda: [steam])
    monkeypatch.delenv("AITORIO_FACTORIO_BIN", raising=False)
    monkeypatch.delenv("AITORIO_FACTORIO_DATA", raising=False)
    assert data.find_binary() == binary
    assert data.find_installation() == install_data

    portable = tmp_path / "Portable Factorio"
    portable_data = portable / "data"
    portable_bin = portable / "bin/x64/factorio.exe"
    portable_data.mkdir(parents=True)
    portable_bin.parent.mkdir(parents=True)
    portable_bin.touch()
    monkeypatch.setenv("AITORIO_FACTORIO_BIN", str(portable_bin))
    assert data.find_binary() == portable_bin
    assert data.find_installation() == portable_data
    monkeypatch.setenv("AITORIO_FACTORIO_DATA", str(portable_data))
    monkeypatch.delenv("AITORIO_FACTORIO_BIN")
    assert data.find_installation() == portable_data
    assert data.find_binary() == portable_bin

    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.delenv("AITORIO_FACTORIO_USER_DATA", raising=False)
    assert data.factorio_user_data() == tmp_path / "Roaming/Factorio"


def test_dump_and_reader_share_the_custom_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    user_data = tmp_path / "User data"
    install_data = tmp_path / "game/data"
    dump = user_data / data.DUMP_RELATIVE_PATH
    write_json(install_data / "base/info.json", {"version": "2.1.25"})
    monkeypatch.setenv("AITORIO_FACTORIO_USER_DATA", str(user_data))
    monkeypatch.setattr(data, "find_binary", lambda: tmp_path / "game/factorio")
    monkeypatch.setattr(data, "find_installation", lambda: install_data)

    def factorio(command, **_kwargs):
        assert command[1:3] == ["--dump-data", "--config"]
        config = Path(command[3]).read_text(encoding="utf-8")
        assert f"write-data={user_data.as_posix()}\n" in config
        write_json(dump, {"fresh": True})
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(data.subprocess, "run", factorio)
    manifest = data.dump_data()
    assert manifest["dump_path"] == str(dump)
    assert manifest["game_version"] == "2.1.25"
    monkeypatch.setenv("AITORIO_FACTORIO_USER_DATA", str(tmp_path / "another profile"))
    assert data.load_dump() == {"fresh": True}

    monkeypatch.setenv("AITORIO_FACTORIO_USER_DATA", str(user_data))
    monkeypatch.setattr(data.subprocess, "run", lambda cmd, **_kw: CompletedProcess(cmd, 0, "", ""))
    with pytest.raises(data.DataError, match="did not update the dump"):
        data.dump_data()
