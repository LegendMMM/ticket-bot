from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import json
import re
from types import SimpleNamespace

import pytest

from miramar_bot import browser


@pytest.fixture(autouse=True)
def no_real_browser_or_network(monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("Multi-browser tests must not connect to or launch a real browser")

    monkeypatch.setattr(browser.socket, "create_connection", forbidden)
    monkeypatch.setattr(browser.subprocess, "Popen", forbidden)
    monkeypatch.setattr(browser.subprocess, "run", forbidden)
    monkeypatch.setattr("playwright.sync_api.sync_playwright", forbidden)


@pytest.fixture
def local_paths(tmp_path, monkeypatch):
    directory = tmp_path / "ticket-bot"
    executable = tmp_path / "chrome.exe"
    executable.write_text("not executed", encoding="utf-8")
    monkeypatch.setattr(browser, "app_data_dir", lambda: directory)
    monkeypatch.setattr(browser, "chrome_candidates", lambda: [executable])
    return directory, executable


def test_default_profile_is_preserved_and_all_task_profiles_are_distinct(local_paths):
    directory, _ = local_paths
    assert browser.profile_dir() == directory / "miramar-chrome-debug-profile"
    assert browser.profile_dir(9444) == browser.profile_dir()
    profiles = [browser.profile_dir(port) for port in range(19444, 19544)]
    assert len(set(profiles)) == 100
    assert browser.profile_dir() not in profiles
    assert all(profile.parent == directory for profile in profiles)
    assert profiles[0].name == "miramar-chrome-debug-profile-19444"
    assert profiles[-1].name == "miramar-chrome-debug-profile-19543"
    assert not directory.exists()


@pytest.mark.parametrize("port", [9222, 9333, 9443, 9445, 19443, 19544, 65536, -1, 0, True, 19444.0, "19444", None])
def test_unapproved_ports_fail_before_any_side_effect(port):
    for operation in (browser.profile_dir, browser.port_is_open, browser.verify_managed_browser,
                      browser.launch_browser, browser._reset_restored_browser_page, browser.ManagedBrowser):
        with pytest.raises(browser.BrowserError):
            operation(port)


def test_adapter_settings_are_local_immutable_and_do_not_change_module_defaults():
    first = browser.ManagedBrowser(19444)
    second = browser.ManagedBrowser(19543)
    original = browser.ManagedBrowser()
    assert (first.CDP_PORT, first.CDP_URL) == (19444, "http://127.0.0.1:19444")
    assert (second.CDP_PORT, second.CDP_URL) == (19543, "http://127.0.0.1:19543")
    assert (original.CDP_PORT, original.CDP_URL) == (9444, "http://127.0.0.1:9444")
    assert (browser.CDP_PORT, browser.CDP_URL) == (9444, "http://127.0.0.1:9444")
    with pytest.raises(FrozenInstanceError):
        first.port = 9222


def test_default_adapter_preserves_argument_free_monkeypatches(monkeypatch):
    calls = []
    monkeypatch.setattr(browser, "launch_browser", lambda: calls.append("launch") or "opened")
    monkeypatch.setattr(browser, "verify_managed_browser", lambda: calls.append("verify"))
    adapter = browser.ManagedBrowser()
    assert adapter.launch_browser() == "opened"
    adapter.verify_managed_browser()
    assert calls == ["launch", "verify"]


def test_adapter_delegates_only_its_own_port(monkeypatch):
    calls = []
    monkeypatch.setattr(browser, "launch_browser", lambda port=9444: calls.append(("launch", port)) or "opened")
    monkeypatch.setattr(browser, "verify_managed_browser", lambda port=9444: calls.append(("verify", port)))
    first, second = browser.ManagedBrowser(19444), browser.ManagedBrowser(19445)
    first.launch_browser()
    second.verify_managed_browser()
    second.launch_browser()
    first.verify_managed_browser()
    assert calls == [("launch", 19444), ("verify", 19445), ("launch", 19445), ("verify", 19444)]
    assert browser.CDP_PORT == 9444


@pytest.mark.parametrize("port", [9444, 19444, 19543])
def test_port_probe_uses_only_requested_loopback_port(monkeypatch, port):
    calls = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

    def connect(address, timeout):
        calls.append((address, timeout))
        return Connection()

    monkeypatch.setattr(browser.socket, "create_connection", connect)
    assert browser.port_is_open(port)
    assert calls == [(("127.0.0.1", port), 0.3)]


def test_process_validation_requires_both_exact_task_port_and_profile(local_paths):
    _, executable = local_paths
    evidence = {"ExecutablePath": str(executable), "Addresses": ["127.0.0.1"]}
    first_args = [str(executable), "--remote-debugging-port=19444", f"--user-data-dir={browser.profile_dir(19444)}"]
    browser._validate_managed_process(evidence, first_args, port=19444)
    with pytest.raises(browser.BrowserError, match="參數"):
        browser._validate_managed_process(evidence, first_args, port=19445)
    for other_profile in (browser.profile_dir(), browser.profile_dir(19445)):
        with pytest.raises(browser.BrowserError, match="個人資料"):
            browser._validate_managed_process(evidence, first_args[:-1] + [f"--user-data-dir={other_profile}"], port=19444)
    with pytest.raises(browser.BrowserError, match="參數"):
        browser._validate_managed_process(evidence, first_args + ["--remote-debugging-port=19445"], port=19444)
    with pytest.raises(browser.BrowserError, match="僅限本機"):
        browser._validate_managed_process({**evidence, "Addresses": ["0.0.0.0"]}, first_args, port=19444)
    with pytest.raises(browser.BrowserError, match="未確認"):
        browser._validate_managed_process({**evidence, "ExecutablePath": str(executable.parent / "untrusted.exe")}, first_args, port=19444)


@pytest.mark.parametrize("requested_port,actual_port", [(19444, 19444), (19445, 19444)])
def test_verification_queries_requested_listener_and_rejects_other_profile(local_paths, monkeypatch, requested_port, actual_port):
    _, executable = local_paths
    queried = []
    monkeypatch.setattr(browser, "port_is_open", lambda port=9444: port == requested_port)
    monkeypatch.setattr(browser, "_command_line_args", lambda command_line, port=9444: json.loads(command_line))

    def run(command, **kwargs):
        match = re.search(r"Get-NetTCPConnection -LocalPort ([0-9]+) -State", command[-1])
        queried.append(int(match[1]))
        assert kwargs["check"]
        assert kwargs["creationflags"] == browser.subprocess.CREATE_NO_WINDOW
        return SimpleNamespace(stdout=json.dumps({
            "ExecutablePath": str(executable), "Addresses": ["127.0.0.1"],
            "CommandLine": json.dumps([str(executable), f"--remote-debugging-port={actual_port}",
                                        f"--user-data-dir={browser.profile_dir(actual_port)}"]),
        }))

    monkeypatch.setattr(browser.subprocess, "run", run)
    if requested_port == actual_port:
        browser.verify_managed_browser(requested_port)
    else:
        with pytest.raises(browser.BrowserError):
            browser.verify_managed_browser(requested_port)
    assert queried == [requested_port]


def test_occupied_task_port_never_launches_or_resets_existing_browser(monkeypatch):
    calls = []
    monkeypatch.setattr(browser, "port_is_open", lambda port=9444: True)
    monkeypatch.setattr(browser, "verify_managed_browser", lambda port=9444: calls.append(port))
    monkeypatch.setattr(browser, "_reset_restored_browser_page", lambda port=9444: pytest.fail("existing browser must not be reset"))
    browser.launch_browser(19444)
    assert calls == [19444]


def test_unknown_occupied_task_port_fails_without_launch(monkeypatch):
    monkeypatch.setattr(browser, "port_is_open", lambda port=9444: True)

    def reject(port=9444):
        raise browser.BrowserError(f"{port} unmanaged")

    monkeypatch.setattr(browser, "verify_managed_browser", reject)
    with pytest.raises(browser.BrowserError, match="19444 unmanaged"):
        browser.launch_browser(19444)


def test_concurrent_launches_keep_port_profile_and_reset_isolated(local_paths, monkeypatch):
    _, executable = local_paths
    probes, launches, verified, resets = {}, [], [], []

    def is_open(port=9444):
        probes[port] = probes.get(port, 0) + 1
        return probes[port] > 1

    monkeypatch.setattr(browser, "port_is_open", is_open)
    monkeypatch.setattr(browser, "verify_managed_browser", lambda port=9444: verified.append(port))
    monkeypatch.setattr(browser, "_reset_restored_browser_page", lambda port=9444: resets.append(port))
    monkeypatch.setattr(browser.subprocess, "Popen", lambda command, **kwargs: launches.append((command, kwargs)))
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(browser.ManagedBrowser(port).launch_browser) for port in (19444, 19445)]
        for future in futures:
            assert "專用 Chrome 已開啟" in future.result(timeout=2)
    assert sorted(verified) == sorted(resets) == [19444, 19445]
    assert len(launches) == 2
    for command, kwargs in launches:
        port = int(next(arg.partition("=")[2] for arg in command if arg.startswith("--remote-debugging-port=")))
        assert command[0] == str(executable)
        assert f"--user-data-dir={browser.profile_dir(port)}" in command
        assert "--remote-debugging-address=127.0.0.1" in command
        assert command[-1] == browser.HOME_URL
        assert not kwargs.get("shell")
        assert browser.profile_dir(port).is_dir()
    assert not browser.profile_dir().exists()
    assert (browser.CDP_PORT, browser.CDP_URL) == (9444, "http://127.0.0.1:9444")


def test_restored_page_connection_uses_only_task_cdp_url(monkeypatch):
    connections, resets = [], []
    chrome = object()

    class Playwright:
        def __enter__(self):
            return SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=self.connect))

        def __exit__(self, *_args):
            pass

        def connect(self, url):
            connections.append(url)
            return chrome

    monkeypatch.setattr("playwright.sync_api.sync_playwright", Playwright)
    monkeypatch.setattr(browser, "_reset_restored_page", lambda instance, port=9444: resets.append((instance, port)))
    browser._reset_restored_browser_page(19444)
    browser._reset_restored_browser_page(19445)
    assert connections == ["http://127.0.0.1:19444", "http://127.0.0.1:19445"]
    assert resets == [(chrome, 19444), (chrome, 19445)]


def test_task_restore_preserves_in_progress_booking(local_paths):
    class Page:
        url = "https://www.miramarcinemas.tw/Booking/Confirm"

        def goto(self, *_args, **_kwargs):
            pytest.fail("must not navigate an in-progress booking")

    chrome = SimpleNamespace(contexts=[SimpleNamespace(pages=[Page()])])
    with pytest.raises(browser.BrowserError, match="訂票進行中"):
        browser._reset_restored_page(chrome, port=19444)
