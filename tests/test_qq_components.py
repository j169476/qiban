import hashlib

import pytest

from companion_core.errors import AssistantError
from companion_qq import native_resources
from qiban import desktop_qq_components as components


def test_imports_only_verified_program_files_and_keeps_working_copy(tmp_path, monkeypatch):
    names = {"node.exe": b"node", "QQNT.dll": b"adapter", "client.bin": b"client"}
    lock = {"qq": "test-version", "node": "test-node", "files": [
        {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in names.items()]}
    for module in (components, native_resources):
        monkeypatch.setattr(module, "runtime_lock", lambda: lock)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path/"user"))
    installed, support = tmp_path/"installed", tmp_path/"support"
    app = installed/"versions"/"test-version"/"resources"/"app"
    app.mkdir(parents=True)
    support.mkdir()
    for name in components.SUPPORT_FILES:
        (support/name).write_bytes(names[name])
    (app/"client.bin").write_bytes(b"broken")
    (installed/"unrelated.db").write_bytes(b"ignored")
    with pytest.raises(AssistantError):
        components.import_local(installed, support)
    assert not components.user_runtime().exists()
    (app/"client.bin").write_bytes(names["client.bin"])
    assert components.import_local(installed, support)["files"] == 3
    target = components.runtime_path(tmp_path/"unbundled")
    assert {p.name: p.read_bytes() for p in target.iterdir()} == names
    (app/"client.bin").unlink()
    assert components.import_local(installed, support)["files"] == 3
    assert components.runtime_path(support) == support
