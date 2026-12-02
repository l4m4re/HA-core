"""Tests for the staging Home Assistant launcher safety checks."""

import json
import os
from pathlib import Path
import subprocess
from unittest.mock import Mock, call

import pytest

from script import ha_staging


@pytest.mark.parametrize(
    ("data_value", "options_value", "expected"),
    [
        pytest.param(True, False, False, id="explicit-option-disables-legacy-data"),
        pytest.param(True, True, True, id="explicit-option-enables-control"),
        pytest.param(True, None, True, id="legacy-data-fallback"),
        pytest.param(False, None, False, id="disabled-legacy-data"),
    ],
)
def test_growatt_power_control_uses_effective_config_entry_value(
    data_value: bool,
    options_value: bool | None,
    expected: bool,
) -> None:
    """Honor options-flow overrides before stale legacy data values."""
    entry = {"data": {"inverter_power_control": data_value}}
    if options_value is not None:
        entry["options"] = {"inverter_power_control": options_value}

    assert ha_staging.growatt_power_control_enabled(entry) is expected


def _write_fake_process(proc_root: Path, pid: int, arguments: tuple[str, ...]) -> None:
    process_dir = proc_root / str(pid)
    process_dir.mkdir(parents=True)
    (process_dir / "cmdline").write_bytes(
        b"\0".join(argument.encode() for argument in arguments) + b"\0"
    )


def test_validate_staging_runtime_uses_pinned_core_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Use the pinned interpreter from the release worktree."""
    core_root = tmp_path / "core"
    core_root.mkdir()
    python = tmp_path / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=f"{ha_staging.STAGING_CORE_COMMIT}\n",
                stderr="",
            ),
            subprocess.CompletedProcess(
                args=[], returncode=0, stdout="2026.11.3\n", stderr=""
            ),
        ]
    )
    monkeypatch.setattr(ha_staging, "STAGING_CORE_ROOT", core_root)
    monkeypatch.setattr(ha_staging, "STAGING_PYTHON", python)
    monkeypatch.setattr(ha_staging.subprocess, "run", run)

    assert ha_staging.validate_staging_runtime() == (core_root, python)
    assert run.call_args_list == [
        call(
            ["git", "-C", str(core_root), "rev-parse", "HEAD"],
            capture_output=True,
            check=True,
            text=True,
        ),
        call(
            [str(python), "-m", "homeassistant", "--version"],
            cwd=core_root,
            capture_output=True,
            check=True,
            text=True,
        ),
    ]


def test_validate_core_candidate_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Require the persistent staging link to use the reviewed Core commit."""
    core_root = tmp_path / "core"
    core_root.mkdir()
    run = Mock(
        return_value=subprocess.CompletedProcess(
            args=[], returncode=0, stdout=f"{ha_staging.STAGING_CORE_COMMIT}\n", stderr=""
        )
    )
    monkeypatch.setattr(ha_staging, "STAGING_CORE_ROOT", core_root)
    monkeypatch.setattr(ha_staging.subprocess, "run", run)

    ha_staging.validate_core_candidate()

    run.assert_called_once_with(
        ["git", "-C", str(core_root), "rev-parse", "HEAD"],
        capture_output=True,
        check=True,
        text=True,
    )


@pytest.mark.parametrize(
    "reported_version",
    [pytest.param("2026.9.2", id="workspace-version"), pytest.param("", id="unknown")],
)
def test_validate_staging_runtime_rejects_wrong_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reported_version: str,
) -> None:
    """Reject a workspace version that differs from the configured release."""
    core_root = tmp_path / "core"
    core_root.mkdir()
    python = tmp_path / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setattr(ha_staging, "STAGING_CORE_ROOT", core_root)
    monkeypatch.setattr(ha_staging, "STAGING_PYTHON", python)
    monkeypatch.setattr(
        ha_staging.subprocess,
        "run",
        Mock(
            side_effect=[
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=f"{ha_staging.STAGING_CORE_COMMIT}\n",
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=f"{reported_version}\n",
                    stderr="",
                ),
            ]
        ),
    )

    with pytest.raises(RuntimeError, match="staging requires Home Assistant 2026.11.3"):
        ha_staging.validate_staging_runtime()


