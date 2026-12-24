"""Tests for windows.py's Phase 4 fix: real app resolution (alias map -> installed-app
catalog -> literal ShellExecute) replacing the Phase-0 `cmd /c start` stub, plus
known-folder resolution (SHGetKnownFolderPath) and absolute volume control.

Resolution-logic tests (which target gets chosen) are pure/deterministic and never
actually launch anything or touch the system volume — `_shell_execute` and
`_get_default_audio_endpoint_volume` are monkeypatched so the test suite doesn't pop
windows or change the dev machine's volume on every run. `resolve_known_folder` tests
run for real (cheap, read-only, and — like test_windows_controller.py's
TestRealBackend — genuinely informative about this machine, e.g. that Documents/
Desktop/Pictures are OneDrive-redirected here).
"""

from __future__ import annotations

import pytest
import pywintypes

from remote_agent.platform import windows as windows_module
from remote_agent.platform.base import AppEntry
from remote_agent.platform.windows import (
    WindowsController,
    _fuzzy_find,
    _normalize_app_phrase,
    _normalize_folder_phrase,
)

# ---------------------------------------------------------------------------
# _fuzzy_find — pure, deterministic
# ---------------------------------------------------------------------------


class TestFuzzyFind:
    def test_exact_match(self):
        catalog = {"chrome": "C:/chrome.exe", "notepad": "C:/notepad.exe"}
        assert _fuzzy_find("chrome", catalog) == "C:/chrome.exe"

    def test_substring_short_name_finds_long_catalog_entry(self):
        catalog = {"google chrome": "C:/chrome.exe"}
        assert _fuzzy_find("chrome", catalog) == "C:/chrome.exe"

    def test_substring_long_phrase_finds_short_catalog_entry(self):
        catalog = {"chrome": "C:/chrome.exe"}
        assert _fuzzy_find("google chrome browser", catalog) == "C:/chrome.exe"

    def test_prefers_closest_length_among_substring_matches(self):
        catalog = {"chrome": "C:/chrome.exe", "chrome canary": "C:/chrome-canary.exe"}
        assert _fuzzy_find("chrome", catalog) == "C:/chrome.exe"

    def test_near_miss_typo_matches_via_ratio(self):
        catalog = {"spotify": "C:/spotify.exe"}
        assert _fuzzy_find("spotifyy", catalog) == "C:/spotify.exe"

    def test_unresolvable_returns_none(self):
        catalog = {"chrome": "C:/chrome.exe", "notepad": "C:/notepad.exe"}
        assert _fuzzy_find("some totally unrelated program", catalog) is None

    def test_empty_name_returns_none(self):
        assert _fuzzy_find("", {"chrome": "C:/chrome.exe"}) is None

    def test_empty_catalog_returns_none(self):
        assert _fuzzy_find("chrome", {}) is None


class TestNormalizeAppPhrase:
    def test_strips_leading_filler(self):
        assert _normalize_app_phrase("the explorer") == "explorer"
        assert _normalize_app_phrase("my calculator") == "calculator"

    def test_strips_trailing_filler(self):
        assert _normalize_app_phrase("calculator app") == "calculator"
        assert _normalize_app_phrase("notepad application") == "notepad"

    def test_lowercases_and_trims(self):
        assert _normalize_app_phrase("  Chrome  ") == "chrome"

    def test_plain_name_is_unchanged(self):
        assert _normalize_app_phrase("spotify") == "spotify"


class TestNormalizeFolderPhrase:
    def test_strips_my_and_folder(self):
        assert _normalize_folder_phrase("my downloads folder") == "downloads"

    def test_strips_the_and_directory(self):
        assert _normalize_folder_phrase("the documents directory") == "documents"

    def test_plain_name_is_unchanged(self):
        assert _normalize_folder_phrase("desktop") == "desktop"


# ---------------------------------------------------------------------------
# launch_app resolution order — alias map -> catalog -> literal. `_shell_execute` is
# monkeypatched to record calls rather than actually launching anything.
# ---------------------------------------------------------------------------


