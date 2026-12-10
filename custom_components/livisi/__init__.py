"""The Livisi Smart Home integration."""

from __future__ import annotations

from typing import Final

import voluptuous as vol

from homeassistant import core
from homeassistant.components import persistent_notification
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    ConfigEntryAuthFailed,
    ServiceValidationError,
)
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from livisi import WrongCredentialException
from livisi import connect as livisi_connect
from livisi.livisi_device import LivisiDevice


from .const import DOMAIN, LOGGER, SWITCH_DEVICE_TYPES
from .coordinator import LivisiConfigEntry, LivisiDataUpdateCoordinator

SERVICE_REMAP_DEVICES = "remap_devices"

REMAP_DEVICES_SCHEMA = vol.Schema(
    {
        vol.Optional("new_host"): str,
        vol.Optional("new_password"): str,
        vol.Optional("device_map"): {str: str},
        vol.Optional("entity_map"): {str: str},
        vol.Optional("serial_map"): {str: str},
        vol.Optional("dry_run", default=True): bool,
        vol.Optional("ignore_issues", default=False): bool,
    }
)

NOTIFICATION_ID = "livisi_remap_devices_issues"

SERVICE_RESOLVE_SERIAL_CONFLICT = "resolve_serial_conflict"

RESOLVE_SERIAL_CONFLICT_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): str,
        vol.Required("action"): vol.In(["merge", "add_as_new"]),
    }
)

# Keyword -> candidate capability type names, used to work out which live
# capability a (device-based) entity's unique_id should be remapped to, since
# the entity registry does not expose device_class/original entity attributes.
# See _async_build_mapping for how these are used.
BINARY_SENSOR_KEYWORDS = [
    (["tur", "tür", "fenster"], ["WindowDoorSensor"]),
    (["rauch"], ["SmokeDetectorSensor"]),
    (["bewegung"], ["MotionDetectionSensor"]),
]
SENSOR_KEYWORDS = [
    (["temperatur"], ["RoomTemperature", "TemperatureSensor"]),
    (["feuchtigkeit"], ["RoomHumidity", "HumiditySensor"]),
    (["helligkeit", "luminance"], ["LuminanceSensor"]),
]
DOMAIN_CAPABILITY_CANDIDATES = {
    "switch": ["SwitchActuator"],
    "light": ["SwitchActuator"],
    "climate": ["RoomSetpoint"],
    "cover": ["RollerShutterActuator"],
    "siren": ["AlarmActuator"],
    "event": ["PushButtonSensor"],
}


def _keyword_candidates(text: str, table: list[tuple[list[str], list[str]]]) -> list[str]:
    text = text.lower()
    for keywords, candidates in table:
        if any(k in text for k in keywords):
            return candidates
    return []