@pytest.mark.parametrize(
    ("reported_commit", "matches"),
    [
        pytest.param(ha_staging.GROWATT_MODBUS_COMMIT, True, id="reviewed-commit"),
        pytest.param("different-commit", False, id="unreviewed-commit"),
    ],
)
def test_validate_growatt_candidate_commit(
    monkeypatch: pytest.MonkeyPatch,
    reported_commit: str,
    matches: bool,
) -> None:
    """Require the persistent staging link to use the reviewed commit."""
    run = Mock(
        return_value=subprocess.CompletedProcess(
            args=[], returncode=0, stdout=f"{reported_commit}\n", stderr=""
        )
    )
    monkeypatch.setattr(ha_staging.subprocess, "run", run)

    if matches:
        ha_staging.validate_growatt_candidate()
    else:
        with pytest.raises(RuntimeError, match="not pinned"):
            ha_staging.validate_growatt_candidate()

    run.assert_called_once_with(
        [
            "git",
            "-C",
            str(ha_staging.GROWATT_MODBUS_REPOSITORY),
            "rev-parse",
            "HEAD",
        ],
        capture_output=True,
        check=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("reported_commit", "matches"),
    [
        pytest.param(ha_staging.TIGO_COMMIT, True, id="reviewed-commit"),
        pytest.param("different-commit", False, id="unreviewed-commit"),
    ],
)
def test_validate_tigo_candidate_commit(
    monkeypatch: pytest.MonkeyPatch,
    reported_commit: str,
    matches: bool,
) -> None:
    """Require the persistent staging link to use the reviewed Tigo commit."""
    run = Mock(
        return_value=subprocess.CompletedProcess(
            args=[], returncode=0, stdout=f"{reported_commit}\n", stderr=""
        )
    )
    monkeypatch.setattr(ha_staging.subprocess, "run", run)

    if matches:
        ha_staging.validate_tigo_candidate()
    else:
        with pytest.raises(RuntimeError, match="not pinned"):
            ha_staging.validate_tigo_candidate()

    run.assert_called_once_with(
        ["git", "-C", str(ha_staging.TIGO_REPOSITORY), "rev-parse", "HEAD"],
        capture_output=True,
        check=True,
        text=True,
    )


def test_validate_control_automations_requires_disabled_defaults() -> None:
    """Refuse an enabled controller automation in the staging copy."""
    source = Path("script/ha_staging_automations.yaml").read_text(encoding="utf-8")

    ha_staging.validate_control_automation_content(source, source)

    enabled = source.replace(
        "- id: peblar_solar_test_controller_dev\n"
        "  alias: Peblar solar test controller (DEV)\n"
        "  initial_state: false\n",
        "- id: peblar_solar_test_controller_dev\n"
        "  alias: Peblar solar test controller (DEV)\n",
    )
    with pytest.raises(RuntimeError, match="disabled by default"):
        ha_staging.validate_control_automation_content(enabled, enabled)


def test_validate_control_automations_guards_new_hardware_writer() -> None:
    """Catch an unguarded hardware writer even if its ID is not prelisted."""
    source = Path("script/ha_staging_automations.yaml").read_text(encoding="utf-8")
    new_writer = (
        source + "\n- id: unlisted_peblar_writer\n"
        "  alias: Unlisted Peblar writer\n"
        "  actions:\n"
        "    - action: switch.turn_off\n"
        "      target:\n"
        "        entity_id: switch.peblar_ev_charger_charge\n"
    )

    with pytest.raises(RuntimeError, match="hardware-writing automation"):
        ha_staging.validate_control_automation_content(new_writer, new_writer)


def test_validate_peblar_startup_safety_blocks_unreviewed_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Block setup that could change the charger's local API access settings."""
    entries = [{"domain": "peblar", "disabled_by": None}]
    monkeypatch.setattr(ha_staging, "STAGING_CORE_COMMIT", "unreviewed")

    with pytest.raises(RuntimeError, match="may PATCH charger config/user"):
        ha_staging.validate_peblar_startup_safety(entries)


@pytest.mark.parametrize(
    ("entries", "allow_device_config_patch"),
    [
        pytest.param(
            [{"domain": "peblar", "disabled_by": "user"}], False, id="disabled"
        ),
        pytest.param(
            [{"domain": "peblar", "disabled_by": None}],
            False,
            id="reviewed-read-only-core",
        ),
        pytest.param([{"domain": "peblar", "disabled_by": None}], True, id="approved"),
    ],
)
def test_validate_peblar_startup_safety_allows_authorized_state(
    entries: list[dict[str, object]], allow_device_config_patch: bool
) -> None:
    """Allow startup for disabled or explicitly safe Peblar state."""
    ha_staging.validate_peblar_startup_safety(
        entries, allow_device_config_patch=allow_device_config_patch
    )


