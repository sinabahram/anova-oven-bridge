"""The parts that differ from a fixed single-household install.

The launcher reads the settings file, Home Assistant and the camera are optional, and every
default path lives under the user's home directory. Nothing here contacts Anova or an oven.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).parents[1]
LAUNCHER = REPO / "bin/anova-oven-bridge"
CLI = REPO / "bin/anova-oven-control"
MAIN = REPO / "lib/main.js"
NODE = shutil.which("node") or "node"


def _clean_env(home: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HASS_", "ANOVA_"))}
    env["HOME"] = str(home)
    env.update(extra)
    return env


def _settings(home: Path, text: str) -> Path:
    folder = home / ".config/anova-oven-bridge"
    folder.mkdir(parents=True)
    path = folder / "anova.env"
    path.write_text(text, encoding="utf-8")
    return path


def _launch(home: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [NODE, str(LAUNCHER)],
        env=_clean_env(home, **extra),
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )


def test_launcher_names_only_the_settings_that_are_really_required(tmp_path: Path) -> None:
    _settings(tmp_path, "# a comment\nANOVA_BRIDGE_HTTP_BIND=127.0.0.1\n")
    done = _launch(tmp_path)
    assert done.returncode == 2
    line = next(line for line in done.stdout.splitlines() if "missing required environment" in line)
    named = line.split("missing required environment:", 1)[1]
    assert "ANOVA_PAT" in named
    assert "ANOVA_BRIDGE_COMMAND_TOKEN" in named
    # Read from the file, defaulted by the launcher, or optional:
    for absent in ("ANOVA_BRIDGE_HTTP_BIND", "ANOVA_APP_REFRESH_TOKEN_FILE", "HASS_", "ANOVA_CAMERA_PYTHON",
                   "ANOVA_BRIDGE_HA_SOURCE"):
        assert absent not in named


def test_environment_wins_over_the_settings_file_and_quotes_are_stripped(tmp_path: Path) -> None:
    _settings(tmp_path, 'ANOVA_BRIDGE_HTTP_BIND="127.0.0.1"\nANOVA_PAT=from-file\n')
    done = _launch(tmp_path, ANOVA_PAT="from-environment")
    assert done.returncode == 2
    named = done.stdout.split("missing required environment:", 1)[1]
    assert "ANOVA_BRIDGE_COMMAND_TOKEN" in named
    assert "ANOVA_PAT" not in named
    assert "ANOVA_BRIDGE_HTTP_BIND" not in named


def test_another_settings_file_can_be_named(tmp_path: Path) -> None:
    other = tmp_path / "elsewhere.env"
    other.write_text(
        "ANOVA_BRIDGE_HTTP_BIND=127.0.0.1\nANOVA_PAT=synthetic\nHASS_URL=http://127.0.0.1:1\n",
        encoding="utf-8",
    )
    done = _launch(tmp_path, ANOVA_OVEN_ENV_FILE=str(other))
    assert done.returncode == 2
    named = done.stdout.split("missing required environment:", 1)[1]
    assert "ANOVA_BRIDGE_COMMAND_TOKEN" in named
    assert "ANOVA_PAT" not in named
    # Home Assistant is optional, but half of its settings is a mistake worth naming.
    assert "HASS_URL and HASS_TOKEN" in named


PUBLISH = r"""
const { Bridge } = require(process.argv[1]);
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;
(async () => {
  const bridge = new Bridge(JSON.parse(process.argv[2]));
  bridge.schedulePublish = () => {};
  const puts = [];
  bridge.putState = async (key) => { puts.push(key); };
  let written = 0;
  bridge.writeStatusFile = () => { written += 1; };
  const frame = (command, payload) => JSON.stringify({command, payload});
  bridge.handleFrame(frame('EVENT_APO_WIFI_LIST', [{type: 'oven_v2', cookerId: 'synthetic-oven'}]), 'app');
  bridge.handleFrame(frame('EVENT_APO_STATE', {type: 'oven_v2', cookerId: 'synthetic-oven', state: {
    updatedTimestamp: new Date(Date.now() - 1000).toISOString(), state: {mode: 'idle'},
    nodes: {timer: {mode: 'idle'}, door: {closed: true},
      heatingElements: {top: {watts: 0}, bottom: {watts: 0}, rear: {watts: 0}}},
  }}), 'app');
  const before = bridge.lastPublishMs || 0;
  await bridge.publishNow(true);
  write(JSON.stringify({puts: puts.length, written, advanced: bridge.lastPublishMs > before}));
  process.exit(0);
})();
"""


def _publish(tmp_path: Path, settings: dict[str, str]) -> dict[str, object]:
    done = subprocess.run(
        [NODE, "-e", PUBLISH, str(MAIN), json.dumps(settings)],
        env=_clean_env(tmp_path, ANOVA_BRIDGE_STATE_DIR=str(tmp_path / "state")),
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    result: dict[str, object] = json.loads(done.stdout)
    return result


def test_without_home_assistant_the_status_file_is_the_whole_published_surface(tmp_path: Path) -> None:
    result = _publish(tmp_path, {"ANOVA_PAT": "synthetic"})
    assert result == {"puts": 0, "written": 1, "advanced": True}


def test_with_home_assistant_every_entity_is_published(tmp_path: Path) -> None:
    result = _publish(
        tmp_path, {"ANOVA_PAT": "synthetic", "HASS_URL": "http://127.0.0.1:1", "HASS_TOKEN": "synthetic"}
    )
    assert result["written"] == 1
    assert isinstance(result["puts"], int) and result["puts"] > 20


def test_default_paths_live_under_the_home_directory(tmp_path: Path) -> None:
    # No settings file: the tool must look for it under this HOME and nowhere else.
    done = subprocess.run(
        [NODE, str(CLI), "status", "--no-refresh"],
        env=_clean_env(tmp_path),
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert done.returncode != 0
    assert "/home/" not in done.stdout.replace(str(tmp_path), "")
    state = tmp_path / ".local/share/anova-oven-bridge"
    state.mkdir(parents=True)
    (state / "status.json").write_text("{}", encoding="utf-8")
    again = subprocess.run(
        [NODE, str(CLI), "status", "--no-refresh"],
        env=_clean_env(tmp_path),
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    # It found and read the file under HOME: the answer is now a status document, stale or not.
    assert json.loads(again.stdout)["operation"] == "status"