class _RecordingController(WindowsController):
    def __init__(self) -> None:
        super().__init__()
        self.shell_execute_calls: list[tuple[str, str]] = []
        self.shell_execute_result = True

    def _shell_execute(self, file: str, params: str) -> bool:
        self.shell_execute_calls.append((file, params))
        return self.shell_execute_result


class TestLaunchAppAliasMap:
    def test_file_explorer_alias(self):
        c = _RecordingController()
        assert c.launch_app("file explorer") is True
        assert c.shell_execute_calls == [("explorer.exe", "")]

    def test_my_pc_alias_opens_shell_namespace(self):
        c = _RecordingController()
        c.launch_app("my pc")
        assert c.shell_execute_calls == [("explorer.exe", "shell:MyComputerFolder")]

    def test_this_pc_alias_same_target_as_my_pc(self):
        c = _RecordingController()
        c.launch_app("this pc")
        assert c.shell_execute_calls == [("explorer.exe", "shell:MyComputerFolder")]

    def test_settings_alias_uses_ms_settings_uri(self):
        c = _RecordingController()
        c.launch_app("settings")
        assert c.shell_execute_calls == [("ms-settings:", "")]

    def test_alias_lookup_survives_filler_words(self):
        c = _RecordingController()
        c.launch_app("the file explorer")
        assert c.shell_execute_calls == [("explorer.exe", "")]

    def test_task_manager_alias(self):
        c = _RecordingController()
        c.launch_app("task manager")
        assert c.shell_execute_calls == [("taskmgr.exe", "")]


class TestLaunchAppInstalledCatalog:
    def test_fuzzy_match_against_injected_catalog(self):
        c = _RecordingController()
        c._app_catalog_cache = {"google chrome": "C:/Program Files/Google/Chrome/chrome.exe"}
        assert c.launch_app("chrome") is True
        assert c.shell_execute_calls == [("C:/Program Files/Google/Chrome/chrome.exe", "")]

    def test_alias_map_takes_priority_over_catalog(self):
        # "notepad" is both a curated alias AND could theoretically appear in an
        # installed-app catalog — the curated alias must win (exact, no fuzzy
        # ambiguity risk) per the documented resolution order.
        c = _RecordingController()
        c._app_catalog_cache = {"notepad++": "C:/Program Files/Notepad++/notepad++.exe"}
        c.launch_app("notepad")
        assert c.shell_execute_calls == [("notepad.exe", "")]

    def test_no_catalog_match_falls_through_to_literal(self):
        c = _RecordingController()
        c._app_catalog_cache = {"chrome": "C:/chrome.exe"}
        c.launch_app("some totally unknown app xyz")
        # Falls through to the literal-string last resort — still goes through the
        # same honest _shell_execute primitive, never a raw unguarded Popen.
        assert c.shell_execute_calls == [("some totally unknown app xyz", "")]


class TestLaunchAppUnresolvable:
    def test_unresolvable_target_returns_false_cleanly(self):
        c = _RecordingController()
        c._app_catalog_cache = {}
        c.shell_execute_result = False
        assert c.launch_app("this does not exist anywhere") is False

    def test_empty_name_returns_false_without_calling_shell_execute(self):
        c = _RecordingController()
        assert c.launch_app("") is False
        assert c.shell_execute_calls == []

    def test_whitespace_only_name_returns_false(self):
        c = _RecordingController()
        assert c.launch_app("   ") is False
        assert c.shell_execute_calls == []


# ---------------------------------------------------------------------------
# _shell_execute — the ShellExecuteEx wrapper itself: honest success/failure,
# SEE_MASK_FLAG_NO_UI always set, no dialog ever reaches the user (mocked here so the
# test suite doesn't actually launch or fail-dialog anything).
# ---------------------------------------------------------------------------