def test_start_does_not_spawn_home_assistant_with_active_peblar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Enforce the Peblar mutation gate before creating a runtime process."""
    popen = Mock()
    pid_path = tmp_path / "ha.pid"
    log_path = tmp_path / "ha.log"
    monkeypatch.setattr(
        ha_staging,
        "validate_staging_runtime",
        Mock(return_value=(tmp_path, tmp_path / "python")),
    )
    monkeypatch.setattr(ha_staging, "read_state", Mock(return_value={}))
    monkeypatch.setattr(ha_staging, "validate", Mock())
    monkeypatch.setattr(ha_staging, "STAGING_CORE_COMMIT", "unreviewed")
    monkeypatch.setattr(ha_staging, "process_running", Mock(return_value=False))
    monkeypatch.setattr(
        ha_staging,
        "load_entries",
        Mock(return_value={"data": {"entries": [{"domain": "peblar"}]}}),
    )
    monkeypatch.setattr(ha_staging, "PID_PATH", pid_path)
    monkeypatch.setattr(ha_staging, "LOG_PATH", log_path)
    monkeypatch.setattr(ha_staging.subprocess, "Popen", popen)

    with pytest.raises(RuntimeError, match="explicit approval flag"):
        ha_staging.start()

    popen.assert_not_called()
    assert not pid_path.exists()
    assert not log_path.exists()


def test_rotate_staging_log_bounds_archives(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Rotate only an oversized launcher log and retain recent archives."""
    staging_root = tmp_path / ".staging"
    staging_root.mkdir()
    log_path = staging_root / "home-assistant.log"
    archives = [
        staging_root / f"home-assistant.log.20261202T00000{i}Z" for i in range(4)
    ]
    for archive in archives:
        archive.write_bytes(b"archive")
    log_path.write_bytes(b"current")
    os.utime(log_path, (2_000_000_000, 2_000_000_000))
    monkeypatch.setattr(ha_staging, "STAGING_ROOT", staging_root)
    monkeypatch.setattr(ha_staging, "LOG_PATH", log_path)
    monkeypatch.setattr(ha_staging, "LOG_MAX_BYTES", 1)
    monkeypatch.setattr(ha_staging, "LOG_MAX_ARCHIVES", 3)

    ha_staging.rotate_staging_log()

    rotated = list(staging_root.glob("home-assistant.log.*"))
    assert not log_path.exists()
    assert len(rotated) == 3
    assert sorted(path.read_bytes() for path in rotated) == [
        b"archive",
        b"archive",
        b"current",
    ]


def test_rotate_staging_log_leaves_small_log_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Do not create an archive for a bounded launcher log."""
    staging_root = tmp_path / ".staging"
    staging_root.mkdir()
    log_path = staging_root / "home-assistant.log"
    log_path.write_bytes(b"current")
    monkeypatch.setattr(ha_staging, "STAGING_ROOT", staging_root)
    monkeypatch.setattr(ha_staging, "LOG_PATH", log_path)
    monkeypatch.setattr(ha_staging, "LOG_MAX_BYTES", 1024)

    ha_staging.rotate_staging_log()

    assert log_path.read_bytes() == b"current"
    assert list(staging_root.glob("home-assistant.log.*")) == []


def test_restart_preserves_running_process_when_peblar_gate_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Preflight the mutation gate before stopping a healthy staging process."""
    stop = Mock()
    start = Mock()
    monkeypatch.setattr(ha_staging, "process_running", Mock(return_value=True))
    monkeypatch.setattr(
        ha_staging,
        "validate_staging_runtime",
        Mock(return_value=(tmp_path, tmp_path / "python")),
    )
    monkeypatch.setattr(ha_staging, "read_state", Mock(return_value={}))
    monkeypatch.setattr(ha_staging, "validate", Mock())
    monkeypatch.setattr(ha_staging, "STAGING_CORE_COMMIT", "unreviewed")
    monkeypatch.setattr(
        ha_staging,
        "load_entries",
        Mock(return_value={"data": {"entries": [{"domain": "peblar"}]}}),
    )
    monkeypatch.setattr(ha_staging, "stop", stop)
    monkeypatch.setattr(ha_staging, "start", start)

    with pytest.raises(RuntimeError, match="explicit approval flag"):
        ha_staging.restart()

    stop.assert_not_called()
    start.assert_not_called()


