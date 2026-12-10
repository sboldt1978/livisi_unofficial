# Livisi Unofficial Fork

This project is in "works for me" state, but it's in use by multiple people and probably more robust than the official implementation.
It can be added as a custom repo to HACS and then installed as an integration. This will override the existing livisi integration and add the following features:

* Support VariableActuators (boolean vars in livisi) as switches
* Support switching between auto and manual mode
* Support light switches as lights (be sure to categorize them correctly in the livisi controller)
* Support motion detectors (brightness sensor and events)
* Support smoke detectors
* Support temperature sensors for both the room climate devices and the individual thermostats
* Support dimmers (thx @acidburn78)
* Support covers
* Support energy meters
* Diagnostics data (CPU, ram, disk) from controller
* Battery level indicators
* Devices with buttons are supported as basic event entities and device triggers
* Fixed availability state
* The communication layer now lives in the standalone [livisi](https://github.com/planbnet/livisi) library
* Dropped the pydantic dependency
* Rewritten rest/webservice communication code
* Many, many more bug fixes

## Caution

This is not a drop-in replacement anymore. As entities in the original implementation were uniquely identified by the device id, only one entity per device was supported. This does not scale, so this integration migrates the old entities and changes the unique id to the capability id (which should be unique for every functionality of a device in the livisi controller). So once you install this integration via HACS, you cannot go back to the official implementation without recreating your Livisi devices.

## Installation

### Using HACS (preferred)

Add this repository in [HACS](https://hacs.xyz/) as a [custom repository](https://hacs.xyz/docs/faq/custom_repositories/) and install it from there

This way you will get automatic updates

### Manual

1. Using the tool of choice open the directory (folder) for your HA configuration (where you find `configuration.yaml`).
1. If you do not have a `custom_components` directory (folder) there, you need to create it.
1. In the `custom_components` directory (folder) create a new folder called `livisi`.
1. Download _all_ the files from the `custom_components/livisi/` directory (folder) in this repository.
1. Place the files you downloaded in the new directory (folder) you created.
1. Restart Home Assistant
1. In the HA UI go to "Configuration" -> "Integrations" click "+" and search for "livisi"

## Configuration

All configuration is done in the UI. See the [official documentation](https://www.home-assistant.io/integrations/livisi/)

## Notes

* The low level connection code is now provided by the [`livisi`](https://github.com/planbnet/livisi) package


## Fork-specific: SHC reset migration (`feat/reset-migration` branch)

On top of upstream, this fork (`sboldt1978/livisi_unofficial`) adds features aimed at
surviving a factory reset of the SHC with minimal disruption to an existing HA setup:

* **Dual-host failover** -- a config entry can have a primary and a secondary host
  (e.g. LAN and WLAN address of the same SHC); the coordinator tries both and keeps
  using whichever answers, with a reconfigure flow to change host(s)/password without
  reinstalling the integration.
* **Device serial numbers in the registry** -- `LivisiDevice.serial_number` (added in
  the [`sboldt1978/livisi`](https://github.com/sboldt1978/livisi) fork, branch
  `add-serial-number`, which `manifest.json` points at via a git requirement) is now
  written into Home Assistant's device registry (`entity.py`). Going forward, this
  lets a future reset be matched automatically by serial number instead of by name.
* **`livisi.remap_devices` service** -- after a factory reset and re-pairing, the SHC
  issues brand-new internal device and capability ids, so Home Assistant would
  otherwise treat every device as new, losing history, dashboard cards and
  automations tied to the old `entity_id`/`unique_id`. This one-time service instead
  re-points the *existing* device/entity registry rows at the new ids:

  ```yaml
  action: livisi.remap_devices
  data:
    new_host: 192.168.x.x      # the already re-paired SHC
    new_password: "..."
    dry_run: true              # review the plan first; rerun with false to apply
  ```

  It connects to `new_host` directly, reads the live device list, and matches each
  one against the existing registry: by serial number when the old row has one on
  file (unambiguous, survives renames), otherwise by name (the only option for
  devices registered before the serial_number patch existed -- true for every
  device from before this feature). Capability-based entities (most of them --
  switches, climate, cover, siren, binary sensors, several sensors) are resolved via
  the entity's domain plus keywords in its (German) name, since the entity registry
  does not expose `device_class`. A manual `device_map`/`entity_map`/`serial_map`
  can be supplied instead (or on top, for anything left ambiguous) -- see
  `services.yaml` for the full field list.

  **Run this before switching the config entry's host to the new SHC**, not after:
  once the entry connects, the coordinator's first refresh auto-creates fresh
  registry rows for the new ids, which is exactly the duplication this service
  exists to avoid.

### Step-by-step: migrating after a factory reset

This is the exact, field-tested sequence (used successfully on a ~115-device setup):

1. **Reset and re-pair the SHC** as normal (LIVISI app), including restoring
   rooms/names/room assignments on the SHC itself so device names match their
   pre-reset HA names as closely as possible -- the automatic matcher falls back
   to matching by name for any device with no serial number on file yet (i.e.
   every device from before this feature existed).
2. **Deploy this branch** (`custom_components/livisi`, the whole folder) and
   reload/restart Home Assistant. The config entry's own connection to the SHC
   will keep failing at this point (it still points at the old host) --
   that's expected and does **not** block the service, which is registered
   independently of any entry's connection state for exactly this reason.
3. **Dry run**, with `new_host`/`new_password` pointing at the already
   re-paired SHC:
   ```yaml
   action: livisi.remap_devices
   data:
     new_host: 192.168.x.x
     new_password: "..."
     dry_run: true
   ```
   Review the response (`devices_ok`/`entities_ok` counts) and the
   "Livisi: remap_devices needs attention" persistent notification, if any.
   Only `ambiguous` and `collision` entries need a decision; `not_found`
   (a device simply hasn't been re-paired yet) and
   `skipped_disabled_duplicate` (resolved automatically, see below) are
   informational and never block anything.
   - A **collision** (two old registry rows share a name and both match the
     one live device) is auto-resolved when exactly one of the duplicates is
     disabled (`disabled_by` set, e.g. you switched it off yourself because
     it was a stale leftover); the disabled one is reported as
     `skipped_disabled_duplicate` instead. A genuine collision (more than one
     enabled duplicate, or none) still needs a manual `device_map` override.
   - An `ambiguous`/`not_found` device can also be fixed by supplying a
     manual `device_map`/`entity_map`/`serial_map` entry (merged on top of
     the automatic result), e.g. when an old HA name no longer matches the
     live name exactly (a stray double space, or a rename made during
     re-pairing).
4. **Live run**: same call with `dry_run: false`. This is refused with a
   clear error if unresolved `ambiguous`/`collision` issues remain, unless
   `ignore_issues: true` is passed.
5. **Spot-check** a couple of migrated devices in the HA UI (history,
   automations still listed under "Zugehörig", serial number now shown under
   "Geräte-Informationen").
6. **Only now**, switch the config entry's host to the new SHC via
   **Reconfigure** (Settings -> Devices & Services -> Livisi -> ⋮ ->
   Reconfigure). The integration reconnects and recognizes the live devices
   by the identifiers/unique_ids the service just assigned them -- no
   duplicates.
7. Re-run the dry run occasionally afterwards (e.g. whenever another device
   is re-paired) to pick up stragglers; each run only maps what's newly
   matched and leaves everything already-migrated untouched.


## Development

1. Clone this repository and open it in a devcontainer.
2. `cd scripts`
3. Only run the first time or on updates: `./setup`
4. `./develop`

You can also use the VSCode launch configuration `Home Assistant`.