async def _async_build_mapping(
    hass: HomeAssistant, host: str, password: str
) -> tuple[dict[str, str], dict[str, str], dict[str, str], list[dict]]:
    """Fetch the live device list from `host` and match it, by name, against
    the integration's existing device/entity registry rows -- producing the
    same device_map/entity_map/serial_map that used to be assembled by hand
    outside Home Assistant. Returns (device_map, entity_map, serial_map, issues),
    where issues lists devices/entities that could not be matched automatically.
    """
    connection = await livisi_connect(host, password)
    try:
        live_devices: list[LivisiDevice] = await connection.async_get_devices()
    finally:
        await connection.close()

    live_by_serial: dict[str, list[LivisiDevice]] = {}
    live_by_name: dict[str, list[LivisiDevice]] = {}
    for d in live_devices:
        if d.serial_number:
            live_by_serial.setdefault(d.serial_number, []).append(d)
        if d.name:
            live_by_name.setdefault(d.name, []).append(d)

    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)

    old_devices = [
        entry
        for entry in device_registry.devices.values()
        if any(ident[0] == DOMAIN for ident in entry.identifiers)
    ]

    device_map: dict[str, str] = {}
    serial_map: dict[str, str] = {}
    entity_map: dict[str, str] = {}
    issues: list[dict] = []

    # First pass: work out which live device each old device would match,
    # without committing anything yet. Two old registry rows can share the
    # same name (e.g. stale duplicate rows left over from an earlier partial
    # migration) and both uniquely match the one live device that name now
    # belongs to; that is a collision, not two valid matches, and must be
    # caught before either is written -- otherwise both old rows would end
    # up pointing at the same new identifier.
    provisional: dict[str, tuple] = {}  # old_id -> (old_device, name, match_kind, live_device)
    claims: dict[str, list[str]] = {}  # live_device.id -> [old_id, ...]

    for old_device in old_devices:
        old_id = next(ident[1] for ident in old_device.identifiers if ident[0] == DOMAIN)
        name = old_device.name_by_user or old_device.name

        # Prefer matching by serial number -- unambiguous and survives a
        # rename -- falling back to matching by name when the old registry
        # row has no serial on file (e.g. it predates the serial_number
        # patch, as is the case for every device from before this feature).
        match_kind = "serial"
        candidates = live_by_serial.get(old_device.serial_number, []) if old_device.serial_number else []
        if not candidates:
            match_kind = "name"
            candidates = live_by_name.get(name, [])

        if len(candidates) != 1:
            issues.append(
                {
                    "kind": "device",
                    "name": name,
                    "old_id": old_id,
                    "match_kind": match_kind,
                    "status": "ambiguous" if candidates else "not_found",
                    "candidate_count": len(candidates),
                }
            )
            continue

        live_device = candidates[0]
        provisional[old_id] = (old_device, name, match_kind, live_device)
        claims.setdefault(live_device.id, []).append(old_id)

    for old_id, (old_device, name, match_kind, live_device) in provisional.items():
        claimants = claims[live_device.id]
        if len(claimants) > 1:
            # A disabled duplicate (no entities, switched off by the user) is a
            # reasonable, common case to resolve automatically: if exactly one
            # claimant is still enabled, it is the "real" one, and the disabled
            # duplicates are left unmapped rather than blocking the whole run.
            enabled_claimants = [
                cid for cid in claimants if provisional[cid][0].disabled_by is None
            ]
            if len(enabled_claimants) == 1:
                if old_id != enabled_claimants[0]:
                    issues.append(
                        {
                            "kind": "device",
                            "name": name,
                            "old_id": old_id,
                            "match_kind": match_kind,
                            "status": "skipped_disabled_duplicate",
                            "new_id": live_device.id,
                            "mapped_old_id_instead": enabled_claimants[0],
                        }
                    )
                    continue
                # old_id is the one enabled claimant: fall through and map it.
            else:
                issues.append(
                    {
                        "kind": "device",
                        "name": name,
                        "old_id": old_id,
                        "match_kind": match_kind,
                        "status": "collision",
                        "conflicting_old_ids": claimants,
                        "new_id": live_device.id,
                    }
                )
                continue

        device_map[old_id] = live_device.id
        if live_device.serial_number:
            serial_map[old_id] = live_device.serial_number

        partial_entity_map, partial_issues = _match_entities_for_device(
            entity_registry, old_device.id, old_id, live_device
        )
        entity_map.update(partial_entity_map)
        issues.extend(partial_issues)

    return device_map, entity_map, serial_map, issues


def _match_entities_for_device(
    entity_registry: er.EntityRegistry,
    old_device_ha_id: str,
    old_id: str,
    live_device: LivisiDevice,
) -> tuple[dict[str, str], list[dict]]:
    """Work out entity_map updates for one old device matched to one live device.

    old_device_ha_id is the HA device-registry row id (DeviceEntry.id) of the
    old device; old_id is its livisi identifier ((DOMAIN, old_id)). Shared by
    the bulk remap_devices mapping builder and the single-device serial
    conflict resolver in _async_resolve_serial_conflict.
    """
    entity_map: dict[str, str] = {}
    issues: list[dict] = []
    used_capability_ids: set[str] = set()

    for entity_entry in entity_registry.entities.values():
        if entity_entry.device_id != old_device_ha_id or entity_entry.platform != DOMAIN:
            continue
        unique_id = entity_entry.unique_id
        entity_domain = entity_entry.entity_id.split(".", 1)[0]

        if unique_id.startswith(old_id):
            entity_map[unique_id] = unique_id.replace(old_id, live_device.id, 1)
            continue

        text = entity_entry.entity_id + " " + (entity_entry.original_name or "")
        if entity_domain in DOMAIN_CAPABILITY_CANDIDATES:
            cap_candidates = DOMAIN_CAPABILITY_CANDIDATES[entity_domain]
        elif entity_domain == "binary_sensor":
            cap_candidates = _keyword_candidates(text, BINARY_SENSOR_KEYWORDS)
        elif entity_domain == "sensor":
            cap_candidates = _keyword_candidates(text, SENSOR_KEYWORDS)
        else:
            cap_candidates = []

        new_capability_id = None
        for cap_type in cap_candidates:
            cap_id = live_device.capabilities.get(cap_type)
            if cap_id and cap_id not in used_capability_ids:
                new_capability_id = cap_id
                break

        if new_capability_id:
            used_capability_ids.add(new_capability_id)
            entity_map[unique_id] = new_capability_id
        else:
            issues.append(
                {
                    "kind": "entity",
                    "entity_id": entity_entry.entity_id,
                    "unique_id": unique_id,
                    "old_device": old_id,
                    "status": "not_found",
                }
            )

    return entity_map, issues


