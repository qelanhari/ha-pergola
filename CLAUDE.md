# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Home Assistant custom integration (`pergola_bioclimatique`) that controls bioclimatic pergola slat tilt based on solar position, with cloud detection, humidity blocking, safety locks, and morning calibration. Distributed via HACS. See `README.md` for the user-facing feature description and config-flow parameters.

## Commands

Two flavors of tests, picked by the developer based on what's installed:

```bash
# System pytest — runs everything except the end-to-end flow tests.
# Imports solar.py and config_flow.py via sys.path manipulation (see the
# top of each test file) so no Home Assistant runtime is needed.
pytest                                 # solar + clear-sky + helper + snapshot

# Full suite (incl. end-to-end install/options flow with mocked HA).
# Needs pytest-homeassistant (same version as HA core; the old
# pytest-homeassistant-custom-component stopped at 2026.10.4) and Python
# 3.14.4 — on 3.14.3 the recorder fixtures crash:
uv venv -p 3.14.4 .venv-test
.venv-test/bin/python -m pip install -r requirements_test.txt  # or: uv pip install -p .venv-test
.venv-test/bin/pytest                  # adds the flow walkthroughs and coordinator tests
```

Test layout:
- `tests/test_solar.py` — pure math (compute_profile_angle, winter/summer targets, cloud detection).
- `tests/test_clear_sky.py` — the learned clear-sky reference (`clear_sky.py`) and `decide_sunny`, pure. Ends with a replay of 2026-12-19 (overcast day read as sunny): cycle-by-cycle readings against a reference seeded from that install's hourly statistics. Change a cloud constant only if that replay and the clear/hazy-day cases still pass.
- `tests/test_config_flow_helpers.py` — helper functions in config_flow.py (`_geometry_defaults`, `_cloud_defaults`, `_geometry_has_non_defaults`, `_cloud_has_non_defaults`); parametrized across cardinal directions. Includes a storage-equivalence proof that the basic flow stores a byte-identical dict to the legacy default install.
- `tests/test_config_flow.py` — install + Options walkthroughs against a mocked Home Assistant. Skipped automatically (via `pytest.importorskip`) when `pytest-homeassistant` isn't installed.
- `tests/test_coordinator_locks.py`, `tests/test_coordinator_presence.py`, `tests/test_coordinator_wet.py`, `tests/test_coordinator_winter.py`, `tests/test_coordinator_open_tilt.py`, `tests/test_coordinator_cloud.py` — the rain hold, safety-lock gates, summer presence parking, the wet-blade gate, the winter day start, the full-open command (native open only while Overkiz's `open_tilt_position` is 100) and cloud detection with the clear-sky store (persistence, recorder seeding) against a mocked HA (skipped without the plugin, like `test_config_flow.py`). The `make_coordinator` / `no_sleeping` fixtures live in `tests/conftest.py` behind an HA-availability check; plain helpers (`entry_data`, `state_event`, `mock_working_cover`) live in `tests/coordinator_harness.py`. `make_coordinator` tears each coordinator down via `async_teardown()` **and** `async_shutdown()` — the midnight-reset listener and the refresh debouncer both otherwise trip the harness's lingering-timer check. Use `mock_working_cover` (not `async_mock_service`) when a test needs a close to actually *succeed*.
- `tests/test_baseline_snapshot.py` — day-in-the-life regression: locks `(profile_angle, winter_target, summer_target)` outputs for a representative summer and winter day. First run bootstraps `tests/snapshots/baseline.json` and skips; rerun validates. `UPDATE_SNAPSHOT=1 pytest …` rewrites the snapshot for intentional algorithm changes.
- `tests/conftest.py` — `default_config` / `minimal_config` / `customized_config` fixtures mirroring the current schema.

There is no build step, lint config, or CI pinned in the repo. The integration is loaded by Home Assistant directly from `custom_components/pergola_bioclimatique/`.

## Release process (HACS)

HACS detects new versions only from **GitHub releases**, not plain tags. To ship:

1. Bump `version` in `custom_components/pergola_bioclimatique/manifest.json`.
2. Commit and tag.
3. Create a GitHub release for that tag (`gh release create ...`) — a tag alone is not enough.

## Architecture

The integration is a single-device integration built around one `DataUpdateCoordinator`:

- **`coordinator.py` (`PergolaCoordinator`)** — the brain. Owns the periodic control loop, persisted state (via `homeassistant.helpers.storage.Store`), state-change subscriptions for sun/PV/humidity/rain/lock entities, morning calibration sequence, and cloud-state hysteresis. State-change listeners only *request a refresh*; they never act directly, and they skip the refresh when `old_state is None` (an entity being added at startup — refreshing there once commanded a movement ~1 s after boot, before the cover integration was ready). All entities (`sensor`, `binary_sensor`, `select`, `button`) are thin views over `coordinator.data`.
- **`solar.py`** — pure functions: `compute_profile_angle`, `compute_winter_target`, `compute_summer_target`, `compute_pv_threshold`, `panel_cos_aoi`, `CloudReading` / `decide_sunny` (`is_sunny` is its fixed-threshold wrapper), `smooth_pv`, `quantize`, `angle_to_percent`. No Home Assistant imports — this is what the test suite exercises.
- **`clear_sky.py`** — pure, no HA imports: `ClearSkyEnvelope` (highest reading per sun-position bin, 1%/visited-day decay, neighbour fallback), `sunny_thresholds`, `seed_from_hourly_means`. **`clear_sky_store.py`** is its HA side: one envelope per cloud sensor in its own `Store` (`pergola_bioclimatique.clear_sky`, written only when a reading changed it), tied to the sensor's entity_id, and the one-off seeding from recorder statistics (background task; `recorder` is an `after_dependencies`, never required).
- **`config_flow.py`** — 4-step setup wizard (entities → geometry → operation → cloud detection) plus an Options flow that mirrors **all four** steps (the `entities` step was added in v1.20 so source sensors can be changed without recreating the entry; `ENTITY_KEYS` is the list it rewrites wholesale so clearing a field isn't undone by the `entry.data` fallback). Steps 2 and 4 now have a **basic / advanced split**: the basic form shows only the essential field (`face_azimuth` / `pv_max_watts`) plus a `Show advanced settings` toggle. Ticking it transitions to a sub-step exposing every knob. When left unticked, the flow writes every `DEFAULT_*` value silently so the stored entry is byte-identical to a legacy default install. The Options flow auto-opens in the advanced view when any stored field already differs from its default. Updating options triggers `async_reload` of the entry (see `__init__.py::_async_update_listener`).
- **`const.py`** — every `CONF_*` key, `DEFAULT_*` value, and `PLATFORMS` list. New config fields must be added here, in `config_flow.py` (both basic-or-advanced schema and `_geometry_defaults` / `_cloud_defaults` if the field belongs to one of the gated steps), in `coordinator.py`, and in both `strings.json` and `translations/{en,fr}.json`.

### Control loop logic

Each tick (`CONF_UPDATE_INTERVAL`, default 5 min) the coordinator:

1. Reads sun azimuth/elevation, PV/light, humidity, safety-lock states from `hass.states`.
2. Computes a `profile_angle` and a `solar_target` percent via `solar.py` (winter or summer mode).
3. Applies overrides in priority order:
   - **Sun below `CONF_MIN_ELEVATION`** — skip movement (checked first).
   - **Rain hold** (`CONF_RAIN_ENTITY` on, or last seen on less than `CONF_RAIN_CLEAR_DELAY` minutes ago) — return before any service call. The pergola's own controller receives the rain signal and closes itself, and refuses our commands; the only job here is to stop talking to it. Release is timed from the persisted `rain_last_on` stamp (`solar.rain_hold_active`), **not** the entity's `last_changed` — v1.20.0 used `last_changed` and consequently held the pergola for a full delay window after every HA restart, in any weather. `_note_rain_state()` refreshes the stamp each tick while wet; `_on_rain_change` also stamps on the on→off edge, so the delay runs from when the shower *ended*, not when it began.
   - **Safety lock** — only `LOCK_CLOSING_ORIGINS` (`temperature`/`security`) act: close idempotently (skipped when already < 5%) and hold. A `rain` origin is **ignored** — the rain sensor above is the authority and this sensor lags it by many minutes and can stick, so honouring it could wedge the pergola. Any reported origin does, however, mark a failed movement as *refused* rather than a fault (`_async_move_and_verify` leaves `_consecutive_failures` and `_last_known_position` untouched).
   - **Not-yet-calibrated** — skip movement, await morning calibration.
   - **Outside sun exposure window** (`CONF_SUN_AZ_MIN` / `CONF_SUN_AZ_MAX`, defaults `face_azimuth ± 90°`) — building itself shadows the pergola; fall back to `cloudy_target` directly without computing a solar target.
   - **Presence parking** (`CONF_PRESENCE_ENTITY`, **summer only**) — target 0%. The latch (`_presence_parked`, persisted) is set at the algorithm's next close through 0% while away — the descent recalibration the phase A→B flip forces (the only close the loop still performs on its own; the dawn step no longer closes, see below). Leaving does *not* itself move anything. Cleared by `_note_presence()` once presence has been continuously back for `CONF_PRESENCE_RESUME_DELAY`, **or immediately when the cover reads ≥ `CLOSED_THRESHOLD` while parked**: a parked pergola is at 0% by construction, so an open one was opened by a person, and the parked branch must never fight a person (v1.23.1 drove a hand-opened pergola back shut 10 min after the owners got home, because the resume debounce still had the latch set). Note `presence_parked` deliberately does **not** also require `presence_away` — the latch has to outlive the arrival or the resume delay would be meaningless.
   - **Cloudy state** — fall back to `cloudy_target`; in winter, hold the previously commanded position if higher.
   - **Solar target below `min_useful_percent`** — twilight guard; fall back to `cloudy_target`.
   - Otherwise → use the solar target.
4. **Wet gate** (`solar.blades_wet`) — if `current_pos < CLOSED_THRESHOLD` **and** `final > current_pos` **and** the blades are wet, return before commanding anything (`blocked_by: wet_blades`).
5. Quantizes by `step_size` and applies a `deadband` before issuing `cover.set_cover_tilt_position` (or `open_cover_tilt`/`close_cover_tilt` at the 0%/100% extremes — this preserves mechanical calibration).

**The wet gate** is the one guard that is not a top-of-loop override: it needs both `final` and `current_pos`, so it sits at the movement decision, above the deadband check and above the descent block. Above the descent block specifically because a blocked open must not clear `_descent_calibrated` — the next real descent would then skip its recalibration through 0%. It early-returns rather than clamping `final = current_pos`, because clamping falls into the deadband branch, which claims no reason, and the user would see a pergola silently refusing to open.

Three things about it are load-bearing and easy to "fix" wrongly:
- **Scoped to `current_pos < CLOSED_THRESHOLD` (5%) on purpose.** 0% is what rain leaves behind; any position above it means something already opened the pergola and already drained the channels, so there is nothing to protect. That scoping is *also* the manual-override behaviour the maintainer asked for: open it from the physical remote and tracking resumes on the next tick rather than fighting it shut. Widening the gate to all openings would break that.
- **It only ever blocks opening.** Closing, holding, the rain hold's absolute veto and the `temperature`/`security` freeze guard are untouched, so a stuck-on wetness pad costs shade, never safety.
- **The wetness pad must never stamp `_rain_last_on`.** The pad fires on dew about half the nights (14 of 30 episodes over 11 days on the reference install); letting dew start a drying floor would hold the pergola every morning. That clock belongs to `CONF_RAIN_ENTITY` alone.

There is a deliberate second check right after a successful `_async_recalibrate_descent`: the summer phase A→B flip closes *through* 0% and would reopen in the same cycle, and the gate above can't see that because it read the pre-descent position. At that instant the pergola *is* at 0%, so re-checking there is the same rule rather than an exception — same shape as the absence latch a few lines below it.

**There is no standalone humidity guard any more.** `humidity >= humidity_max` used to skip the whole cycle, and that is what froze the pergola for a day on muggy-but-dry air (83-90% RH for ten hours with the last rain a day old). `CONF_HUMIDITY_MAX` is now a threshold *inside* `solar.blades_wet`, reachable only when no moisture pad is readable and only within `CONF_HUMID_DRY_DELAY` of real rain. The key and its shipped default of 80 survive; the meaning changed, which is the feature. Consequence: calibrations and descent recalibrations now proceed at high humidity — closing wet blades is safe, and a controller refusal is already excused by the `lock_origin` handling.

`solar.blades_wet` treats `moisture_on` as tri-state. A *readable* pad wins in both directions past the drying floor; `None` (unconfigured/unknown/unavailable) falls back to humidity. Read humidity through `_get_optional_float`, never `_get_float` — the latter collapses unavailable to `0.0`, which would read as bone dry in the dangerous direction.

**`_note_presence()` is called at the top of `_async_update_data`, above every guard in the list above and above the `MODE_MANUAL` check.** It commands nothing — it only advances the resume clock and clears the latch — so weather, darkness and Manual mode must not gate it. v1.22.0 called it *below* the humidity guard, and on the maintainer's install that held the pergola "for an empty house" for a day and a half after everyone got home: humidity sat above 80% for ten hours straight, so no cycle ever reached the call and `_presence_on_since` was never even stamped. Two deliberate details: it stays *below* the `_first_run` guard, because at boot the presence entity often hasn't loaded and an unreadable source counts as present (so stamping there would bank a false arrival, now persisted); and it awaits `_save_state()` itself whenever it mutates either field, because the cycle's normal save at the end of the loop is unreachable from almost every guard — without it, an unlatch decided during high humidity would be resurrected by the next restart. The movement priority order above is unchanged; only the bookkeeping moved.

`_blocked_by` (added in v1.23) records which guard stopped the cycle, as a stable slug
surfaced as the `blocked_by` attribute on `sensor.pergola_final_target`. Set through
`_claim_block()` — first claim wins, so a pergola parked for absence *and* sitting in
the deadband reports `parked_away`, the reason a human cares about. Cleared at the top
of every cycle, and deliberately **not** persisted: it's derived from live inputs, so a
restored value would be a stale lie until the first cycle (same reasoning as
`sunny_changed_at`, see `212f6dd`). The safety-lock and descent-recalibration branches
claim *before* their close-and-verify, because that pushes `_build_data()` mid-cycle and
would otherwise publish an empty reason for the whole 45 s verify window. Home Assistant
has no translation mechanism for attribute keys or values, so the slugs stay raw and are
documented in `README.md` only — don't add `state_attributes` blocks for them.

The clear-sky reference has its own `Store` and is saved from `_save_state()` only when dirty.

State that must survive restarts (last calibration date, cloud hysteresis state, smoothed PV/lux, `last_known_position`) is persisted every cycle via the `Store` — that frequency is intentional, see git history around `pv_smooth` after-restart staleness.

### Solar math (`solar.py`)

- **Winter** — `compute_winter_target` is a straight `raw_angle = profile + offset` → percent, clamped at the bottom by `current_pos` so the position never descends mid-day (implicit hold). The coordinator passes `hold_pos = 0` instead while `_winter_day_start` is set (by the day's first `_async_calibrate`, persisted, cleared once a move succeeds or the pergola already sits within the deadband of its target): the dawn target is then a descent and closes through 0%. Without it — v1.24.0, once the dawn close was removed — yesterday's evening ≈95% was held all day. Don't clear the flag on a failed or blocked move; the release must survive until the pergola actually starts the day.
- **Summer phase A** (`profile < flip_profile_threshold`) — **linear ramp** from `(0, phase_a_intercept)` to `(flip_threshold, 100%)`. Theoretical cutoff geometry has the wrong slope for real blades; field observation showed a linear model matches across the whole pre-bascule range. `CONF_PHASE_A_INTERCEPT` (default 40%) is the only tuning knob.
- **Summer phase B** (`profile ≥ flip_profile_threshold`) — **cutoff geometry**: `blade = profile − 90 + arccos(pitch_ratio × sin(profile)) + calibration_offset + summer_blade_offset`. `CONF_SUMMER_BLADE_OFFSET` (default 0°) is phase-B-only and additive on top of `calibration_offset`; lets the user tweak the afternoon side without affecting winter or morning behavior. **Capped at `min(cloudy_target, perpendicular)`**, quantized (the coordinator passes `cloudy_target` in; perpendicular = `90/max_opening_angle` ≈ 67% at 135°): perpendicular blades are the last position that still projects shade — past it the raw geometry keeps opening toward 100%, but that's tracking sun the blades can no longer block. So phase B ramps up to the cap and rests there; `cloudy_target` can only lower the resting point, never push tracking past perpendicular. This is the everyday afternoon end-state; `CONF_SUN_AZ_MAX` is now only the building-self-shadow / model-validity guard (it must stay wide enough that the cap is reached before the azimuth window closes, else the old 50→`cloudy_target` jump returns). Pass `cloudy_target=None` to `compute_summer_target` for the raw uncapped curve (the baseline snapshot does this).
- **Cloud detection** — `decide_sunny` OR-combines observable PV and lux votes. Observability gates: `pv_observable_cos` filters PV votes when the panel's `cos(angle_of_incidence)` is too low (blocks false-cloudy when panel is shaded or off-axis); `lux_az_min`/`lux_az_max` filters lux votes outside the azimuth window where the lux sensor sees direct sun. **When neither sensor is observable**, the previous `is_sunny` state is held — important for bridging blind spots like the sun behind the building.
- **Fixed thresholds** — PV: `max(0, cos(AoI)) × pv_max × pv_sunny_ratio`, from sun position and the configured panel azimuth/tilt. Lux: `lux_sunny_ratio × sin(elevation)`.
- **Clear-sky reference** (v1.25, `clear_sky.py`) — each sensor votes sunny above `max(fixed, clear_sky_ratio × reference)` and cloudy at or below `max(fixed, ⅔ × that share)`, holding in between; `reference` is the highest smoothed reading learned for the current sun-position bin. Three choices are load-bearing:
  - **Keyed on sun position, not time of day or date.** Same position ⇒ same clear-sky reading in any season, with the sensor's real orientation, shading and saturation included for free. The configured panel geometry is often wrong (reference install: declared 130°/30°, really 225°/45° behind a roof), so nothing here trusts it.
  - **`max()` with the fixed threshold — the reference only raises the bar.** An envelope is a running maximum: after grey days only, it *is* the grey level, and judging against it alone would call the next grey day sunny. The fixed threshold is the floor that makes an unlearned or badly learned bin behave exactly like v1.24. Don't replace it with the reference.
  - **The reference is read before the cycle's reading is taught to it** (`_cloud_reading`), so a reading never sets the bar it is judged by.
  Why it exists: on 2026-12-19, overcast at 15–20% of clear sky, a thin patch lifted smoothed PV to 451 W (fixed threshold 410 W) and the pergola left its cloudy position; a clear day reads ~1550 W there. Learning is only reached on cycles that get as far as cloud detection (sun above `min_elevation`, no rain hold…) — the positions where a decision is ever made; the recorder seeding covers the rest.

### Morning calibration

When sun elevation crosses `CONF_MIN_ELEVATION` for the first time each day and the integration is not yet `_pergola_ready`. If rain, an already-parked pergola or a closing safety lock is active it sets `_calibration_deferred` and bails; the next unblocked control cycle retries it (the elevation listener only fires on a threshold crossing, so without the retry the pergola would stay not-ready all day). Otherwise it **moves nothing**: it logs whether the cover still matches the persisted `_last_known_position` (the position last commanded by the integration) or was moved since, marks today as calibrated, and sets `_pergola_ready = True` and `_descent_calibrated = False`.

The zero the mechanism needs comes from the descent rule in the loop: with `_descent_calibrated` cleared, the first `final < current_pos − step` of the day recalibrates through 0% first. Openings never needed a zero. Up to v1.23.1 the dawn step closed the pergola whenever the position differed from `_last_known_position`; on the reference install every such difference was a hand move or the controller's rain close the evening before, with the first target *above* the position — a close-and-reopen for nothing. Consequence for presence: the dawn step is no longer a parking moment; a pergola left open by an empty house parks at that day's flip. `_last_known_position` is still written only by verified moves and still means "last position *we* set". Winter is the exception that still closes at dawn — through the descent rule, via `_winter_day_start` (see *Solar math → Winter*).

### Modes

`select.py` exposes `Hiver` / `Ete` / `Manuel`. Manuel disables the loop entirely; the other two pick which `compute_*_target` runs.

### Persisted state (`Store`)

Saved every cycle (intentionally, see `c966414`):

- `pv_smooth`, `lux_smooth` — exponentially smoothed cloud-sensor readings
- `is_sunny` — current cloud state
- `mode` — current select value
- `last_calibration` — ISO date of last morning calibration
- `pergola_ready` — unlocked after morning calibration
- `descent_calibrated` — flag set after the first descent of the day
- `winter_day_start` — winter hold released until the day's first move (see *Solar math → Winter*)
- `consecutive_failures` — failed movement count (drives `binary_sensor.movement_problem`)
- `last_known_position` — last position the integration successfully commanded (drives the drift-skip optimization above)
- `rain_last_on` — ISO timestamp (tz-aware UTC) of when the rain sensor was last observed `on`; drives the rain-hold release. `None` when rain has never been seen, which is what makes a restart in clear weather a no-hold.
- `presence_parked` / `presence_on_since` — the summer absence latch and when presence last came back. **Deliberately not cleared by `_midnight_reset`** — staying shut across days is the point. Cleared early by a manual open (cover ≥ `CLOSED_THRESHOLD` while parked). These two are also saved by `_note_presence()` itself, on mutation, so an unlatch or a clock stamp that happens on a guard's early-return path still survives a restart.

The cloud hysteresis timer (`sunny_changed_at`) is deliberately **not** persisted (see `212f6dd`) so a restart doesn't lock the integration into "cloudy" for 15 min on a clear morning.

## Conventions

- All user-visible strings live in `strings.json` and both `translations/en.json` and `translations/fr.json` — keep all three in sync when adding/renaming options. `strings.json` and `translations/en.json` are byte-identical; edit one and copy.
- Read config values through `const.entry_value(entry, key)` (options-then-data), never `entry.data.get()` — entities are editable at runtime, so a direct `entry.data` read silently ignores Options changes.
- `solar.py` must remain free of `homeassistant` imports so the test suite can import it standalone.
- Prefer adding pure logic to `solar.py` (testable) over `coordinator.py` (requires HA runtime to exercise).
- **Defaults are load-bearing**: the integration is shipped with one supported "preset" — the current `DEFAULT_*` values, tuned by the maintainer's observation of a real pergola. Changing a default is a behavior change that needs strong justification (and probably a version bump). When adding a new config field, pick a default that preserves existing behavior when the new field is absent.
- The config flow's basic/advanced gate is UI sugar only. `CONF_*` keys are the same in basic-saved and advanced-saved entries — `coordinator.py` reads from `config_entry.data` without caring how the user got there. If you add a new geometry/cloud field, also add it to `_geometry_defaults` / `_cloud_defaults` in `config_flow.py` so the basic flow writes a sensible default.
- `CONF_PERGOLA_MODEL` (added in v1.15) is stored in `config_entry.data` but **never read by `coordinator.py`** — it's purely a UI hint so the Options flow can pre-select the user's chosen model. The actual geometry values that drive the algorithm come from `CONF_MAX_OPENING_ANGLE`, `CONF_BLADE_PITCH_RATIO`, etc. — picking a preset just overlays those keys via `get_preset_values(model_id)` during the install/Options flow.
- **Adding a new pergola model preset**: append an entry to `custom_components/pergola_bioclimatique/presets.py` with `display_name`, `brand`, `values` (only `CONF_*` keys from `_GEOMETRY_ADVANCED_FIELDS`), `source` (`"verified"` or `"community"`), `source_url`, and `notes`. Run `pytest tests/test_presets.py` to validate schema and bounds. Don't include `blade_pitch_ratio` unless you have a manufacturer-published value or community-validated measurement — it defaults to 0.92 (typical waterproof louver) otherwise.