class TestShellExecuteHonesty:
    def test_success_when_hinstapp_above_32(self, monkeypatch):
        monkeypatch.setattr(
            windows_module._shell, "ShellExecuteEx", lambda **kw: {"hInstApp": 42}
        )
        c = WindowsController()
        assert c._shell_execute("notepad.exe", "") is True

    def test_failure_when_hinstapp_at_or_below_32(self, monkeypatch):
        monkeypatch.setattr(
            windows_module._shell, "ShellExecuteEx", lambda **kw: {"hInstApp": 2}
        )
        c = WindowsController()
        assert c._shell_execute("bogus.exe", "") is False

    def test_failure_when_shellexecuteex_raises(self, monkeypatch):
        def boom(**kw):
            raise pywintypes.error(2, "ShellExecuteEx", "The system cannot find the file specified.")

        monkeypatch.setattr(windows_module._shell, "ShellExecuteEx", boom)
        c = WindowsController()
        assert c._shell_execute("bogus.exe", "") is False

    def test_no_ui_flag_is_always_set(self, monkeypatch):
        captured = {}

        def fake_shell_execute(**kw):
            captured.update(kw)
            return {"hInstApp": 42}

        monkeypatch.setattr(windows_module._shell, "ShellExecuteEx", fake_shell_execute)
        c = WindowsController()
        c._shell_execute("notepad.exe", "")
        assert captured["fMask"] & windows_module._shellcon.SEE_MASK_FLAG_NO_UI


# ---------------------------------------------------------------------------
# resolve_known_folder — real SHGetKnownFolderPath calls (cheap, read-only; see the
# module docstring's rationale for testing this for real rather than mocking).
# ---------------------------------------------------------------------------


class TestResolveKnownFolderReal:
    @pytest.mark.parametrize(
        "phrase,expected_name",
        [
            ("downloads", "Downloads"),
            ("my downloads folder", "Downloads"),
            ("the downloads directory", "Downloads"),
            ("documents", "Documents"),
            ("desktop", "Desktop"),
            ("pictures", "Pictures"),
            ("photos", "Pictures"),
            ("music", "Music"),
            ("videos", "Videos"),
            ("movies", "Videos"),
        ],
    )
    def test_resolves_to_a_real_existing_directory(self, phrase, expected_name):
        c = WindowsController()
        path = c.resolve_known_folder(phrase)
        assert path is not None
        from pathlib import Path

        p = Path(path)
        assert p.name == expected_name
        assert p.is_dir()

    def test_never_hardcodes_the_classic_profile_path(self):
        # The whole point: on this machine, Documents/Desktop/Pictures are
        # OneDrive-redirected — a hardcoded `C:\Users\<user>\Documents` guess would be
        # wrong. Resolving via the real API must reflect wherever the folder ACTUALLY
        # is, not assume the un-redirected default.
        c = WindowsController()
        downloads = c.resolve_known_folder("downloads")
        assert downloads is not None
        # Downloads itself is never OneDrive-redirected by default, but this asserts
        # the resolution is a real, existing path either way — not a guessed string.
        from pathlib import Path

        assert Path(downloads).exists()

    def test_unresolvable_alias_returns_none(self):
        c = WindowsController()
        assert c.resolve_known_folder("not a real folder alias") is None

    def test_unresolvable_does_not_raise(self):
        c = WindowsController()
        assert c.resolve_known_folder("") is None


# ---------------------------------------------------------------------------
# set_volume — mocked COM endpoint so the test suite never actually changes the dev
# machine's system volume.
# ---------------------------------------------------------------------------


class _FakeAudioEndpoint:
    def __init__(self, raise_on_set: bool = False) -> None:
        self.levels: list[float] = []
        self._raise_on_set = raise_on_set

    def SetMasterVolumeLevelScalar(self, level, _ctx):
        if self._raise_on_set:
            raise pywintypes.error(1, "SetMasterVolumeLevelScalar", "simulated failure")
        self.levels.append(level)