def _apply_entity_map(
    entity_registry: er.EntityRegistry, entity_map: dict[str, str], dry_run: bool
) -> list[dict]:
    """Apply (or, if dry_run, just report) an old_unique_id -> new_unique_id map."""
    entities_by_unique_id = {
        entry.unique_id: entry
        for entry in entity_registry.entities.values()
        if entry.platform == DOMAIN
    }
    results: list[dict] = []
    for old_unique_id, new_unique_id in entity_map.items():
        entry = entities_by_unique_id.get(old_unique_id)
        if entry is None:
            results.append(
                {"old_unique_id": old_unique_id, "new_unique_id": new_unique_id, "status": "not_found"}
            )
            continue
        if not dry_run:
            try:
                entity_registry.async_update_entity(entry.entity_id, new_unique_id=new_unique_id)
            except ValueError as err:
                results.append(
                    {
                        "old_unique_id": old_unique_id,
                        "new_unique_id": new_unique_id,
                        "entity_id": entry.entity_id,
                        "status": "error",
                        "error": str(err),
                    }
                )
                continue
        results.append(
            {
                "old_unique_id": old_unique_id,
                "new_unique_id": new_unique_id,
                "entity_id": entry.entity_id,
                "status": "ok",
            }
        )
    return results


PLATFORMS: Final = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.EVENT,
    Platform.SIREN,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.BUTTON,
]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register integration-wide services.

    Registered here (not in async_setup_entry) so remap_devices stays callable
    even while a config entry's own connection to the SHC is failing or has
    not been (re)pointed at a new host yet -- that is precisely the window in
    which a post-reset migration needs to run, before the entry ever connects
    to the new SHC and auto-creates fresh device/entity registry rows for it.
    """
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMAP_DEVICES,
        _async_remap_devices,
        schema=REMAP_DEVICES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RESOLVE_SERIAL_CONFLICT,
        _async_resolve_serial_conflict,
        schema=RESOLVE_SERIAL_CONFLICT_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def async_setup_entry(hass: core.HomeAssistant, entry: LivisiConfigEntry) -> bool:
    """Set up Livisi Smart Home from a config entry."""
    coordinator = LivisiDataUpdateCoordinator(hass, entry)
    try:
        await coordinator.async_setup()
    except WrongCredentialException:
        # If the credentials are wrong, trigger reconfiguration
        raise ConfigEntryAuthFailed("Invalid credentials, please reconfigure.")
    except Exception as exception:
        LOGGER.error(exception, exc_info=True)
        raise ConfigEntryNotReady(exception) from exception

    entry.runtime_data = coordinator
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    controller = coordinator.aiolivisi.controller
    controller_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        model=f"SHC {controller.controller_type}",
        sw_version=controller.os_version,
        manufacturer="Livisi",
        name=f"SHC {controller.controller_type} {controller.serial_number}",
        configuration_url=f"http://{coordinator.active_host}",
    )
    # The internal device registry UUID of the SHC hub. via_device_id must
    # reference this registered device id (not a (DOMAIN, ...) identifier tuple).
    coordinator.controller_registry_id = controller_device.id

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as exception:
        LOGGER.error("Initial data refresh failed: %s", exception, exc_info=True)
        raise ConfigEntryNotReady(exception) from exception

    LOGGER.info(
        "Livisi Smart Home Controller %s %s (%s) connected successfully",
        controller.controller_type,
        controller.os_version,
        coordinator.active_host,
    )
    LOGGER.debug(coordinator.data)

    # Remove devices that have no entities (because they were removed)
    for device_entry in dr.async_entries_for_config_entry(
        device_registry, entry.entry_id
    ):
        device_id = device_entry.id
        is_shc = device_entry.via_device_id is None
        if not is_shc and device_id not in coordinator.devices:
            entities = er.async_entries_for_device(
                entity_registry, device_id, include_disabled_entities=True
            )
            if len(entities) == 0:
                device_registry.async_remove_device(device_entry.id)

    async def close_coordinator() -> None:
        coordinator.shutdown = True
        await coordinator.aiolivisi.close()

    entry.async_on_unload(close_coordinator)

    return True


async def _async_remap_devices(call: ServiceCall) -> ServiceResponse:
    """One-time migration helper: re-point existing device/entity registry rows at
    the identifiers/unique_ids a freshly re-paired SHC issues after a factory reset,
    so history, dashboards and automations keep working for the same physical device.

    Either pass new_host/new_password, and the mapping is built automatically by
    matching live SHC devices against the existing registry rows by name; or pass
    a precomputed device_map/entity_map/serial_map (e.g. for cases the automatic
    name matching could not resolve) to apply directly. With dry_run (the
    default), nothing is changed, only reported, so the mapping can be reviewed
    before it is committed. Call this before pointing the config entry itself at
    the new SHC (see the integration's reconfigure flow) -- otherwise the
    coordinator's own first refresh will auto-create fresh registry rows for the
    new ids before this service gets a chance to reuse the old ones.
    """
    hass = call.hass
    issues: list[dict] = []

    if call.data.get("new_host"):
        if not call.data.get("new_password"):
            raise vol.Invalid("new_password is required together with new_host")
        auto_device_map, auto_entity_map, auto_serial_map, issues = await _async_build_mapping(
            hass, call.data["new_host"], call.data["new_password"]
        )
        device_map = {**auto_device_map, **call.data.get("device_map", {})}
        entity_map = {**auto_entity_map, **call.data.get("entity_map", {})}
        serial_map = {**auto_serial_map, **call.data.get("serial_map", {})}
    else:
        device_map = call.data.get("device_map")
        entity_map = call.data.get("entity_map")
        serial_map = call.data.get("serial_map", {})
        if device_map is None or entity_map is None:
            raise vol.Invalid(
                "Pass either new_host/new_password, or both device_map and entity_map"
            )

    dry_run: bool = call.data["dry_run"]
    ignore_issues: bool = call.data["ignore_issues"]

    # Only an actual ambiguity needs a human decision. "not_found" is the
    # expected, common case of a device that simply has not been re-paired
    # (yet) -- it is not an error, and it never goes away by itself, so
    # treating it as blocking would make a live run permanently impossible.
    # "skipped_disabled_duplicate" is already resolved automatically. Neither
    # should hold up the rest of the mapping.
    blocking_issues = [i for i in issues if i["status"] in ("ambiguous", "collision")]

    if issues:
        lines = [
            f"- {i['kind']} **{i.get('name', i.get('entity_id'))}** "
            f"({i.get('old_id', i.get('unique_id'))}): {i['status']}"
            + (f", conflicts with {i['conflicting_old_ids']}" if i.get("conflicting_old_ids") else "")
            for i in issues
        ]
        persistent_notification.async_create(
            hass,
            (
                "The following devices/entities need a manual device_map/entity_map/"
                "serial_map override to be included (merged on top of the automatic "
                "result): " + ", ".join(i.get("name", i.get("entity_id")) for i in blocking_issues)
                if blocking_issues
                else "All ambiguities resolved automatically; the items below are informational "
                "only (not yet re-paired, or an automatically skipped disabled duplicate) and do "
                "not block a live run."
            )
            + "\n\n"
            + "\n".join(lines),
            title="Livisi: remap_devices needs attention"
            if blocking_issues
            else "Livisi: remap_devices (informational)",
            notification_id=NOTIFICATION_ID,
        )
    else:
        persistent_notification.async_dismiss(hass, NOTIFICATION_ID)

    if blocking_issues and not dry_run and not ignore_issues:
        raise ServiceValidationError(
            f"{len(blocking_issues)} device(s)/entity(ies) are ambiguous and need a "
            "decision (see the Livisi: remap_devices needs attention notification). "
            "Resolve them first, or pass ignore_issues: true to apply the rest anyway."
        )

    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)

    device_results: list[dict] = []
    for old_id, new_id in device_map.items():
        device = device_registry.async_get_device(identifiers={(DOMAIN, old_id)})
        if device is None:
            device_results.append({"old_id": old_id, "new_id": new_id, "status": "not_found"})
            continue
        serial = serial_map.get(old_id)
        if not dry_run:
            update_kwargs: dict = {"new_identifiers": {(DOMAIN, new_id)}}
            if serial:
                update_kwargs["serial_number"] = serial
            device_registry.async_update_device(device.id, **update_kwargs)
        device_results.append(
            {
                "old_id": old_id,
                "new_id": new_id,
                "status": "ok",
                "ha_device_id": device.id,
                "serial_number": serial,
            }
        )

    entity_results = _apply_entity_map(entity_registry, entity_map, dry_run)

    summary = {
        "dry_run": dry_run,
        "devices_total": len(device_map),
        "devices_ok": sum(1 for r in device_results if r["status"] == "ok"),
        "devices_not_found": sum(1 for r in device_results if r["status"] == "not_found"),
        "entities_total": len(entity_map),
        "entities_ok": sum(1 for r in entity_results if r["status"] == "ok"),
        "entities_not_found": sum(1 for r in entity_results if r["status"] == "not_found"),
        "entities_error": sum(1 for r in entity_results if r["status"] == "error"),
        "devices": device_results,
        "entities": entity_results,
    }
    LOGGER.info(
        "livisi.remap_devices (dry_run=%s): devices %s/%s ok, entities %s/%s ok",
        dry_run,
        summary["devices_ok"],
        summary["devices_total"],
        summary["entities_ok"],
        summary["entities_total"],
    )
    return summary


async def _async_resolve_serial_conflict(call: ServiceCall) -> ServiceResponse:
    """Resolve a device the coordinator held back because its serial number
    matched an existing, differently-identified device (see
    LivisiDataUpdateCoordinator._filter_serial_conflicts) -- e.g. a device
    re-paired onto an SHC the config entry is already connected to, without a
    full reset of every other device.

    action "merge" re-points the existing device's/entities' registry rows at
    the new id, the same way remap_devices does for a whole reset, so history
    and automations keep working. action "add_as_new" explicitly accepts the
    device as a genuinely separate one; the next refresh then creates a fresh
    device/entities for it, as the integration normally would.
    """
    hass = call.hass
    device_id: str = call.data["device_id"]
    action: str = call.data["action"]

    coordinator: LivisiDataUpdateCoordinator | None = None
    for entry in hass.config_entries.async_entries(DOMAIN):
        candidate = getattr(entry, "runtime_data", None)
        if candidate is not None and device_id in candidate.pending_conflicts:
            coordinator = candidate
            break

    if coordinator is None:
        raise ServiceValidationError(
            f"No pending serial conflict found for device_id '{device_id}'. It may "
            "already have been resolved, or no longer matches a live device "
            "(check the 'Livisi: possible duplicate device' notification)."
        )

    conflict = coordinator.pending_conflicts.pop(device_id)
    coordinator._update_conflict_notification()

    if action == "add_as_new":
        coordinator._allowed_new_device_ids.add(device_id)
        await coordinator.async_request_refresh()
        return {"status": "added_as_new", "device_id": device_id}

    # action == "merge"
    live_device: LivisiDevice = conflict["device"]
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)

    device_registry.async_update_device(
        conflict["existing_ha_device_id"],
        new_identifiers={(DOMAIN, device_id)},
        serial_number=live_device.serial_number,
    )
    entity_map, entity_issues = _match_entities_for_device(
        entity_registry,
        conflict["existing_ha_device_id"],
        conflict["existing_id"],
        live_device,
    )
    entity_results = _apply_entity_map(entity_registry, entity_map, dry_run=False)

    await coordinator.async_request_refresh()

    return {
        "status": "merged",
        "device_id": device_id,
        "ha_device_id": conflict["existing_ha_device_id"],
        "entities_total": len(entity_map),
        "entities_ok": sum(1 for r in entity_results if r["status"] == "ok"),
        "entities_error": sum(1 for r in entity_results if r["status"] == "error"),
        "unmatched_entities": entity_issues,
    }


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: LivisiConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow manually deleting a device from the UI.

    Without this, Home Assistant only offers "Delete" for a device the
    integration has already stopped reporting -- never for one it is
    actively polling, however this is relevant on its own: `remap_devices`
    matches by name whenever a device has no serial number on file (true
    for every one from before the serial_number patch), and that match
    fails with a "collision" if a device gets re-paired (without a full
    reset) before remap_devices runs for it -- the normal setup flow has
    already auto-created a second, duplicate device/entities for it by
    then, since only a *serial* match is held back automatically (see
    LivisiDataUpdateCoordinator._filter_serial_conflicts). Deleting that
    duplicate here frees its identifiers so remap_devices can then
    re-point the original device/entities at them without a conflict. The
    SHC hub device itself (identifiers={(DOMAIN, entry.entry_id)}) is
    excluded since config entry removal is the proper way to remove that.
    """
    return (DOMAIN, entry.entry_id) not in device_entry.identifiers


async def async_unload_entry(hass: HomeAssistant, entry: LivisiConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_migrate_entry(hass, config_entry):
    """Migrate old entry."""
    LOGGER.info("Migrating Livisi data from version %s", config_entry.version)

    coordinator = LivisiDataUpdateCoordinator(hass, config_entry)
    try:
        await coordinator.async_setup()
        devices = await coordinator.async_get_devices()
    except Exception as exception:
        LOGGER.error(exception, exc_info=True)
        return False
    finally:
        if coordinator.aiolivisi is not None:
            await coordinator.aiolivisi.close()

    # list of capabilities where unique id of entities will be changed
    # from device id to capability id
    migrate_capabilities = [
        "SwitchActuator",
        "BooleanStateActuator",
        "WindowDoorSensor",
        "LuminanceSensor",
        "AlarmActuator",
    ]

    update_ids: dict[str, str] = {}
    light_switches: list[str] = []
    for device in devices:
        deviceid = device.id
        caps = device.capabilities

        if (
            device.type in SWITCH_DEVICE_TYPES
            and device.tag_category == "TCLightId"
            and "SwitchActuator" in caps
        ):
            light_switches.append(caps["SwitchActuator"])

        for cap_name in migrate_capabilities:
            if cap_name in caps:
                update_ids[deviceid] = caps[cap_name]
                break

    if config_entry.version == 1:
        # starting with version 2, most entities are uniquely identified by capability id
        # not device id, so one device can have multiple entities

        @callback
        def update_unique_id(entity_entry):
            """Update unique ID of entity entry."""
            oldid = entity_entry.unique_id
            newid = update_ids.get(oldid)
            if newid is not None:
                LOGGER.info("Updating id %s to %s", oldid, newid)
                return {"new_unique_id": newid}
            else:
                return None

        await er.async_migrate_entries(hass, config_entry.entry_id, update_unique_id)
        await hass.config_entries.async_update_entry(config_entry, version=2)

    if config_entry.version == 2:
        # delete switches that are lights, because they are now integrated as light devices
        switch_entries = []
        entity_registry = er.async_get(hass)

        @callback
        def find_light_switches(entity_entry):
            """Find light switches that are now integrated as light devices."""
            if entity_entry.unique_id in light_switches:
                switch_entries.append(entity_entry)

        await er.async_migrate_entries(hass, config_entry.entry_id, find_light_switches)
        for switch in switch_entries:
            entity_registry.async_remove(switch.entity_id)
        await hass.config_entries.async_update_entry(config_entry, version=3)

    if config_entry.version == 3:
        # update unique ids to just the capability id without the "/capability/" prefix
        @callback
        def simplify_unique_id(entity_entry):
            """Remove id prefix from url."""
            oldid = entity_entry.unique_id
            if "/capability/" in oldid:
                newid = oldid.replace("/capability/", "")
                LOGGER.info("Updating id %s to %s", oldid, newid)
                return {"new_unique_id": newid}
            else:
                LOGGER.info("Skipping %s", oldid)
                return None

        await er.async_migrate_entries(hass, config_entry.entry_id, simplify_unique_id)
        await hass.config_entries.async_update_entry(config_entry, version=4)

    LOGGER.info("Migration to version %s successful", config_entry.version)

    return True
