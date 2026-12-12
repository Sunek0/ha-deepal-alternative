"""Regression guard for the SDK bundled inside the Home Assistant integration.

Home Assistant imports the integration as ``custom_components.deepal`` and the
bundled SDK therefore lives at ``custom_components.deepal.deepal``: a top-level
``deepal`` package does not exist. The development and CI environments install
the SDK editable, so an absolute import would still resolve there and only fail
in production (issue #13). These tests exercise the real bundle layout.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_SDK = REPO_ROOT / "custom_components" / "deepal" / "deepal"

_SUBPROCESS_CODE = """
import sys
from types import SimpleNamespace


class _BlockTopLevelDeepal:
    \"\"\"Simulate Home Assistant: only custom_components.deepal.deepal exists.\"\"\"

    def find_spec(self, fullname, path=None, target=None):
        if fullname == "deepal" or fullname.startswith("deepal."):
            raise ModuleNotFoundError(f"No module named '{fullname}'", name=fullname)
        return None


sys.meta_path.insert(0, _BlockTopLevelDeepal())

from custom_components.deepal.deepal.intl import DeepalIntlClient
from custom_components.deepal.deepal.intl_mqtt import DeepalIntlMqttSession

session = DeepalIntlClient.create_mqtt_session(SimpleNamespace(), [])
assert type(session) is DeepalIntlMqttSession, (
    f"expected the bundled session class, got {type(session)!r}"
)
"""


def _absolute_deepal_imports(path: Path) -> list[tuple[int, str]]:
    """Return ``(line, module)`` for every absolute import from the SDK package."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "deepal" or node.module.startswith("deepal."):
                found.append((node.lineno, node.module))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "deepal" or alias.name.startswith("deepal."):
                    found.append((node.lineno, alias.name))
    return found


def test_bundled_sdk_uses_relative_imports() -> None:
    """No module in the bundle may depend on a top-level ``deepal`` package."""
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{line} imports {module}"
        for path in sorted(BUNDLED_SDK.rglob("*.py"))
        for line, module in _absolute_deepal_imports(path)
    ]

    assert offenders == [], (
        "The bundled SDK must import its own modules relatively; "
        "rewrite these absolute imports:\n  " + "\n  ".join(offenders)
    )


def test_live_session_creation_only_needs_the_bundled_package() -> None:
    """Creating the live MQTT session works without a top-level ``deepal``."""
    pytest.importorskip("homeassistant")

    env = os.environ.copy()
    paths = [str(REPO_ROOT)]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)

    result = subprocess.run(
        [sys.executable, "-c", _SUBPROCESS_CODE],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_live_session_uses_the_bundled_session_class() -> None:
    """The session class comes from the bundle, not from an installed SDK copy.

    The development and CI environments install the standalone SDK, so an
    absolute import would return ``deepal.intl_mqtt.DeepalIntlMqttSession``
    instead of failing: the class identity is the only signal in that layout.
    """
    pytest.importorskip("homeassistant")

    from custom_components.deepal.deepal.intl import DeepalIntlClient
    from custom_components.deepal.deepal.intl_mqtt import DeepalIntlMqttSession

    session = DeepalIntlClient.create_mqtt_session(SimpleNamespace(), [])

    assert type(session) is DeepalIntlMqttSession