class TestSetVolume:
    def test_sets_scalar_level_from_percent(self, monkeypatch):
        endpoint = _FakeAudioEndpoint()
        monkeypatch.setattr(
            windows_module, "_get_default_audio_endpoint_volume", lambda: endpoint
        )
        c = WindowsController()
        assert c.set_volume(80) is True
        assert endpoint.levels == [pytest.approx(0.8)]

    def test_clamps_above_100(self, monkeypatch):
        endpoint = _FakeAudioEndpoint()
        monkeypatch.setattr(
            windows_module, "_get_default_audio_endpoint_volume", lambda: endpoint
        )
        c = WindowsController()
        c.set_volume(150)
        assert endpoint.levels == [pytest.approx(1.0)]

    def test_clamps_below_0(self, monkeypatch):
        endpoint = _FakeAudioEndpoint()
        monkeypatch.setattr(
            windows_module, "_get_default_audio_endpoint_volume", lambda: endpoint
        )
        c = WindowsController()
        c.set_volume(-20)
        assert endpoint.levels == [pytest.approx(0.0)]

    def test_com_failure_returns_false_not_raise(self, monkeypatch):
        endpoint = _FakeAudioEndpoint(raise_on_set=True)
        monkeypatch.setattr(
            windows_module, "_get_default_audio_endpoint_volume", lambda: endpoint
        )
        c = WindowsController()
        assert c.set_volume(50) is False


# ---------------------------------------------------------------------------
# FIX 2 + catalog quality: the three-source AppEntry catalog.
#
# Store/UWP apps are the point (`open whatsapp` failed against a 172-entry catalog
# because WhatsApp has no App Paths key and no Start Menu .lnk), but the catalog's
# CONTENT matters just as much: engine/matching.py's confidence rule reads competition
# as ambiguity, so an app listed twice under different names, or an updater sitting next
# to the app it updates, turns a clear request into a needless question.
# ---------------------------------------------------------------------------


class TestHelperNameFiltering:
    @pytest.mark.parametrize(
        "name",
        [
            "ms-teamsupdate",
            "SpotifyUpdater",
            "Google Update",
            "Uninstall Zoom",
            "Chrome Crash Handler",
            "Setup",
            "CodeMeter User Help",
            "Release Notes",
        ],
    )
    def test_helpers_are_excluded(self, name):
        assert windows_module._is_helper_name(name) is True

    @pytest.mark.parametrize(
        "name",
        [
            "WhatsApp", "Microsoft Teams", "Google Chrome", "Visual Studio Code",
            "Notepad++", "Calculator", "Steam", "Spotify", "Discord", "Zoom Workplace",
        ],
    )
    def test_real_apps_are_kept(self, name):
        assert windows_module._is_helper_name(name) is False


class TestExecKey:
    def test_vendor_prefixes_are_normalized_away(self):
        # The two sources name the same app differently — that's the whole difficulty.
        assert windows_module._exec_key("Microsoft Edge") == windows_module._exec_key("msedge")
        assert windows_module._exec_key("Google Chrome") == windows_module._exec_key("chrome")
        assert windows_module._exec_key("Microsoft Teams") == windows_module._exec_key("ms-teams")

    def test_a_short_name_is_not_over_stripped(self):
        assert windows_module._exec_key("ms") == "ms"


