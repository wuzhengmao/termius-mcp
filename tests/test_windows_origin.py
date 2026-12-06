"""Main-window recognition with the URLs Termius actually serves on Windows.

The upstream fixture next door builds its URLs from TERMIUS_ORIGIN, which is only set
when the operator pins a prefix; this file exercises the default path-based rule and the
override.
"""
import json

import pytest

import server


class FakeResponse:
    def __init__(self, targets):
        self._b = json.dumps(targets).encode()

    def read(self, *a):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


MAIN = ("file:///C:/Users/me/AppData/Local/Programs/Termius/resources/app.asar/"
        "ui-process/src/ui-process/main.html")
WS = "ws://127.0.0.1:9222/devtools/page/{}"


def target(n, kind="primary", page=MAIN):
    return {"url": f"{page}?type={kind}&id={n}", "webSocketDebuggerUrl": WS.format(n)}


def serve(monkeypatch, targets):
    monkeypatch.setattr(server.urllib.request, "urlopen",
                        lambda *a, **k: FakeResponse(targets))


def auto(monkeypatch):
    monkeypatch.setattr(server, "TERMIUS_ORIGIN", "")


def test_the_windows_primary_window_is_accepted(monkeypatch):
    auto(monkeypatch)
    serve(monkeypatch, [target(3), target(2, "preferences")])
    assert server._target_ws() == (WS.format(3), 1)


def test_preferences_and_background_processes_are_not_counted(monkeypatch):
    auto(monkeypatch)
    serve(monkeypatch, [target(2, "preferences"), target(3), target(9, "background")])
    assert server._target_ws()[1] == 1


def test_two_main_windows_are_counted_and_picked_deterministically(monkeypatch):
    auto(monkeypatch)
    serve(monkeypatch, [target(7), target(3)])
    first = server._target_ws()
    serve(monkeypatch, [target(3), target(7)])
    assert server._target_ws() == first and first[1] == 2


def test_a_page_without_the_app_asar_path_is_ignored(monkeypatch):
    auto(monkeypatch)
    serve(monkeypatch, [{"url": "file:///C:/Users/me/Desktop/main.html?type=primary&id=3",
                         "webSocketDebuggerUrl": WS.format(3)}])
    with pytest.raises(RuntimeError, match="no Termius main window"):
        server._target_ws()


def test_a_page_that_is_not_a_file_url_is_ignored(monkeypatch):
    auto(monkeypatch)
    serve(monkeypatch, [{"url": "http://127.0.0.1:9222/inspector?type=primary&id=3",
                         "webSocketDebuggerUrl": WS.format(3)}])
    with pytest.raises(RuntimeError, match="no Termius main window"):
        server._target_ws()


def test_origin_override_keeps_prefix_matching(monkeypatch):
    monkeypatch.setattr(server, "TERMIUS_ORIGIN", "file:///C:/Apps/Termius/")
    serve(monkeypatch, [{"url": "file:///C:/Apps/Termius/main.html?type=primary&id=4",
                         "webSocketDebuggerUrl": WS.format(4)}])
    assert server._target_ws() == (WS.format(4), 1)


def test_origin_override_rejects_a_different_prefix(monkeypatch):
    monkeypatch.setattr(server, "TERMIUS_ORIGIN", "file:///C:/Apps/Termius/")
    serve(monkeypatch, [target(3)])         # the app.asar URL, but not the pinned prefix
    with pytest.raises(RuntimeError, match="no Termius main window"):
        server._target_ws()