def test_restart_passes_explicit_peblar_and_pid_approvals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An approved restart targets the exact process and startup side effect."""
    stop = Mock()
    start = Mock()
    monkeypatch.setattr(ha_staging, "process_running", Mock(return_value=True))
    monkeypatch.setattr(
        ha_staging,
        "validate_staging_runtime",
        Mock(return_value=(tmp_path, tmp_path / "python")),
    )
    monkeypatch.setattr(ha_staging, "read_state", Mock(return_value={}))
    monkeypatch.setattr(ha_staging, "validate", Mock())
    monkeypatch.setattr(
        ha_staging,
        "load_entries",
        Mock(return_value={"data": {"entries": [{"domain": "peblar"}]}}),
    )
    monkeypatch.setattr(ha_staging, "stop", stop)
    monkeypatch.setattr(ha_staging, "start", start)

    ha_staging.restart(expected_pid=152924, allow_peblar_device_config_patch=True)

    stop.assert_called_once_with(expected_pid=152924)
    start.assert_called_once_with(allow_peblar_device_config_patch=True)


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(("/venv/bin/hass",), id="console-script"),
        pytest.param(
            ("/venv/bin/python", "/venv/bin/hass"),
            id="python-console-script-wrapper",
        ),
        pytest.param(("/venv/bin/python", "-m", "homeassistant"), id="python-module"),
    ],
)
def test_process_running_finds_staging_process_without_pidfile_match(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    arguments: tuple[str, ...],
) -> None:
    """Detect the CLI entrypoint even when the launcher PID is stale."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    config_dir = tmp_path / "ha-config"
    config_dir.mkdir()
    pid_path = tmp_path / "ha.pid"
    pid_path.write_text("1287\n", encoding="ascii")
    _write_fake_process(
        proc_root,
        152924,
        (*arguments, "--config", str(config_dir), "--skip-pip"),
    )
    monkeypatch.setattr(ha_staging, "PROC_ROOT", proc_root)
    monkeypatch.setattr(ha_staging, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(ha_staging, "PID_PATH", pid_path)

    assert ha_staging.process_running()
    assert ha_staging.staging_process_pids() == [152924]
    assert ha_staging.managed_staging_pid() is None


def test_process_running_ignores_other_config_and_non_homeassistant_processes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only a Home Assistant command using the exact staging path counts."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    config_dir = tmp_path / "ha-config"
    config_dir.mkdir()
    _write_fake_process(
        proc_root,
        11,
        ("/venv/bin/hass", "--config", str(tmp_path / "other-config")),
    )
    _write_fake_process(
        proc_root,
        12,
        ("/venv/bin/python", "-c", "worker", "--config", str(config_dir)),
    )
    monkeypatch.setattr(ha_staging, "PROC_ROOT", proc_root)
    monkeypatch.setattr(ha_staging, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(ha_staging, "PID_PATH", tmp_path / "ha.pid")

    assert not ha_staging.process_running()


def test_process_running_accepts_short_config_option(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Recognize Home Assistant's documented -c alias."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    config_dir = tmp_path / "ha-config"
    config_dir.mkdir()
    _write_fake_process(
        proc_root,
        21,
        ("/venv/bin/hass", "-c", str(config_dir)),
    )
    monkeypatch.setattr(ha_staging, "PROC_ROOT", proc_root)
    monkeypatch.setattr(ha_staging, "CONFIG_DIR", config_dir)

    assert ha_staging.process_running()


def test_process_running_accepts_inline_config_option(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Recognize the --config=path CLI form."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    config_dir = tmp_path / "ha config"
    config_dir.mkdir()
    _write_fake_process(
        proc_root,
        22,
        ("/venv/bin/hass", f"--config={config_dir}"),
    )
    monkeypatch.setattr(ha_staging, "PROC_ROOT", proc_root)
    monkeypatch.setattr(ha_staging, "CONFIG_DIR", config_dir)

    assert ha_staging.process_running()


def test_status_reports_process_even_when_config_validation_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A config safety failure must not hide a running staging process."""
    monkeypatch.setattr(ha_staging, "staging_process_pids", Mock(return_value=[1234]))
    monkeypatch.setattr(ha_staging, "managed_staging_pid", Mock(return_value=None))
    monkeypatch.setattr(ha_staging, "read_state", Mock(return_value={"schema": 1}))
    monkeypatch.setattr(
        ha_staging,
        "validate",
        Mock(side_effect=RuntimeError("test safety gate")),
    )

    ha_staging.status()

    result = json.loads(capsys.readouterr().out)
    assert result["running"] is True
    assert result["managed"] is False
    assert result["detected_pids"] == [1234]
    assert result["config_valid"] is False
    assert result["validation_error"] == "RuntimeError: test safety gate"


def test_start_refuses_untracked_staging_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Do not start a second instance when a stale PID file hides the first."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    staging_root = tmp_path / ".staging"
    config_dir = staging_root / "ha-config"
    config_dir.mkdir(parents=True)
    pid_path = staging_root / "ha.pid"
    pid_path.write_text("1287\n", encoding="ascii")
    _write_fake_process(
        proc_root,
        152924,
        (
            "/venv/bin/hass",
            "--config",
            str(config_dir),
            "--skip-pip",
        ),
    )
    popen = Mock()
    monkeypatch.setattr(ha_staging, "PROC_ROOT", proc_root)
    monkeypatch.setattr(ha_staging, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(ha_staging, "PID_PATH", pid_path)
    monkeypatch.setattr(ha_staging, "LOG_PATH", staging_root / "ha.log")
    monkeypatch.setattr(
        ha_staging,
        "validate_staging_runtime",
        Mock(return_value=(tmp_path, tmp_path / "python")),
    )
    monkeypatch.setattr(ha_staging, "read_state", Mock(return_value={}))
    monkeypatch.setattr(ha_staging, "validate", Mock())
    monkeypatch.setattr(ha_staging.subprocess, "Popen", popen)

    with pytest.raises(RuntimeError, match="untracked Home Assistant process"):
        ha_staging.start()

    popen.assert_not_called()
    assert pid_path.read_text(encoding="ascii") == "1287\n"


def test_stop_refuses_to_signal_untracked_staging_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Do not signal an untracked PID or remove its stale PID file."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    config_dir = tmp_path / "ha-config"
    config_dir.mkdir()
    pid_path = tmp_path / "ha.pid"
    pid_path.write_text("1287\n", encoding="ascii")
    _write_fake_process(
        proc_root,
        152924,
        ("/venv/bin/hass", "--config", str(config_dir)),
    )
    kill = Mock()
    monkeypatch.setattr(ha_staging, "PROC_ROOT", proc_root)
    monkeypatch.setattr(ha_staging, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(ha_staging, "PID_PATH", pid_path)
    monkeypatch.setattr(ha_staging.os, "kill", kill)
    monkeypatch.setattr(ha_staging, "write_state", Mock())

    with pytest.raises(RuntimeError, match="untracked Home Assistant process"):
        ha_staging.stop()

    kill.assert_not_called()
    assert pid_path.read_text(encoding="ascii") == "1287\n"


def test_stop_requires_and_accepts_exact_unmanaged_pid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Stop an unmanaged process only when its exact PID is confirmed."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    config_dir = tmp_path / "ha-config"
    config_dir.mkdir()
    _write_fake_process(
        proc_root,
        152924,
        ("/venv/bin/hass", "--config", str(config_dir)),
    )
    pid_path = tmp_path / "ha.pid"
    pid_path.write_text("1287\n", encoding="ascii")
    kill = Mock()

    def finish_process(_seconds: float) -> None:
        (proc_root / "152924" / "cmdline").unlink()

    monkeypatch.setattr(ha_staging, "PROC_ROOT", proc_root)
    monkeypatch.setattr(ha_staging, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(ha_staging, "PID_PATH", pid_path)
    monkeypatch.setattr(ha_staging.os, "kill", kill)
    monkeypatch.setattr(ha_staging.time, "sleep", finish_process)
    monkeypatch.setattr(ha_staging, "write_state", Mock())

    ha_staging.stop(expected_pid=152924)

    kill.assert_called_once_with(152924, ha_staging.signal.SIGTERM)
    assert not pid_path.exists()


def test_sync_refuses_to_replace_config_used_by_untracked_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unmanaged HA process must block destructive staging sync."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    staging_root = tmp_path / ".staging"
    config_dir = staging_root / "ha-config"
    _write_fake_process(
        proc_root,
        152924,
        ("/venv/bin/hass", "--config", str(config_dir)),
    )
    monkeypatch.setattr(ha_staging, "PROC_ROOT", proc_root)
    monkeypatch.setattr(ha_staging, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(ha_staging, "STAGING_ROOT", staging_root)

    with pytest.raises(RuntimeError, match="stop staging before syncing"):
        ha_staging.sync(source)

    assert not staging_root.exists()
