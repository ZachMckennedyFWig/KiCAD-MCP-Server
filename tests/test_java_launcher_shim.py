"""Freerouting runs the real java.exe, never Oracle's javapath launcher shim.

The shim (``Common Files\\Oracle\\Java\\javapath\\java.exe``) starts the real
java.exe as a child. Started without a console window, as the server starts
every program, the shim has no console, so that child opened a console window
of its own: one per Freerouting attempt.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import freerouting as fr  # noqa: E402

SHIM = r"C:\Program Files\Common Files\Oracle\Java\javapath\java.exe"
JDK26 = r"C:\Program Files\Java\jdk-26"
JDK21 = r"C:\Program Files\Java\jdk-21.0.10"

pytestmark = pytest.mark.unit


@pytest.fixture
def windows(monkeypatch):
    """A Windows host with JDK 26 (current) and 21 recorded in the registry."""
    real = {JDK26 + r"\bin\java.exe", JDK21 + r"\bin\java.exe", SHIM}
    monkeypatch.setattr(fr.os, "name", "nt")
    monkeypatch.setattr(fr, "_registry_java_homes", lambda: [JDK26, JDK21])
    monkeypatch.setattr(fr.os.path, "isfile", lambda p: p in real)
    monkeypatch.delenv("JAVA_HOME", raising=False)
    return real


def test_the_shim_is_recognised_in_any_spelling():
    assert fr._is_java_launcher_shim(SHIM)
    assert fr._is_java_launcher_shim(SHIM.lower().replace("\\", "/"))
    assert not fr._is_java_launcher_shim(JDK26 + r"\bin\java.exe")


def test_the_shim_resolves_to_the_current_registry_jdk(windows):
    assert fr._real_java(SHIM) == JDK26 + r"\bin\java.exe"
    assert fr._real_java(JDK21 + r"\bin\java.exe") == JDK21 + r"\bin\java.exe"


def test_find_java_never_returns_the_shim(windows, monkeypatch):
    monkeypatch.setattr(fr.shutil, "which", lambda name, path=None: SHIM if path is None else None)
    checked = []
    monkeypatch.setattr(fr, "_java_version_ok", lambda exe, req: checked.append(exe) or True)
    assert fr._find_java(25) == JDK26 + r"\bin\java.exe"
    assert SHIM not in checked, "even the version check must not run the shim"


def test_without_a_registry_jdk_the_shim_is_the_last_resort(windows, monkeypatch):
    monkeypatch.setattr(fr, "_registry_java_homes", lambda: [])
    monkeypatch.setattr(fr.shutil, "which", lambda name, path=None: SHIM if path is None else None)
    monkeypatch.setattr(fr, "_java_version_ok", lambda exe, req: True)
    assert fr._find_java(25) == SHIM


def test_elsewhere_than_windows_nothing_changes(monkeypatch):
    monkeypatch.setattr(fr.os, "name", "posix")
    assert fr._real_java("/usr/bin/java") == "/usr/bin/java"
