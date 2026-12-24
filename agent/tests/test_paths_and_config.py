"""The frozen-build path rules, and the config merge.

Everything here is a bug that only appears in the packaged .exe, which is precisely why
it needs unit tests: the packaged .exe is the one build nobody runs while developing.
Each test names the failure it prevents.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from remote_agent import paths
from remote_agent.__main__ import _config_sources, _load_config, _merge, _read_toml
from remote_agent.engine import facts


@pytest.fixture
def frozen(monkeypatch, tmp_path):
    """Pretend to be the frozen exe, with a bundle and a data directory."""
    bundle = tmp_path / "bundle"
    (bundle / "bin").mkdir(parents=True)
    (bundle / "bin" / "cloudflared.exe").write_bytes(b"stub")
    install = tmp_path / "install"
    install.mkdir()
    (install / "Nebula.exe").write_bytes(b"stub")
    local = tmp_path / "localappdata"
    local.mkdir()
    # Somewhere neutral: the fallbacks in `bundled_file` end at the working directory,
    # and the repo's own config.toml is in it when pytest runs from `agent/`.
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setattr(sys, "executable", str(install / "Nebula.exe"))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    data = local / "Nebula"
    data.mkdir()
    return bundle, install, data


# --- from source, nothing changes -------------------------------------------------


def test_from_source_everything_is_the_working_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.chdir(tmp_path)
    assert paths.data_dir() == tmp_path
    assert paths.bundle_dir() == tmp_path
    assert paths.data_file("remote_agent.sqlite") == tmp_path / "remote_agent.sqlite"


# --- frozen ------------------------------------------------------------------------


def test_frozen_separates_payload_from_state(frozen):
    """The install folder may be read-only (Program Files), so state cannot live there."""
    bundle, install, data = frozen
    assert paths.bundle_dir() == bundle
    assert paths.install_dir() == install
    assert paths.data_dir() == data


def test_the_data_directory_creates_itself(frozen, monkeypatch, tmp_path):
    """Nothing else will: on a first run there is no installer step that makes it."""
    fresh = tmp_path / "fresh-localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(fresh))
    assert not fresh.exists()
    assert paths.data_dir().is_dir()


def test_frozen_state_is_not_in_the_install_folder(frozen):
    _, install, _ = frozen
    for name in ("config.local.toml", "nebula_facts.txt", "remote_agent.sqlite"):
        assert paths.data_file(name).parent != install


def test_frozen_finds_the_bundled_binaries(frozen):
    """The failure this prevents: `Path("bin")` resolved against a working directory
    that is the Windows system directory, so the tunnel binary is simply not there."""
    bundle, _, _ = frozen
    assert paths.bin_dir() == bundle / "bin"
    assert paths.bundled_file("bin/cloudflared.exe") == bundle / "bin" / "cloudflared.exe"


def test_a_binary_beside_the_exe_wins_over_the_bundled_one(frozen):
    _, install, _ = frozen
    (install / "bin").mkdir()
    (install / "bin" / "ffmpeg.exe").write_bytes(b"newer")
    assert paths.bundled_file("bin/ffmpeg.exe") == install / "bin" / "ffmpeg.exe"


def test_an_absolute_path_in_config_is_honoured(frozen):
    assert paths.data_file("D:/somewhere/nebula.sqlite") == Path("D:/somewhere/nebula.sqlite")
    assert paths.bundled_file("D:/tools/cloudflared.exe") == Path("D:/tools/cloudflared.exe")


def test_an_unfound_bare_name_is_left_for_PATH(frozen):
    """`cloudflared_path = "cloudflared"` must stay a PATH lookup, not become a
    non-existent absolute path."""
    assert paths.bundled_file("cloudflared") == Path("cloudflared")


def test_the_facts_file_defaults_to_the_data_directory(frozen):
    _, _, data = frozen
    assert facts.default_path() == data / facts.FILENAME


def test_frozen_config_sources_are_bundle_then_data(frozen):
    bundle, _, data = frozen
    (bundle / "config.toml").write_text("[store]\ndb_path = 'x.sqlite'\n", encoding="utf-8")
    base, local = _config_sources()
    assert base == bundle / "config.toml"
    assert local == data / "config.local.toml"


# --- the merge ---------------------------------------------------------------------


def test_overrides_merge_rather_than_replace(frozen):
    """The regression this pins.

    The Settings tab writes only the keys it changed. When `_load_config` returned
    config.local.toml INSTEAD of config.toml, saving one setting meant the next start
    booted with only that setting — no ports, no model names, no store path.
    """
    bundle, _, data = frozen
    (bundle / "config.toml").write_text(
        "[server]\nport = 8765\nhost = '127.0.0.1'\n"
        "[stt]\nmodel = 'tiny'\n",
        encoding="utf-8",
    )
    (data / "config.local.toml").write_text("[stt]\nmodel = 'base'\n", encoding="utf-8")

    cfg = _load_config()
    assert cfg["stt"]["model"] == "base", "the override must win"
    assert cfg["server"]["port"] == 8765, "and everything else must survive"
    assert cfg["server"]["host"] == "127.0.0.1"


def test_merge_does_not_mutate_the_base():
    base = {"a": {"x": 1}}
    _merge(base, {"a": {"x": 2}})
    assert base == {"a": {"x": 1}}


def test_a_broken_override_is_ignored_not_fatal(frozen, caplog):
    """A hand-edited file with a typo must not stop the agent booting."""
    bundle, _, data = frozen
    (bundle / "config.toml").write_text("[server]\nport = 8765\n", encoding="utf-8")
    (data / "config.local.toml").write_text("[server\nport = ", encoding="utf-8")
    assert _load_config()["server"]["port"] == 8765


def test_missing_config_says_where_it_looked(frozen):
    with pytest.raises(SystemExit) as excinfo:
        _load_config()
    assert "config.toml" in str(excinfo.value)


def test_read_toml_of_a_missing_file_is_empty(tmp_path):
    assert _read_toml(tmp_path / "nope.toml") == {}


# --- a busy control port ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_busy_port_is_reported_as_a_setting_not_a_crash(monkeypatch):
    """Port 8080 is a popular default and Windows reports a busy one as WinError 10013,
    'forbidden by its access permissions' — which reads as a privileges problem and sends
    people looking for an administrator prompt that would not help."""
    from remote_agent.transport import control as control_module

    async def refuse(*args, **kwargs):
        raise OSError(13, "error while attempting to bind on address ('0.0.0.0', 8080)")

    monkeypatch.setattr(control_module, "serve", refuse)
    server = object.__new__(control_module.ControlServer)
    server.port = 8080
    server._handler = None

    with pytest.raises(control_module.PortUnavailable) as excinfo:
        await control_module.ControlServer.start(server)

    message = str(excinfo.value)
    assert "8080" in message
    assert "already using it" in message, "it must say WHY"
    assert "Settings" in message and "config.local.toml" in message, "and what to do"
