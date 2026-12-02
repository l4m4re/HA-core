#!/usr/bin/env python3
"""Manage the persistent Home Assistant staging instance."""

# This is a command-line controller; its public functions are CLI subcommands.
# ruff: noqa: D103

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
STAGING_ROOT = REPO_ROOT / ".staging"
CONFIG_DIR = STAGING_ROOT / "ha-config"
STATE_PATH = STAGING_ROOT / "state.json"
PID_PATH = STAGING_ROOT / "ha.pid"
LOG_PATH = STAGING_ROOT / "home-assistant.log"
LOG_MAX_BYTES = 64 * 1024 * 1024
LOG_MAX_ARCHIVES = 3
PROC_ROOT = Path("/proc")
STAGING_CORE_ROOT = STAGING_ROOT / "energy-history" / "ha-core-2026.11.3"
STAGING_PYTHON = (
    STAGING_ROOT / "energy-history" / "ha-core-2026.11.3-venv" / "bin" / "python"
)
STAGING_CORE_VERSION = "2026.11.3"
STAGING_CORE_COMMIT = "f0e332495eba34fc74960f8ea0ea87e617f90a49"
PEBLAR_READ_ONLY_CORE_COMMIT = "f0e332495eba34fc74960f8ea0ea87e617f90a49"
ENTITY_REGISTRY_PATH = CONFIG_DIR / ".storage" / "core.entity_registry"
LOVELACE_DASHBOARD_PATH = CONFIG_DIR / ".storage" / "lovelace.dashboard_staging"
LOVELACE_REGISTRY_PATH = CONFIG_DIR / ".storage" / "lovelace_dashboards"
STAGING_DASHBOARD_SOURCE = REPO_ROOT / "script" / "ha_staging_dashboard.json"
STAGING_AUTOMATIONS_SOURCE = REPO_ROOT / "script" / "ha_staging_automations.yaml"
GROWATT_ENTRY_NAME = "Growatt"
GROWATT_LEGACY_ENTITY_PREFIX = "growatt_tcp_canary_"
GROWATT_ENTITY_PREFIX = "growatt_"
GROWATT_POWER_CONTROL_KEY = "inverter_power_control"
P1_OLD_HOST = "p1-dongle-pro.local"
P1_CURRENT_HOST = "p1-dongle-pro.home"
CONTROL_AUTOMATION_IDS = (
    "peblar_solar_test_controller_dev",
    "peblar_restore_scheduled_charging_dev",
    "growatt_tou_planner_write_test_dev",
)
HARDWARE_WRITE_MARKERS = (
    ("action: growatt_modbus.write_", None),
    ("action: switch.turn_on", "switch.peblar_"),
    ("action: switch.turn_off", "switch.peblar_"),
    ("action: number.set_value", "number.peblar_"),
    ("action: select.select_option", "select.peblar_"),
    ("action: button.press", "button.peblar_"),
    ("action: homeassistant.turn_on", "peblar_"),
    ("action: homeassistant.turn_off", "peblar_"),
)
GROWATT_SOURCE = (
    REPO_ROOT
    / "external"
    / "Homeassistant-Growatt-Local-Modbus"
    / "custom_components"
    / "growatt_local"
)
GROWATT_MODBUS_REPOSITORY = Path("/workspaces/Growatt_ModbusTCP-ha-migration")
GROWATT_MODBUS_COMMIT = "a8e52506e5d9262027f38f3f9c18cf0380019366"
GROWATT_MODBUS_SOURCE = GROWATT_MODBUS_REPOSITORY / "custom_components" / "growatt_modbus"
TIGO_REPOSITORY = REPO_ROOT / "external" / "tigosolar-online"
TIGO_COMMIT = "cb8a996f18fc5c414626eb1a09deea01d49c2555"
TIGO_SOURCE = TIGO_REPOSITORY / "custom_components" / "tigo"
EMS_PROJECT_ROOT = REPO_ROOT / "external" / "home-energy-manager"
EMS_CONTRACT_SOURCE = EMS_PROJECT_ROOT / "ems_contract"
EMS_SHADOW_SOURCE = EMS_PROJECT_ROOT / "custom_components" / "ems_shadow"
CONTROL_DOMAINS = {
    "localtuya",
    "rpi_gpio_pwm",
    "rpi_power",
    "shelly",
    "tuya",
}
SENSITIVE_STORAGE = (
    ".storage/auth",
    ".storage/auth_provider.homeassistant",
    ".storage/http.auth",
    ".storage/onboarding",
    ".storage/core.uuid",
)


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def fail(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return 2


def validate_control_automation_content(content: str, source: str) -> None:
    if content != source:
        raise RuntimeError("staging automations differ from the guarded source file")

    lines = content.splitlines()
    for automation_id in CONTROL_AUTOMATION_IDS:
        marker = f"- id: {automation_id}"
        try:
            start = lines.index(marker)
        except ValueError as exc:
            raise RuntimeError(
                f"missing guarded staging automation: {automation_id}"
            ) from exc
        end = next(
            (
                index
                for index in range(start + 1, len(lines))
                if lines[index].startswith("- id: ")
            ),
            len(lines),
        )
        block = lines[start:end]
        if not any(line.strip() == "initial_state: false" for line in block):
            raise RuntimeError(
                f"staging control automation must be disabled by default: {automation_id}"
            )

    blocks: list[list[str]] = []
    for line in lines:
        if line.startswith("- id: "):
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
    for block in blocks:
        block_content = "\n".join(block)
        if any(
            action in block_content and (target is None or target in block_content)
            for action, target in HARDWARE_WRITE_MARKERS
        ) and not any(line.strip() == "initial_state: false" for line in block):
            automation_id = block[0].removeprefix("- id: ")
            raise RuntimeError(
                f"staging hardware-writing automation must be disabled by default: {automation_id}"
            )


def validate_peblar_startup_safety(
    entries: list[dict[str, Any]], *, allow_device_config_patch: bool = False
) -> None:
    has_enabled_entry = any(
        entry.get("domain") == "peblar" and entry.get("disabled_by") is None
        for entry in entries
    )
    if (
        has_enabled_entry
        and not allow_device_config_patch
        and STAGING_CORE_COMMIT != PEBLAR_READ_ONLY_CORE_COMMIT
    ):
        raise RuntimeError(
            "staging start blocked: the Peblar integration may PATCH charger "
            "config/user; use the reviewed read-only Core candidate or pass the "
            "explicit approval flag before startup"
        )


def validate_staging_runtime() -> tuple[Path, Path]:
    if not STAGING_CORE_ROOT.is_dir():
        raise RuntimeError(f"missing staging Core worktree: {STAGING_CORE_ROOT}")
    if not STAGING_PYTHON.is_file():
        raise RuntimeError(f"missing staging Python runtime: {STAGING_PYTHON}")

    validate_core_candidate()

    result = subprocess.run(
        [str(STAGING_PYTHON), "-m", "homeassistant", "--version"],
        cwd=STAGING_CORE_ROOT,
        capture_output=True,
        check=True,
        text=True,
    )
    version = result.stdout.strip()
    if version != STAGING_CORE_VERSION:
        raise RuntimeError(
            f"staging requires Home Assistant {STAGING_CORE_VERSION}, found {version}"
        )
    return STAGING_CORE_ROOT, STAGING_PYTHON


def validate_core_candidate() -> None:
    """Require staging to run the reviewed Core candidate commit."""
    try:
        result = subprocess.run(
            ["git", "-C", str(STAGING_CORE_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            check=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("cannot verify the staged Core candidate commit") from exc
    if result.stdout.strip() != STAGING_CORE_COMMIT:
        raise RuntimeError(
            "staging Core source is not pinned to the reviewed candidate commit "
            f"{STAGING_CORE_COMMIT}"
        )


def validate_growatt_candidate() -> None:
    """Require staging to load the reviewed Growatt integration commit."""
    try:
        result = subprocess.run(
            ["git", "-C", str(GROWATT_MODBUS_REPOSITORY), "rev-parse", "HEAD"],
            capture_output=True,
            check=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("cannot verify the staged Growatt candidate commit") from exc
    if result.stdout.strip() != GROWATT_MODBUS_COMMIT:
        raise RuntimeError(
            "staging Growatt source is not pinned to the reviewed candidate commit "
            f"{GROWATT_MODBUS_COMMIT}"
        )


def validate_tigo_candidate() -> None:
    """Require staging to load the reviewed Tigo integration commit."""
    try:
        result = subprocess.run(
            ["git", "-C", str(TIGO_REPOSITORY), "rev-parse", "HEAD"],
            capture_output=True,
            check=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("cannot verify the staged Tigo candidate commit") from exc
    if result.stdout.strip() != TIGO_COMMIT:
        raise RuntimeError(
            "staging Tigo source is not pinned to the reviewed candidate commit "
            f"{TIGO_COMMIT}"
        )


def require_staging_path(path: Path) -> None:
    resolved = path.resolve()
    root = STAGING_ROOT.resolve()
    if resolved == root or root not in resolved.parents:
        raise RuntimeError(f"refusing non-staging path: {path}")


def read_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {
            "schema": 1,
            "config_dir": str(CONFIG_DIR),
        }
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    state.pop("owner", None)
    state.pop("owner_expires_at", None)
    state.pop("mode", None)
    state.pop("control_armed", None)
    return state


def write_state(state: dict[str, Any]) -> None:
    STAGING_ROOT.mkdir(parents=True, exist_ok=True)
    temporary = STATE_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    temporary.replace(STATE_PATH)


def storage_path(relative: str) -> Path:
    path = CONFIG_DIR / relative
    require_staging_path(path)
    return path


def load_entries() -> dict[str, Any]:
    path = storage_path(".storage/core.config_entries")
    if not path.exists():
        return {
            "version": 1,
            "minor_version": 1,
            "key": "core.config_entries",
            "data": {"entries": []},
        }
    return json.loads(path.read_text(encoding="utf-8"))


def configure_growatt() -> None:
    path = storage_path(".storage/core.config_entries")
    if not path.exists():
        return
    document = load_entries()
    found = False
    for entry in document.get("data", {}).get("entries", []):
        if entry.get("domain") != "growatt_local":
            if entry.get("domain") != "growatt_modbus":
                continue
            found = True
            entry["title"] = GROWATT_ENTRY_NAME
            entry.setdefault("data", {})["name"] = GROWATT_ENTRY_NAME
            continue
        found = True
        data = entry.setdefault("data", {})
        data["ip_address"] = "192.168.1.148"
        data["port"] = 5021
        data["address"] = 1
        data[GROWATT_POWER_CONTROL_KEY] = False
        entry.setdefault("options", {})[GROWATT_POWER_CONTROL_KEY] = False
        entry["disabled_by"] = None
    if found:
        path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def growatt_power_control_enabled(entry: dict[str, Any]) -> bool:
    """Resolve the setting in the same precedence order as the integration."""
    data = entry.get("data", {})
    options = entry.get("options", {})
    return bool(
        options.get(
            GROWATT_POWER_CONTROL_KEY,
            data.get(GROWATT_POWER_CONTROL_KEY, False),
        )
    )


def migrate_growatt_identity() -> None:
    """Rename the disposable staging Modbus identity and its Recorder metadata."""

    changes: list[tuple[str, str]] = []
    registry_path = storage_path(".storage/core.entity_registry")
    if registry_path.exists():
        document = json.loads(registry_path.read_text(encoding="utf-8"))
        entities = document.get("data", {}).get("entities", [])
        entries = load_entries().get("data", {}).get("entries", [])
        legacy_entry_ids = {
            entry.get("entry_id")
            for entry in entries
            if entry.get("domain") == "growatt_local"
        }
        existing = {entity.get("entity_id") for entity in entities}
        for entity in entities:
            entity_id = entity.get("entity_id")
            if (
                not isinstance(entity_id, str)
                or GROWATT_LEGACY_ENTITY_PREFIX not in entity_id
            ):
                continue
            replacement = entity_id.replace(
                GROWATT_LEGACY_ENTITY_PREFIX, GROWATT_ENTITY_PREFIX
            )
            if replacement in existing and replacement != entity_id:
                conflicting = next(
                    candidate
                    for candidate in entities
                    if candidate.get("entity_id") == replacement
                )
                if conflicting.get("config_entry_id") not in legacy_entry_ids:
                    raise RuntimeError(f"staging entity-ID collision: {replacement}")
                domain, _, object_id = replacement.partition(".")
                legacy_replacement = f"{domain}.growatt_local_{object_id}"
                if legacy_replacement in existing:
                    raise RuntimeError(
                        f"staging legacy entity-ID collision: {legacy_replacement}"
                    )
                conflicting["entity_id"] = legacy_replacement
                existing.remove(replacement)
                existing.add(legacy_replacement)
                changes.append((replacement, legacy_replacement))
            changes.append((entity_id, replacement))
            existing.add(replacement)
            entity["entity_id"] = replacement
        for entity in document.get("data", {}).get("deleted_entities", []):
            entity_id = entity.get("entity_id")
            if isinstance(entity_id, str) and GROWATT_LEGACY_ENTITY_PREFIX in entity_id:
                replacement = entity_id.replace(
                    GROWATT_LEGACY_ENTITY_PREFIX, GROWATT_ENTITY_PREFIX
                )
                changes.append((entity_id, replacement))
                entity["entity_id"] = replacement
        if changes:
            temporary = registry_path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(document, indent=2) + "\n", encoding="utf-8"
            )
            temporary.replace(registry_path)

    database_path = CONFIG_DIR / "home-assistant_v2.db"
    if not database_path.exists():
        return

    with sqlite3.connect(database_path) as connection:
        for old_id, new_id in changes:
            connection.execute(
                "UPDATE states_meta SET entity_id = ? WHERE entity_id = ?",
                (new_id, old_id),
            )
            connection.execute(
                "UPDATE statistics_meta SET statistic_id = ? WHERE statistic_id = ?",
                (new_id, old_id),
            )
        connection.commit()


def install_staging_dashboard() -> None:
    """Install the bounded engineering dashboard in staging storage."""

    if not STAGING_DASHBOARD_SOURCE.exists():
        return
    config = json.loads(STAGING_DASHBOARD_SOURCE.read_text(encoding="utf-8"))
    dashboard = {
        "version": 1,
        "minor_version": 1,
        "key": "lovelace.dashboard_staging",
        "data": {"config": config},
    }
    LOVELACE_DASHBOARD_PATH.write_text(
        json.dumps(dashboard, indent=2) + "\n", encoding="utf-8"
    )

    if not LOVELACE_REGISTRY_PATH.exists():
        return
    registry = json.loads(LOVELACE_REGISTRY_PATH.read_text(encoding="utf-8"))
    items = registry.setdefault("data", {}).setdefault("items", [])
    staging_item = {
        "id": "dashboard_staging",
        "show_in_sidebar": True,
        "icon": "mdi:solar-power",
        "title": "Growatt DEV",
        "require_admin": False,
        "mode": "storage",
        "url_path": "growatt-staging",
    }
    if staging_item not in items:
        items[:] = [item for item in items if item.get("id") != staging_item["id"]]
        items.append(staging_item)
        LOVELACE_REGISTRY_PATH.write_text(
            json.dumps(registry, indent=2) + "\n", encoding="utf-8"
        )


def link_staging_component(source: Path, name: str) -> None:
    destination = CONFIG_DIR / "custom_components" / name
    if destination.is_symlink() or destination.exists():
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        else:
            destination.unlink()
    destination.symlink_to(source)


def apply_staging_overrides(reset_sensitive_storage: bool = False) -> None:
    require_staging_path(CONFIG_DIR)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    custom_components = CONFIG_DIR / "custom_components"
    custom_components.mkdir(parents=True, exist_ok=True)
    link_staging_component(GROWATT_SOURCE, "growatt_local")
    link_staging_component(GROWATT_MODBUS_SOURCE, "growatt_modbus")
    link_staging_component(EMS_CONTRACT_SOURCE, "ems_contract")
    link_staging_component(EMS_SHADOW_SOURCE, "ems_shadow")

    if reset_sensitive_storage:
        for relative in SENSITIVE_STORAGE:
            path = CONFIG_DIR / relative
            if path.exists() or path.is_symlink():
                path.unlink()

    if STAGING_AUTOMATIONS_SOURCE.exists():
        shutil.copy2(STAGING_AUTOMATIONS_SOURCE, CONFIG_DIR / "automations.yaml")
    else:
        (CONFIG_DIR / "automations.yaml").write_text("[]\n", encoding="utf-8")
    rest_config = CONFIG_DIR / "rest.yaml"
    if rest_config.is_symlink():
        raise RuntimeError("refusing a symlinked staging REST configuration")
    if not rest_config.exists():
        rest_config.write_text("[]\n", encoding="utf-8")
    elif rest_config.is_file():
        rest_content = rest_config.read_text(encoding="utf-8")
        if P1_OLD_HOST in rest_content:
            rest_config.write_text(
                rest_content.replace(P1_OLD_HOST, P1_CURRENT_HOST),
                encoding="utf-8",
            )
    else:
        raise RuntimeError("staging REST configuration is not a regular file")
    (CONFIG_DIR / "scripts.yaml").write_text("{}\n", encoding="utf-8")
    (CONFIG_DIR / "scenes.yaml").write_text("[]\n", encoding="utf-8")
    (CONFIG_DIR / "configuration.yaml").write_text(
        """# Generated by script/ha-staging.py; production YAML is kept in .ha-staging-source.
homeassistant:
  name: Home Assistant STAGING
  unit_system: metric
  time_zone: Europe/Amsterdam
  internal_url: http://localhost:8123
default_config:
frontend:
  themes: !include_dir_merge_named themes
automation: !include automations.yaml
script: []
scene: []
python_script:
rest: !include rest.yaml
input_boolean:
  peblar_solar_test_armed:
    name: Peblar solar test armed
    icon: mdi:solar-power
    initial: false
  peblar_solar_session_active:
    name: Peblar solar session active
    icon: mdi:ev-station
    initial: false
  growatt_tou_write_test_armed:
    name: Growatt TOU planner write test armed
    icon: mdi:battery-clock
    initial: false
  growatt_tou_write_test_done:
    name: Growatt TOU planner write test done
    icon: mdi:check-circle-outline
    initial: false
input_number:
  peblar_solar_battery_target_soc:
    name: Peblar solar battery target SoC
    icon: mdi:battery-high
    min: 5
    max: 95
    step: 1
    mode: slider
    initial: 90
input_text:
  peblar_solar_relay_switch_history:
    name: Peblar solar relay switch history
    icon: mdi:swap-vertical
    max: 255
    mode: text
    initial: ""
input_button:
  peblar_restore_night_schedule:
    name: Restore Peblar night schedule
    icon: mdi:calendar-clock
sensor:
  - platform: ems_shadow
logger:
  default: info
  logs:
    custom_components.growatt_local: debug
    custom_components.ems_shadow: info
    pymodbus: debug
recorder:
  purge_keep_days: 30
""",
        encoding="utf-8",
    )

    document = load_entries()
    for entry in document.get("data", {}).get("entries", []):
        if entry.get("domain") in CONTROL_DOMAINS:
            entry["disabled_by"] = "user"
    path = storage_path(".storage/core.config_entries")
    if path.exists():
        path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    configure_growatt()
    migrate_growatt_identity()
    install_staging_dashboard()


def sync(source: Path) -> None:
    source = source.resolve()
    if not source.is_dir():
        raise RuntimeError(f"source is not a directory: {source}")
    if source == CONFIG_DIR.resolve() or CONFIG_DIR.resolve() in source.parents:
        raise RuntimeError("staging config cannot be its own sync source")
    if process_running():
        raise RuntimeError("stop staging before syncing a new source snapshot")
    STAGING_ROOT.mkdir(parents=True, exist_ok=True)
    snapshot = STAGING_ROOT / "source-snapshot"
    require_staging_path(snapshot)
    if snapshot.exists():
        shutil.rmtree(snapshot)
    subprocess.run(
        ["rsync", "-a", "--delete", f"{source}/", f"{snapshot}/"],
        check=True,
    )
    if CONFIG_DIR.exists():
        shutil.rmtree(CONFIG_DIR)
    shutil.copytree(snapshot, CONFIG_DIR, symlinks=True)
    source_record = CONFIG_DIR / ".ha-staging-source"
    source_record.mkdir(exist_ok=True)
    for filename in (
        "configuration.yaml",
        "automations.yaml",
        "scripts.yaml",
        "scenes.yaml",
    ):
        original = snapshot / filename
        if original.exists():
            shutil.copy2(original, source_record / filename)
    state = read_state()
    state.update(
        {
            "schema": 1,
            "config_dir": str(CONFIG_DIR),
            "source_snapshot": str(snapshot),
            "synced_from": str(source),
            "synced_at": now_iso(),
        }
    )
    write_state(state)
    apply_staging_overrides(reset_sensitive_storage=True)
    print(f"staging_config={CONFIG_DIR}")
    print("growatt_actuator_controls=disabled")
    print("control_automations=disabled_by_default")
    print("Growatt endpoint=192.168.1.148:5021 unit=1")


def validate(state: dict[str, Any]) -> None:
    if not CONFIG_DIR.is_dir():
        raise RuntimeError(f"staging config does not exist: {CONFIG_DIR}")
    validate_growatt_candidate()
    validate_tigo_candidate()
    if CONFIG_DIR.resolve() == Path("/config").resolve():
        raise RuntimeError("staging config resolves to production /config")
    if "5020" in (CONFIG_DIR / "configuration.yaml").read_text(encoding="utf-8"):
        raise RuntimeError("staging YAML contains the production Growatt port")
    automation_path = CONFIG_DIR / "automations.yaml"
    automation_content = automation_path.read_text(encoding="utf-8")
    if STAGING_AUTOMATIONS_SOURCE.is_file():
        validate_control_automation_content(
            automation_content,
            STAGING_AUTOMATIONS_SOURCE.read_text(encoding="utf-8"),
        )
    elif automation_content.strip() != "[]":
        raise RuntimeError(
            "staging automations must be empty when no source is present"
        )

    rest_content = (CONFIG_DIR / "rest.yaml").read_text(encoding="utf-8")
    if P1_OLD_HOST in rest_content or P1_CURRENT_HOST not in rest_content:
        raise RuntimeError("staging P1 REST source must use p1-dongle-pro.home")

    entries = load_entries().get("data", {}).get("entries", [])
    growatt_found = False
    growatt_modbus_found = False
    for entry in entries:
        if entry.get("domain") == "growatt_modbus":
            growatt_modbus_found = True
            data = entry.get("data", {})
            if data.get("host") != "192.168.1.148" or data.get("port") != 5021:
                raise RuntimeError(
                    "Growatt Modbus staging entry must use 192.168.1.148:5021"
                )
            if entry.get("disabled_by") is not None:
                raise RuntimeError("Growatt Modbus telemetry entry must be enabled")
            if entry.get("title") != GROWATT_ENTRY_NAME:
                raise RuntimeError("staging Modbus entry is not named Growatt")
            if data.get("name") != GROWATT_ENTRY_NAME:
                raise RuntimeError("staging Modbus data name is not Growatt")
            continue
        if entry.get("domain") != "growatt_local":
            continue
        growatt_found = True
        data = entry.get("data", {})
        if data.get("port") != 5021 or data.get("ip_address") != "192.168.1.148":
            raise RuntimeError(
                "Growatt staging entry is not pinned to 192.168.1.148:5021"
            )
        if growatt_power_control_enabled(entry):
            raise RuntimeError(
                "legacy Growatt power controls must be disabled in staging"
            )
    if not growatt_found:
        raise RuntimeError("staging source has no growatt_local config entry")
    if not growatt_modbus_found:
        raise RuntimeError("staging source has no growatt_modbus config entry")
    for name, source in (
        ("growatt_modbus", GROWATT_MODBUS_SOURCE),
        ("tigo", TIGO_SOURCE),
        ("ems_contract", EMS_CONTRACT_SOURCE),
        ("ems_shadow", EMS_SHADOW_SOURCE),
    ):
        component_path = CONFIG_DIR / "custom_components" / name
        if (
            not component_path.is_symlink()
            or component_path.resolve() != source.resolve()
        ):
            raise RuntimeError(f"staging {name} source link is invalid")
    if "platform: ems_shadow" not in (CONFIG_DIR / "configuration.yaml").read_text(
        encoding="utf-8"
    ):
        raise RuntimeError("staging YAML does not load the EMS shadow sensors")
    if ENTITY_REGISTRY_PATH.exists() and GROWATT_LEGACY_ENTITY_PREFIX in (
        ENTITY_REGISTRY_PATH.read_text(encoding="utf-8")
    ):
        raise RuntimeError(
            "staging entity registry still contains the temporary Growatt identity"
        )


def _matches_staging_process(pid: int) -> bool:
    try:
        arguments = (PROC_ROOT / str(pid) / "cmdline").read_bytes().split(b"\0")
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise RuntimeError(
            f"cannot inspect Home Assistant process {pid}: {exc}"
        ) from exc
    arguments = [argument for argument in arguments if argument]
    if not arguments:
        return False

    config_argument: bytes | None = None
    for index, argument in enumerate(arguments):
        if argument in {b"--config", b"-c"} and index + 1 < len(arguments):
            config_argument = arguments[index + 1]
            break
        if argument.startswith(b"--config="):
            config_argument = argument.partition(b"=")[2]
            break
    if config_argument is None:
        return False
    if Path(os.fsdecode(config_argument)).resolve() != CONFIG_DIR.resolve():
        return False

    executable = Path(os.fsdecode(arguments[0])).name
    console_script = (
        len(arguments) > 1 and Path(os.fsdecode(arguments[1])).name == "hass"
    )
    return (
        executable == "hass"
        or console_script
        or any(
            argument == b"-m"
            and index + 1 < len(arguments)
            and arguments[index + 1] == b"homeassistant"
            for index, argument in enumerate(arguments)
        )
    )


def staging_process_pids() -> list[int]:
    """Find Home Assistant processes that use the staging config directory."""
    try:
        entries = tuple(PROC_ROOT.iterdir())
    except OSError as exc:
        raise RuntimeError(f"cannot inspect process table {PROC_ROOT}: {exc}") from exc
    pids = [
        int(entry.name)
        for entry in entries
        if entry.name.isdecimal() and _matches_staging_process(int(entry.name))
    ]
    return sorted(pids)


def managed_staging_pid() -> int | None:
    """Return the PID-file process only when it still matches the staging config."""
    try:
        pid = int(PID_PATH.read_text(encoding="ascii"))
    except OSError, ValueError:
        return None
    return pid if _matches_staging_process(pid) else None


def process_running() -> bool:
    return bool(staging_process_pids())


def rotate_staging_log() -> None:
    """Rotate the launcher log before opening a new staging process."""
    if LOG_PATH.is_symlink():
        raise RuntimeError("refusing to rotate a symlinked staging log")
    try:
        if LOG_PATH.stat().st_size < LOG_MAX_BYTES:
            return
    except FileNotFoundError:
        return

    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    archive = LOG_PATH.with_name(f"{LOG_PATH.name}.{timestamp}")
    LOG_PATH.replace(archive)
    archives = sorted(
        (
            path
            for path in STAGING_ROOT.glob(f"{LOG_PATH.name}.*")
            if path.is_file() and not path.is_symlink()
        ),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for old_archive in archives[LOG_MAX_ARCHIVES:]:
        old_archive.unlink()


def start(*, allow_peblar_device_config_patch: bool = False) -> None:
    core_root, python = validate_staging_runtime()
    state = read_state()
    validate(state)
    if process_running():
        pid = managed_staging_pid()
        if pid is None:
            raise RuntimeError(
                "an untracked Home Assistant process uses the staging config; "
                "refusing to start a second instance"
            )
        print(f"already_running_pid={pid}")
        print("url=http://localhost:8123")
        return
    entries = load_entries().get("data", {}).get("entries", [])
    validate_peblar_startup_safety(
        entries, allow_device_config_patch=allow_peblar_device_config_patch
    )
    STAGING_ROOT.mkdir(parents=True, exist_ok=True)
    rotate_staging_log()
    PID_PATH.unlink(missing_ok=True)
    log = LOG_PATH.open("a", encoding="utf-8")
    process = subprocess.Popen(
        [
            str(python),
            "-u",
            "-m",
            "homeassistant",
            "--config",
            str(CONFIG_DIR),
            "--skip-pip",
            "--log-no-color",
        ],
        cwd=core_root,
        env={
            **os.environ,
            "PYTHONUNBUFFERED": "1",
        },
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    PID_PATH.write_text(f"{process.pid}\n", encoding="ascii")
    print(f"pid={process.pid}")
    print("url=http://localhost:8123")
    print(f"ha_core_version={STAGING_CORE_VERSION}")
    print("growatt_actuator_controls=disabled")
    print("control_automations=disabled_by_default")
    print(
        "peblar_device_config_patch=approved"
        if allow_peblar_device_config_patch
        else "peblar_device_config_patch=not_authorized"
    )
    print(f"log={LOG_PATH}")


def stop(*, expected_pid: int | None = None) -> None:
    pids = staging_process_pids()
    try:
        pid = int(PID_PATH.read_text(encoding="ascii"))
    except OSError, ValueError:
        pid = None

    if expected_pid is not None:
        if pid is not None and pid != expected_pid and _matches_staging_process(pid):
            raise RuntimeError(
                f"PID file points to {pid}, not requested staging pid={expected_pid}"
            )
        if pids != [expected_pid]:
            raise RuntimeError(
                f"requested pid={expected_pid} does not uniquely match staging "
                f"processes {pids}"
            )
        pid = expected_pid

    if pids and (pid is None or pid not in pids):
        raise RuntimeError(
            f"untracked Home Assistant process(es) use the staging config: {pids}; "
            "refusing to stop or remove the PID file"
        )
    if pid is not None and pid in pids:
        os.kill(pid, signal.SIGTERM)
        print(f"stopping pid={pid}")
        for _ in range(30):
            if not _matches_staging_process(pid):
                break
            time.sleep(1)
        if _matches_staging_process(pid):
            raise RuntimeError(
                f"staging Home Assistant pid={pid} did not stop; PID file preserved"
            )
    elif PID_PATH.exists():
        print("removing stale staging PID file")
    else:
        print("staging Home Assistant is not running")
    if PID_PATH.exists():
        PID_PATH.unlink()
    write_state(read_state())


def restart(
    *,
    expected_pid: int | None = None,
    allow_peblar_device_config_patch: bool = False,
) -> None:
    """Restart staging without changing its persistent configuration."""

    if not process_running():
        if expected_pid is not None:
            raise RuntimeError(f"expected staging pid={expected_pid} is not running")
        start(allow_peblar_device_config_patch=allow_peblar_device_config_patch)
        return
    validate_staging_runtime()
    validate(read_state())
    entries = load_entries().get("data", {}).get("entries", [])
    validate_peblar_startup_safety(
        entries, allow_device_config_patch=allow_peblar_device_config_patch
    )
    stop(expected_pid=expected_pid)
    start(allow_peblar_device_config_patch=allow_peblar_device_config_patch)


def reset_recorder() -> None:
    state = read_state()
    validate(state)
    if process_running():
        raise RuntimeError("stop staging before resetting its Recorder")
    for name in (
        "home-assistant_v2.db",
        "home-assistant_v2.db-shm",
        "home-assistant_v2.db-wal",
    ):
        path = CONFIG_DIR / name
        if path.exists():
            path.unlink()
    print("staging Recorder files removed; production Recorder was not touched")


def status() -> None:
    pids = staging_process_pids()
    managed_pid = managed_staging_pid()
    state: dict[str, Any] = {}
    validation_error = None
    try:
        state = read_state()
        validate(state)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
        validation_error = f"{type(exc).__name__}: {exc}"
    print(
        json.dumps(
            {
                **state,
                "running": bool(pids),
                "managed": managed_pid is not None,
                "managed_pid": managed_pid,
                "detected_pids": pids,
                "config_valid": validation_error is None,
                "validation_error": validation_error,
                "url": "http://localhost:8123",
            },
            indent=2,
        )
    )


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    sync_parser = sub.add_parser(
        "sync", help="copy a production snapshot into persistent staging"
    )
    sync_parser.add_argument("source", type=Path)
    start_parser = sub.add_parser("start")
    start_parser.add_argument(
        "--allow-peblar-device-config-patch",
        action="store_true",
        help="authorize Peblar setup to change charger API/access configuration",
    )
    stop_parser = sub.add_parser("stop")
    stop_parser.add_argument(
        "--expected-pid",
        type=int,
        help="stop this exact otherwise-unmanaged staging HA process",
    )
    restart_parser = sub.add_parser("restart")
    restart_parser.add_argument(
        "--expected-pid",
        type=int,
        help="stop this exact otherwise-unmanaged staging HA process",
    )
    restart_parser.add_argument(
        "--allow-peblar-device-config-patch",
        action="store_true",
        help="authorize Peblar setup to change charger API/access configuration",
    )
    sub.add_parser("status")
    sub.add_parser("reset-recorder")
    return ap


def main() -> int:
    args = parser().parse_args()
    try:
        if args.command == "sync":
            sync(args.source)
        elif args.command == "start":
            start(
                allow_peblar_device_config_patch=(args.allow_peblar_device_config_patch)
            )
        elif args.command == "stop":
            stop(expected_pid=args.expected_pid)
        elif args.command == "restart":
            restart(
                expected_pid=args.expected_pid,
                allow_peblar_device_config_patch=(
                    args.allow_peblar_device_config_patch
                ),
            )
        elif args.command == "status":
            status()
        elif args.command == "reset-recorder":
            reset_recorder()
        else:  # pragma: no cover - argparse enforces the command tree
            return fail("unknown command")
    except (
        OSError,
        RuntimeError,
        subprocess.CalledProcessError,
        json.JSONDecodeError,
    ) as exc:
        return fail(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