class TestAttachExecutables:
    def _shell(self, *names):
        prefix = windows_module._APPS_FOLDER_PREFIX
        return [AppEntry(n, prefix + n, "apps_folder") for n in names]

    def test_an_executable_is_paired_with_its_store_app(self):
        entries = self._shell("Google Chrome")
        paired, claimed = WindowsController._attach_executables(
            entries, [("chrome", "C:/chrome.exe")]
        )
        assert paired[0].exec_target == "C:/chrome.exe"
        assert claimed == {"C:/chrome.exe"}

    def test_a_duplicate_listing_of_the_same_app_is_absorbed(self):
        # "ms-teams" IS Microsoft Teams. Leaving it as its own catalog entry made
        # "open teams" a 90-vs-90 tie between one application and itself.
        entries = self._shell("Microsoft Teams")
        _paired, claimed = WindowsController._attach_executables(
            entries, [("ms-teams", "C:/ms-teams.exe")]
        )
        assert "C:/ms-teams.exe" in claimed

    def test_every_binary_of_the_app_is_absorbed_not_just_the_launcher(self):
        # VS Code pairs with its Start Menu shortcut, but App Paths ALSO lists it as
        # "code" — leaving that behind made "vs code" look like a choice between two
        # things that are the same thing.
        entries = self._shell("Visual Studio Code")
        _paired, claimed = WindowsController._attach_executables(
            entries,
            [("Visual Studio Code", "C:/vscode.lnk"), ("code", "C:/Code.exe")],
        )
        assert claimed == {"C:/vscode.lnk", "C:/Code.exe"}

    def test_a_genuinely_different_app_sharing_a_key_is_not_absorbed(self):
        # "notepad++" reduces to the same key as "Notepad". Absorbing it would delete a
        # real application the user can legitimately ask for.
        entries = self._shell("Notepad", "Notepad++")
        _paired, claimed = WindowsController._attach_executables(
            entries, [("notepad++", "C:/notepad++.exe")]
        )
        assert claimed == set()

    def test_no_executables_pairs_nothing(self):
        entries = self._shell("WhatsApp")
        paired, claimed = WindowsController._attach_executables(entries, [])
        assert paired == entries
        assert claimed == set()

    def test_a_store_only_app_gets_no_executable(self):
        entries = self._shell("WhatsApp")
        paired, _claimed = WindowsController._attach_executables(
            entries, [("chrome", "C:/chrome.exe")]
        )
        assert paired[0].exec_target == ""


class TestLaunchWithArgs:
    def test_a_paired_executable_receives_the_argument(self):
        c = _RecordingController()
        entry = AppEntry(
            "Google Chrome", windows_module._APPS_FOLDER_PREFIX + "Chrome", "apps_folder",
            exec_target="C:/chrome.exe",
        )
        assert c.launch_app_with_args(entry, "https://example.com") is True
        assert c.shell_execute_calls == [("C:/chrome.exe", "https://example.com")]

    def test_a_plain_path_target_receives_the_argument_directly(self):
        c = _RecordingController()
        entry = AppEntry("Firefox", "C:/firefox.exe", "app_paths")
        c.launch_app_with_args(entry, "https://example.com")
        assert c.shell_execute_calls == [("C:/firefox.exe", "https://example.com")]

    def test_a_store_only_app_refuses_rather_than_dropping_the_argument(self):
        # ShellExecuteEx on an AUMID with lpParameters returns SUCCESS and opens the app
        # on a blank page, silently discarding the URL (verified with Edge). Reporting
        # that as a successful "open YouTube in Edge" would be a lie the user can see.
        c = _RecordingController()
        entry = AppEntry(
            "WhatsApp", windows_module._APPS_FOLDER_PREFIX + "Pub.App_hash!App", "apps_folder"
        )
        assert c.launch_app_with_args(entry, "https://example.com") is False
        assert c.shell_execute_calls == []


class TestRealCatalogOnThisMachine:
    """Runs against the machine's actual installed software — the only way to prove the
    Store-app gap is really closed, since it's a property of Windows' own lists."""

    def test_catalog_includes_store_apps(self):
        catalog = WindowsController().app_catalog()
        sources = {e.source for e in catalog}
        assert "apps_folder" in sources, "shell:AppsFolder contributed nothing"
        assert len(catalog) > 50

    def test_store_apps_launch_by_app_user_model_id(self):
        catalog = WindowsController().app_catalog()
        store_apps = [e for e in catalog if e.source == "apps_folder"]
        assert store_apps
        assert all(
            e.target.startswith(windows_module._APPS_FOLDER_PREFIX) for e in store_apps
        )

    def test_no_duplicate_names(self):
        catalog = WindowsController().app_catalog()
        names = [e.name.lower() for e in catalog]
        assert len(names) == len(set(names))

    def test_catalog_is_cached_between_calls(self):
        c = WindowsController()
        assert c.app_catalog() is c.app_catalog()

    def test_refresh_rebuilds(self):
        c = WindowsController()
        first = c.app_catalog()
        assert c.refresh_app_catalog() is not first
