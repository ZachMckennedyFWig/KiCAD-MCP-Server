"""Install and keep up to date the Freerouting build the MCP routes with.

The recommended build is described by ``config/freerouting.json`` (version, download URL, SHA-256,
required Java). :func:`ensure_installed` brings ``~/.kicad-mcp/freerouting.jar`` to that build:
it downloads the JAR, verifies its checksum, keeps the previous JAR as
``freerouting-<old version>.jar`` and swaps the new one in atomically. It is called

- in the background when the worker starts (existing installs pick up a new build by themselves),
- on demand by ``check_freerouting {update: true}`` and before the first ``autoroute`` when no JAR
  is present yet,
- by ``scripts/install-freerouting.mjs`` during setup (a Node twin of this module).

Opt-outs: a ``FREEROUTING_JAR`` environment variable means the user manages the JAR (nothing is
downloaded or replaced); ``KICAD_MCP_FREEROUTING_AUTO_UPDATE=0`` turns automatic updates off
(``check_freerouting {update: true}`` still works). ``KICAD_MCP_FREEROUTING_URL`` overrides the
download URL (mirrors, tests).

It also provides the JVM options that make a headless run start faster: ParallelGC and compact
object headers, and an AOT cache (JDK 25+) that the first run writes and later runs load.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("kicad_interface")

MCP_HOME = Path(os.path.expanduser("~")) / ".kicad-mcp"
DEFAULT_JAR = MCP_HOME / "freerouting.jar"
AOT_DIR = MCP_HOME / "aot"
_MANIFEST_PATH = Path(__file__).resolve().parents[2] / "config" / "freerouting.json"
_FALSE = ("0", "false", "no", "off")

_install_lock = threading.Lock()


def manifest() -> Dict[str, Any]:
    """The recommended build (config/freerouting.json)."""
    try:
        return json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def jar_version(jar_path: Any) -> Optional[str]:
    """``Implementation-Version`` of a Freerouting JAR's manifest, or None."""
    try:
        with zipfile.ZipFile(str(jar_path)) as zf:
            text = zf.read("META-INF/MANIFEST.MF").decode("utf-8", errors="replace")
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    m = re.search(r"^Implementation-Version:\s*(\S+)", text, re.M)
    return m.group(1) if m else None


def version_tuple(version: Optional[str]) -> tuple:
    """(major, minor, patch) of a version string, (0, 0, 0) if unknown."""
    m = re.match(r"v?(\d+)\.(\d+)(?:\.(\d+))?", version or "")
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def is_fast_build(version: Optional[str]) -> bool:
    """Whether the JAR is a build of the fast fork (deterministic multi-threaded optimizer, stop
    file, violation list)."""
    return bool(version) and "-fast" in str(version)


def supports_long_options(version: Optional[str]) -> bool:
    """Freerouting 2.6+ takes ``--router.autorouter.max_passes`` etc. (``-mp``/``-mt`` are
    deprecated there; 2.5 and older know only the short flags)."""
    return version_tuple(version) >= (2, 6, 0)


def managed_by_user() -> bool:
    """A FREEROUTING_JAR environment variable means the user manages the JAR."""
    return bool(os.environ.get("FREEROUTING_JAR"))


def auto_update_enabled() -> bool:
    return os.environ.get("KICAD_MCP_FREEROUTING_AUTO_UPDATE", "1").strip().lower() not in _FALSE


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def status(jar_path: Any = None) -> Dict[str, Any]:
    """What is installed versus what is recommended."""
    jar = Path(jar_path) if jar_path else DEFAULT_JAR
    rec = manifest()
    installed = jar_version(jar) if jar.is_file() else None
    return {
        "jarPath": str(jar),
        "installedVersion": installed,
        "recommendedVersion": rec.get("version"),
        "upToDate": bool(installed) and installed == rec.get("version"),
        "fastBuild": is_fast_build(installed),
        "managedByUser": managed_by_user(),
        "autoUpdate": auto_update_enabled() and not managed_by_user(),
        "javaRequired": rec.get("javaRequired"),
    }


