"""Choosing a browser on Windows, where the registry names installations unpredictably."""

from __future__ import annotations

import pytest

from eve import browser


def test_names_are_recognised_from_any_spelling():
    assert browser.name_for("Firefox-308046B0AF4A39CB") == "firefox"
    assert browser.name_for("Mozilla Firefox") == "firefox"
    assert browser.name_for("Google Chrome") == "chrome"
    assert browser.name_for("C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe"
                            ) == "edge"
    assert browser.name_for("Brave Software") == "brave"
    assert browser.name_for("SeaMonkey") is None


def test_executables_are_extracted_from_every_command_shape():
    assert browser.exe_from_command(
        '"C:\\Program Files\\Mozilla Firefox\\firefox.exe" --url \'%1\'') == \
        "C:\\Program Files\\Mozilla Firefox\\firefox.exe"
    assert browser.exe_from_command(
        "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe %1") == \
        "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"
    assert browser.exe_from_command('"C:\\x\\brave.exe"') == "C:\\x\\brave.exe"
    assert browser.exe_from_command("%1") == ""          # a placeholder is not a browser
    assert browser.exe_from_command('"%1"') == ""
    assert browser.exe_from_command("") == ""
    assert browser.exe_from_command(None) == ""
    assert browser.exe_from_command(
        '"C:\\Windows\\explorer.exe" "%1"') == "C:\\Windows\\explorer.exe"


def test_the_per_installation_registry_name_still_finds_firefox():
    """The bug this module exists for: the key is Firefox-308046B0AF4A39CB, not firefox."""
    entries = {
        "Firefox-308046B0AF4A39CB": '"C:\\Program Files\\Mozilla Firefox\\firefox.exe" --url \'%1\'',
        "Google Chrome": 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe -- "%1"',
        "IEXPLORE.EXE": "C:\\progra~2\\Internet Explorer\\iexplore.exe -NoHome",
        "Something Odd": "%1",
    }
    found = browser.from_registry(entries)
    assert found["firefox"].endswith("firefox.exe")
    assert found["chrome"].endswith("chrome.exe")
    assert "something odd" not in found.values()
    assert "%1" not in "".join(found.values())


def test_install_folders_are_searched_with_the_callers_environment(tmp_path):
    (tmp_path / "Mozilla Firefox").mkdir()
    (tmp_path / "Mozilla Firefox" / "firefox.exe").write_bytes(b"MZ")
    found = browser.from_paths({"ProgramFiles": str(tmp_path), "ProgramFiles(x86)": str(tmp_path),
                                "LOCALAPPDATA": str(tmp_path)})
    assert found.get("firefox") == str(tmp_path / "Mozilla Firefox" / "firefox.exe")


def test_auto_order_prefers_the_browser_the_3d_world_wants(monkeypatch):
    monkeypatch.setattr(browser, "installed", lambda prefer_registry=True: {
        "firefox": r"C:\firefox.exe", "edge": r"C:\msedge.exe", "chrome": r"C:\chrome.exe"})
    assert browser.resolve("auto")[0] == r"C:\firefox.exe"
    assert browser.resolve("")[0] == r"C:\firefox.exe"
    assert browser.resolve("chrome")[0] == r"C:\chrome.exe"
    assert browser.resolve("edge")[0] == r"C:\msedge.exe"
    missing = browser.resolve("safari")
    assert missing[0] is None and "chrome, edge, firefox" in missing[1]
    assert browser.resolve("none") == (None, "not opening a page")


def test_open_url_hands_the_page_to_the_chosen_executable(monkeypatch):
    monkeypatch.setattr(browser, "installed", lambda prefer_registry=True:
                        {"firefox": r"C:\Program Files\Mozilla Firefox\firefox.exe"})
    calls = []
    opened, how = browser.open_url("http://127.0.0.1:8790/", "firefox", run=calls.append)
    assert opened is True and "firefox" in how
    assert calls == [[r"C:\Program Files\Mozilla Firefox\firefox.exe", "http://127.0.0.1:8790/"]]


def test_a_failing_launch_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(browser, "installed", lambda prefer_registry=True:
                        {"firefox": r"C:\firefox.exe"})

    def explode(argv):
        raise OSError("access denied")

    opened, how = browser.open_url("http://x/", "firefox", run=explode)
    assert opened is False and "failed to start" in how


def test_the_system_default_is_the_last_resort(monkeypatch):
    monkeypatch.setattr(browser, "installed", lambda prefer_registry=True: {})
    started = []
    monkeypatch.setattr(browser.os, "startfile", lambda path: started.append(path))
    opened, how = browser.open_url("http://x/", "firefox", run=lambda argv: None)
    assert opened is True and started == ["http://x/"]
    assert "default" in how


def test_this_machine_can_be_pointed_at_firefox():
    found = browser.installed()
    if "firefox" not in found:
        pytest.skip("no Firefox on this machine")
    path = browser.resolve("firefox")[0]
    assert path and browser.Path(path).is_file()