def ensure_installed(
    jar_path: Any = None,
    *,
    force: bool = False,
    log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Brings the JAR to the recommended build. Returns ``status()`` plus ``action``
    (``none``/``installed``/``updated``/``skipped``) and ``error`` when the download failed.

    ``force`` updates even when automatic updates are off (but never a user-managed JAR unless
    ``jar_path`` is given explicitly)."""
    say = log or (lambda msg: logger.info(msg))
    jar = Path(jar_path) if jar_path else DEFAULT_JAR
    if jar_path is None and managed_by_user():
        return {
            **status(os.environ["FREEROUTING_JAR"]),
            "action": "skipped",
            "reason": "FREEROUTING_JAR is set: the JAR is managed by the user",
        }
    if not force and not auto_update_enabled():
        return {
            **status(jar),
            "action": "skipped",
            "reason": "KICAD_MCP_FREEROUTING_AUTO_UPDATE is off",
        }
    rec = manifest()
    want = rec.get("version")
    url = os.environ.get("KICAD_MCP_FREEROUTING_URL") or rec.get("url")
    if not want or not url:
        return {**status(jar), "action": "skipped", "reason": "no recommended build configured"}
    with _install_lock:
        current = jar_version(jar) if jar.is_file() else None
        if current == want:
            return {**status(jar), "action": "none"}
        jar.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="freerouting-", suffix=".download", dir=jar.parent)
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            say(f"Downloading Freerouting {want} from {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "kicad-mcp"})
            with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as out:
                shutil.copyfileobj(resp, out, 1 << 20)
            expected = (rec.get("sha256") or "").lower()
            if expected and not os.environ.get("KICAD_MCP_FREEROUTING_URL"):
                got = _sha256(tmp)
                if got != expected:
                    raise ValueError(f"checksum mismatch: expected {expected}, got {got}")
            if jar_version(tmp) is None:
                raise ValueError("the downloaded file is not a Freerouting JAR")
            backup = None
            if jar.is_file():
                backup = jar.with_name(f"freerouting-{current or 'previous'}.jar")
                shutil.copy2(jar, backup)
            os.replace(tmp, jar)
            say(
                f"Freerouting {want} installed at {jar}"
                + (f" (previous: {backup})" if backup else "")
            )
            return {
                **status(jar),
                "action": "updated" if current else "installed",
                "previousVersion": current,
                "backup": str(backup) if backup else None,
            }
        except Exception as e:  # network, disk, checksum
            logger.warning(f"Freerouting update failed: {e}")
            return {**status(jar), "action": "skipped", "error": str(e)}
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass


def ensure_installed_in_background(jar_path: Any = None) -> Optional[threading.Thread]:
    """Starts :func:`ensure_installed` on a daemon thread when automatic updates are on."""
    if managed_by_user() or not auto_update_enabled():
        return None
    t = threading.Thread(
        target=lambda: ensure_installed(jar_path), name="freerouting-update", daemon=True
    )
    t.start()
    return t


def java_major(version_text: Optional[str]) -> int:
    """Major version from ``java -version`` output or a version string ('25.0.1', '1.8.0')."""
    m = re.search(r'version "?(\d+)(?:\.(\d+))?', version_text or "") or re.match(
        r"(\d+)(?:\.(\d+))?", version_text or ""
    )
    if not m:
        return 0
    major = int(m.group(1))
    if major == 1 and m.group(2):
        major = int(m.group(2))
    return major


def jvm_options(java_version: int, jar_path: Any, *, train_aot: bool = True) -> List[str]:
    """JVM options for a headless Freerouting run (direct Java, not Docker).

    - ParallelGC: throughput collector, faster than G1 for this allocation-heavy batch job.
    - Compact object headers (JDK 25+): smaller objects, less memory traffic.
    - AOT cache (JDK 25+): the first run writes it (``-XX:AOTCacheOutput``), later runs load it
      (``-XX:AOTCache``), which cuts JVM start-up and warm-up. The file is keyed by JAR and Java
      version; only one run at a time writes it.
    """
    opts = ["-XX:+UseParallelGC"]
    if java_version >= 25:
        opts.append("-XX:+UseCompactObjectHeaders")
        if os.environ.get("KICAD_MCP_FREEROUTING_AOT", "1").strip().lower() not in _FALSE:
            cache = aot_cache_path(java_version, jar_path)
            if cache is not None:
                if cache.is_file():
                    opts.append(f"-XX:AOTCache={cache}")
                elif train_aot and _claim_aot_training(cache):
                    opts.append(f"-XX:AOTCacheOutput={cache}")
    return opts


def aot_cache_path(java_version: int, jar_path: Any) -> Optional[Path]:
    try:
        st = os.stat(str(jar_path))
    except OSError:
        return None
    key = f"{Path(str(jar_path)).stem}-{st.st_size}-{int(st.st_mtime)}-java{java_version}"
    return AOT_DIR / f"{key}.aot"


def _claim_aot_training(cache: Path) -> bool:
    """True for the one run that may write the cache (an O_EXCL lock file next to it)."""
    lock = Path(str(cache) + ".lock")
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        # A lock left by a training run that crashed an hour ago no longer counts.
        if lock.is_file() and time.time() - lock.stat().st_mtime > 3600:
            lock.unlink()
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        return True
    except OSError:
        return False
