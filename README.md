# Pergola Bioclimatique — Home Assistant Custom Integration

Automatic control of bioclimatic pergola slats based on solar position. Tilts the blades to track the sun in winter (maximize sunlight) or block it in summer (maximize shade), with optional cloud detection, wet-blade protection, safety locks, and daily mechanical calibration.

A single self-contained device — no helpers, no manual automations, no YAML.

---

## Install via HACS

1. In HACS, add this repository as a custom repository (Integration).
2. Install **Pergola Bioclimatique**, then restart Home Assistant.
3. Go to **Settings → Devices & Services → Add Integration → Pergola Bioclimatique**.

Manual install: copy `custom_components/pergola_bioclimatique/` into your Home Assistant `config/custom_components/` directory and restart.

---

## For everyday users

You don't need to know anything about blade geometry, profile angles, or solar trigonometry to use this integration. The defaults are pre-tuned for a typical waterproof louver pergola — just give it your cover entity and the direction your pergola faces.

### Quick setup (2 minutes)

The setup wizard has 3 mandatory steps (4 if you wire up cloud detection). All advanced knobs are hidden behind a **Show advanced settings** checkbox — leave it unticked unless you have a specific reason to tune.

1. **Pick the pergola and its sensors.** Choose your cover entity and the Sun integration sensors (auto-detected). PV/light/humidity/rain/wetness/safety-lock sensors are optional.
2. **Pergola model and facing direction.** Pick your pergola model from the dropdown if it's listed (the manufacturer's published specs get filled in automatically); otherwise pick *Custom / Other*. Then enter the compass bearing the pergola faces.
3. **Operation.** How often to run, default standby position, drying delays. Defaults are fine.
4. **Cloud detection** *(only if you picked a PV or light sensor)*. Enter your inverter's nameplate peak power. Defaults are fine for the rest.

That's it. The pergola will calibrate on the next sunny morning and start tracking the sun.

#### Supported pergola models

The dropdown ships with these presets — each fills in the manufacturer's published maximum blade rotation angle so you don't have to look it up:

- **Brustor** B200, B200 XL, B250 — 135° max rotation
- **Renson** Camargue — 150°; Camargue Skye — 135°; Algarve — 150°
- **Pratic** Vision — 140°
- **Corradi** Maestro — 140°
- **Solembra** Sol Izzy, Sol Me, Sol Design — 160° (added in v1.16)

**⚠ Only the Brustor B200 XL has been tested end-to-end on real hardware** (it's the maintainer's own pergola). Every other preset is populated from the manufacturer's published spec sheet but hasn't been field-validated. The seasonal-mode algorithm was tuned for Brustor-style waterproof louvers — users of other brands may need to fine-tune `blade_pitch_ratio`, `flip_profile_threshold`, `phase_a_intercept`, or `summer_blade_offset` via the advanced settings if behavior drifts. **If you spot a spec error or want a preset added/adjusted, please [open an issue](https://github.com/qelanhari/ha-pergola/issues) with your model and the correction.**

### How to find your facing direction

Stand under your pergola facing **outward** (the direction the sun comes from that you want shade from). Open your phone's compass app and read the bearing. That number — in degrees from North — is your facing direction.

Rough values for reference:
- North = 0°
- East = 90°
- South = 180°
- West = 270°

A south-facing pergola is `180`, a southeast-facing one is `135`, southwest is `225`, etc.

### Optional sensors — what each one adds

You can configure the integration with just the cover and sun sensors. Adding the optional sensors unlocks extra behaviors:

- **PV power sensor** — Detects when it's cloudy. When the sky goes overcast, the pergola moves to its standby position instead of chasing a sun that isn't there. Removes pointless movements on bad-weather days.
- **Outdoor light sensor (lux)** — Same purpose as PV power, but using a luminosity reading. Use whichever you have; both work together if you have both.
- **Humidity sensor** — Stands in for a wetness sensor when you don't have one: after real rain, humidity above `humidity_max` keeps a closed pergola closed. Humid air on its own, with no rain on record, never holds it — that's the difference between wet blades and muggy weather.
- **Wetness sensor** — A moisture/leak pad mounted where water collects. This is the one signal that actually measures water *on* the pergola, and it's what decides whether opening is safe: the blade channels hold rainwater, so opening a closed pergola tips it onto whoever is underneath. A readable pad is trusted in both directions — when it says dry, the pergola opens even if the air is still humid. Expect it to stay on for hours after the rain stops (1.5–8 h on the reference install); that lag *is* the drying time.
- **Rain sensor** — Any on/off entity that reports rain: a rain contact wired to a smart input, a weather binary sensor, or a helper you debounce yourself. While it's on the integration issues **no movement commands at all** — your pergola's own controller has already closed the blades on its rain signal and would refuse them anyway. Release is delayed by `rain_clear_delay` (default 10 min, measured from the last moment rain was seen) so a shower that flickers dry for a minute doesn't resume tracking immediately; set it to `0` if your entity already debounces itself.
- **Presence sensor** — *Summer mode only.* Any entity reporting `home`/`not_home` or `on`/`off`. When nobody's home the pergola doesn't stop dead — that would cost an extra close/open pair every time you step out. It keeps tracking until the algorithm's **next natural close through 0%**, parks there, and stays shut across days. Tracking resumes once presence has been continuously back for `presence_resume_delay`. An unknown or unavailable source counts as present, so a broken tracker never parks the pergola.
- **Safety lock sensor** — For controllers (e.g. Somfy io) that expose a *priority lock* originator, reporting exactly `rain`, `temperature` or `security`. **`temperature` and `security` close the pergola** — hardware-protection alarms no rain sensor can see. A `rain` origin is **ignored**: the rain sensor above is the authority, and this value typically lags it by many minutes and can stick, so honouring it risks freezing the pergola. Any reported lock is still used to recognise a command the controller refused, so a refusal isn't mistaken for a mechanical fault.

### Daily use

After install, the integration exposes one **device** with several entities. The
entity IDs below assume the device is named `Pergola` and sits in no area —
Home Assistant derives each ID from the device name, its area, and the entity's
display name at creation time, so yours may carry a prefix (e.g.
`binary_sensor.terrasse_pergola_rain_hold`). Look them up by name if in doubt.

| Entity | What it does |
|---|---|
| `select.pergola_mode` | Switch between **Hiver** (winter, follow the sun), **Été** (summer, block the sun), and **Manuel** (automation off). |
| `button.pergola_recalibrate` | Force a full close-and-verify calibration cycle. Use after a power outage or if the cover drifted. |
| `button.pergola_refresh_target` | Trigger an immediate control loop run. Handy when tweaking settings. |
| `binary_sensor.pergola_ready` | Lit once the morning calibration step has run (it no longer moves anything, see below). The pergola won't move until this is on. |
| `binary_sensor.pergola_calibrated_today` | Whether today's calibration step has run. A close through 0% is still guaranteed before the day's first descent. |
| `binary_sensor.pergola_sunny` | Live sunny/cloudy state (only if PV/light sensor configured). Its attributes show what the decision rests on, per sensor (`pv_*`, `lux_*`): `smooth` reading, learned `clear_sky` reading for the current sun position, their ratio `clearness`, and the `sunny_above` threshold in force. |
| `binary_sensor.pergola_rain_hold` | Lit while rain is suppressing all movement (only if a rain sensor is configured). |
| `binary_sensor.pergola_closed_away` | "Closed – Away": lit while an empty house is holding the pergola shut (only if a presence sensor is configured). Its `away` attribute shows the live presence reading — the two differ during the resume delay, and `resume_in_minutes` then counts that delay down. `resume_in_minutes` is `-` while nobody is home, because the clock isn't running. |
| `binary_sensor.pergola_movement_problem` | Lit when a recent movement failed to reach its target — check for mechanical blockage. A command the controller *refused* does not light it; its `lock_origin` attribute names any lock currently reported. |
| `sensor.pergola_profile_angle` | The current sun profile angle relative to the pergola face (degrees). Useful for calibration. |
| `sensor.pergola_solar_target` | The position the geometry says is optimal (%). |
| `sensor.pergola_final_target` | The position actually commanded after all overrides (%). Its `blocked_by` attribute names the override currently suppressing tracking — the slugs are listed with the priority order below — or `-` when nothing is. |
| `binary_sensor.pergola_blades_wet` | Lit while the blade channels are assumed to hold water, so a closed pergola stays closed (only if a wetness, rain or humidity sensor is configured). Not the same as the rain hold: this outlives the shower by hours. Seeing it on while the pergola tracks normally is correct — it only ever blocks opening from fully closed. |

### Modes

- **Hiver (Winter)** — Each morning the slats close, then track the sun upward as it rises and hold the highest position when the sun descends. Maximizes direct sunlight.
- **Été (Summer)** — Slats follow the sun's profile angle to block direct rays while preserving airflow and diffuse light. Flips blade side at midday.
- **Manuel (Manual)** — Control loop disabled. You're in charge.

Switch modes at any time via the **Mode** select. Switching to **Manuel** stops all automatic movement; switching back resumes from the next control tick.

### Troubleshooting

**The "Ready" sensor never turns on.** The morning calibration only runs once the sun rises above the configured minimum elevation (default 20°). Check that your sun elevation sensor is reporting a value and that the sun is actually that high — at higher latitudes in winter, it may not be. You can also press **Recalibrate** to force it.

**The pergola doesn't move at all.** Look at the `blocked_by` attribute on `sensor.pergola_final_target` — it names the override in one word (`rain`, `wet_blades`, `low_sun`, `safety_lock`, `parked_away`, `not_ready`, `manual`, …). If it's `-`, nothing is blocking and the pergola is simply already within `deadband` of its target.

**It stays closed after the rain, long after the rain hold cleared.** That's the wet gate: `binary_sensor.pergola_blades_wet` is on and `blocked_by` reads `wet_blades`. The blade channels hold water and dry far slower than a rain sensor goes dry — a couple of hours is normal, eight is possible. It releases within one tick of your wetness sensor going off. If you want it out of the way now, just open the pergola yourself: any position above 0% resumes normal tracking immediately.

**The pergola stayed closed after I got home.** That's summer presence parking, and it's meant to outlive your arrival by `presence_resume_delay` (default 30 min) so a brief trip out doesn't re-open it. `binary_sensor.pergola_closed_away` on with `away: False` is that state; `resume_in_minutes` says how much is left. Don't want to wait? Open the pergola yourself: any position above 0% releases the latch on the next tick and tracking resumes — same rule as the wet gate. (Before 1.24.0 the integration drove a hand-opened parked pergola back shut until the delay had run out.) If `resume_in_minutes` is `-` while you're home and the sensor is still on, you're on a version older than 1.23.0 — before that the countdown didn't start at all while humidity, rain, darkness or a safety lock was separately pausing movement, which could hold the pergola shut for days.

**It stays held long after the rain stopped.** That's `rain_clear_delay` (default 10 min, counted from the last moment the sensor read `on`), plus up to one `update_interval` before the release is picked up. Lower it, or set it to `0` if your rain entity already applies its own delay.

**Pergola stays at 60% even though it's clearly sunny.** The integration is in "cloudy" mode. Open `binary_sensor.pergola_sunny` and compare each sensor's `*_smooth` reading with its `*_sunny_above` threshold. If `*_clear_sky` looks too high for a clear day (a past sensor glitch, panels since shaded), it fades by 1% per day; to get out of the way now, lower `clear_sky_ratio` in the advanced cloud settings (`0` = fixed thresholds only). With no `*_clear_sky` value yet, only the fixed thresholds apply: adjust the peak PV power if your inverter is much smaller than the 3000 W default.

**Pergola tracks the sun on an overcast day.** Check the `*_clear_sky` attributes of `binary_sensor.pergola_sunny`: empty means no clear day has been seen yet at this sun position (and the recorder had no history to learn from), so only the fixed thresholds apply — it corrects itself after the first clear spell. Otherwise raise `clear_sky_ratio`.

**Pergola flickers between positions on a partly cloudy day.** The hysteresis duration (default 15 minutes) should already smooth this out. If it's still flickering, the issue is more likely your sensor — try the lux/PV combination if you only have one.

**Blades close too late in the morning.** That's `sun_az_min` — by default the facing direction − 90°, but if your building's wall shadows the pergola for longer, tighten it. Open **Settings → Devices & Services → Pergola Bioclimatique → Configure → Show advanced settings** to adjust.

**Blades jump open in the late afternoon while the sun is still hitting the pergola.** In summer mode the blades ramp up to the perpendicular/cloudy resting position on their own — if they jump there early instead, your `sun_az_max` is too low: the integration thinks the building already shadows the pergola and stops sun-tracking. Widen `sun_az_max` (advanced settings) so the window only closes once the sun is genuinely behind the structure.

**Blades close too much / not enough in summer.** Tweak `summer_blade_offset` in advanced settings. Positive value = more closure on the afternoon side; negative = less.

**Movement Problem sensor is lit.** A recent `set_cover_tilt_position` didn't land within tolerance. Check for mechanical blockage on the cover, confirm the entity responds to manual tilt commands, then press Recalibrate.

---

## For advanced users

Every default is intentional. The integration is pre-tuned for a typical aluminium waterproof louver pergola with a `0.92` blade pitch/width ratio and a `135°` mechanical max. If your hardware is different, or you want to dial in calibration precisely, read on.

### Pergola model presets

The setup wizard's "Pergola model" dropdown picks from a small registry of brand+model entries in [`presets.py`](custom_components/pergola_bioclimatique/presets.py). In v1.15 each shipped preset sets a single field: `max_opening_angle` (the mechanical blade tilt corresponding to 100% on the cover entity). Everything else stays at the integration's tuned defaults — manufacturers don't publish blade pitch, flip threshold, or any of the empirical parameters that come from field observation.

| Preset | Verified `max_opening_angle` | Source |
|---|---|---|
| Brustor B200 / B200 XL / B250 | 135° | Maintainer's B200 XL with 21cm blades |
| Renson Camargue | 150° | [renson.net](https://renson.net/en-us/products/pergolas/camargue) |
| Renson Camargue Skye | 135° | [renson.net](https://renson.net/en-us/products/pergolas/camargue-skye) |
| Renson Algarve | 150° | [renson.net](https://renson.net/en-us/products/pergolas/algarve) |
| Pratic Vision | 140° | [pratic.it](https://www.pratic.it/en/product/vision/) |
| Corradi Maestro | 140° | [corradi.eu](https://www.corradi.eu/en/products/bioclimatics/maestro) |
| Solembra Sol Izzy / Sol Me / Sol Design | 160° | Manufacturer spec sheets via [batiactu.com](https://produits.batiactu.com/) — all three Solembra ranges share the same 0–160° blade module |

**End-to-end validation status**: only the Brustor B200 XL is field-validated. Other entries are taken at face value from the manufacturer's product page. The seasonal-mode algorithm itself was tuned on a Brustor-style waterproof louver pergola; non-Brustor users may need to tweak `flip_profile_threshold`, `phase_a_intercept`, and `summer_blade_offset` via the advanced view if they observe drift.

#### Contributing a correction or a new preset

If your pergola isn't listed, or a value is wrong for your installation:

1. **Quick path**: [open an issue](https://github.com/qelanhari/ha-pergola/issues) with your brand, model, and a link to the published spec sheet (or your own measurement). I'll add it to the next release.
2. **PR path**: append your entry to `custom_components/pergola_bioclimatique/presets.py`, run `pytest tests/test_presets.py`, and open a PR. Include the source URL in the entry's `source_url` field.

### Architecture

The integration is a single-device integration built around one `DataUpdateCoordinator`. All entities are thin views over `coordinator.data`. Pure solar math lives in `solar.py` (no Home Assistant imports — runs standalone and is exercised by `tests/test_solar.py`).

```
custom_components/pergola_bioclimatique/
├── __init__.py            — entry setup / unload / options reload
├── manifest.json          — version, HACS metadata
├── coordinator.py         — the brain: control loop, calibration, persistence
├── solar.py               — pure functions (compute_profile_angle, *_target, …)
├── clear_sky.py           — pure: learned clear-sky reading per sun position
├── clear_sky_store.py     — its persistence and seeding from the recorder
├── config_flow.py         — install wizard + Options flow (basic/advanced)
├── const.py               — every CONF_* / DEFAULT_*
├── presets.py             — pergola model preset registry
├── select.py / sensor.py / binary_sensor.py / button.py — entity surface
├── strings.json + translations/{en,fr}.json
```

See [CLAUDE.md](CLAUDE.md) for full architecture and control-loop details.

### Control loop logic

Each tick (`update_interval`, default 5 min) the coordinator:

1. Reads sun azimuth/elevation, optional PV/light/humidity/rain, safety-lock states.
2. Computes a **profile angle** (sun's angle relative to the pergola face) and a **solar target** in % via `solar.py`.
3. Applies overrides in priority order:
   - **Sun below `min_elevation`** → pause (`blocked_by: low_sun`).
   - **Rain hold** active → issue nothing at all (the pergola's own controller handles closing) (`blocked_by: rain`).
   - **Safety lock** `temperature` / `security` → close and hold (`blocked_by: safety_lock`). A `rain` origin is ignored (the rain sensor above already decided).
   - **Parked for absence** (summer) → target 0% (`blocked_by: parked_away`). Latched at the previous close through 0%, not the moment everyone left. Released early by opening the pergola by hand.
   - **Not-yet-calibrated** → don't move; wait for morning calibration (`blocked_by: not_ready`).
   - **Outside sun exposure window** (`sun_az_min` / `sun_az_max`) → fall back to `cloudy_target` (building itself shadows the pergola).
   - **Cloudy** → fall back to `cloudy_target`; in winter, hold the previously commanded position if higher.
   - **Solar target < min_useful_percent** → fall back to `cloudy_target` (twilight standby guard).
   - Otherwise → use the **solar target**.
4. **Wet gate** — if the pergola is at 0% and the target is higher and the blades are wet, stay closed (`blocked_by: wet_blades`). This one is not a top-of-loop override: it sits at the movement decision, because it needs both the target and the current position.
5. Quantizes by `step_size` and applies the `deadband` before issuing `cover.set_cover_tilt_position` (or `open_cover_tilt` / `close_cover_tilt` at the 0% / 100% extremes — preserves mechanical calibration).

The remaining `blocked_by` slugs cover states that aren't overrides: `startup` (the
read-only first cycle after a restart), `manual` (Mode is Manuel), `no_cover` (no cover
entity configured) and `recalibration_failed` (a descent recalibration didn't verify).
Being already within `deadband` of the target reports nothing — that's the normal
resting state, not a block.

**These gates suppress *movement* only.** Absence bookkeeping — the resume clock and the
latch — runs on every tick regardless: at night, while the blades are wet, under a
rain hold or a safety lock, and in Manual mode. Otherwise coming home during a humid
spell would never start the countdown, and the pergola would stay parked "for an empty
house" until the weather happened to clear (fixed in 1.23.0).

State that must survive restarts (last calibration date, cloud hysteresis state, smoothed PV, last commanded position) is persisted to `Store` every cycle.

### Winter mode — follow and hold

`compute_winter_target(profile_angle, calibration_offset, current_pos, max_opening_angle, step_size)`:

```
raw_angle = profile_angle + calibration_offset
percent = (raw_angle / max_opening_angle) × 100
return max(quantize(percent, step_size), current_pos)
```

The `max(…, current_pos)` keeps the position from descending as the sun sets, holding the peak target reached for the day. The hold is released from the morning calibration until the first move of the day, so the low dawn target is a descent: the pergola closes through 0% and starts the day from the first sun ray. Up to 1.24.0 the evening position (≈95%) was instead held all the next day.

### Summer mode — two-phase

`compute_summer_target(profile_angle, calibration_offset, max_opening_angle, step_size, pitch_ratio, flip_profile_threshold, summer_blade_offset, phase_a_intercept, cloudy_target=None)`:

**Phase A** (profile_angle < flip_threshold) — **linear ramp**:
```
target_pct = phase_a_intercept + (100 - phase_a_intercept) × (profile / flip_threshold)
```
Theoretical cutoff geometry has the wrong slope for real blades; field observation showed a linear ramp matches reality across the whole pre-bascule range.

**Phase B** (profile_angle ≥ flip_threshold) — **cutoff geometry**:
```
δ = arccos(pitch_ratio × sin(profile))
blade_angle = profile - 90 + δ + calibration_offset + summer_blade_offset
target_pct = (blade_angle / max_opening_angle) × 100
```
Quantized by `step_size`. If `blade_angle ≤ 0` (degenerate edge case just after the flip) → 100% (max opening).

**Phase B cap** — perpendicular blades (90° of `max_opening_angle`, ≈ 67% at 135°) are the last position that still casts shade; past it the raw geometry keeps opening toward 100% while tracking sun the blades can no longer block. So phase B is capped at `min(cloudy_target, perpendicular)` (quantized): the blades ramp up to the cap through the afternoon and rest there. `cloudy_target` can only lower the resting point, never push tracking past perpendicular. (The coordinator always passes `cloudy_target`; calling the function without it gives the raw uncapped curve.)

### Cloud detection

Each configured sensor (PV power, illuminance) is smoothed, then compared with two thresholds; `decide_sunny` in `solar.py` combines the votes.

- **Fixed threshold** — position-only, from the configuration. PV: `max(0, cos(AoI)) × pv_max × pv_sunny_ratio`, AoI from the declared panel azimuth / tilt. Lux: `lux_sunny_ratio × sin(elevation)`.
- **Clear-sky reference** (`clear_sky.py`) — what the sensor really reads under a clear sky *at this sun position*: the highest smoothed reading seen in each 5° azimuth × 2.5° elevation bin. The same sun position means the same clear-sky reading in any season, and the real orientation, shading and saturation of each sensor are learned rather than modelled. A sensor votes **sunny above `max(fixed, clear_sky_ratio × reference)`** and **cloudy at or below `max(fixed, ⅔ × clear_sky_ratio × reference)`**; in between it keeps the previous state. With the default 0.6 that is sunny above 60% of clear sky, cloudy below 40% — overcast reads 15–30%, thin haze 70% and more.
- The reference can only **raise** the bar above the fixed threshold. Until a position has been seen under a clear sky — or if it only ever saw grey days — the fixed threshold decides alone, exactly as before v1.25.
- **Learning**: on first start the reference is seeded from the recorder's hourly means for the two sensors over the past year (once per sensor entity, in the background; changing the entity starts over). After that every cycle teaches it. A bin loses 1% per day it is visited, so it follows soiling or new shade and forgets an outlier; PV readings are capped at 1.2 × `pv_max_watts`. A bin nobody has seen borrows from its neighbours (±10° azimuth, ±2.5° elevation). Stored in `.storage/pergola_bioclimatique.clear_sky`.
- **OR-combine** observable votes: PV says sunny OR lux says sunny → sunny.
- **Observability gates**: PV only counts when `cos(angle_of_incidence)` on the panel exceeds `pv_observable_cos` (panel must actually see the sun). Lux only counts when sun azimuth is in `[lux_az_min, lux_az_max]` (lux sensor must see direct sun).
- **Blind spot**: if neither sensor is observable, hold the previous `is_sunny` state — don't go cloudy just because the geometry is unfavorable.
- **Hysteresis**: minimum `hysteresis_duration` seconds between state flips (default 15 min). Prevents flickering during scattered clouds.

### Morning calibration

When sun elevation crosses `min_elevation` and `ready` is False, the integration marks today as calibrated and unlocks — **without moving**. It logs whether the cover still sits at `last_known_position` (the last position the integration itself commanded) or was moved since (by remote, or by the controller's own rain close).

The mechanical zero the mechanism needs is provided by the **descent rule** instead: midnight clears the descent-calibrated flag, so the day's first descent closes through 0% before moving. Openings never needed a zero — the summer phase A ramp opens all morning without one — and in summer the day's first move is almost always an opening. In winter it is a descent by design (see *Winter mode*), so a winter morning still closes and reopens. Until 1.24.0 the dawn step closed the pergola whenever it had been moved by hand the evening before, which is what a "morning calibration" looked like in practice: a pointless close-and-reopen.

Rain, an already-parked pergola and a `temperature` / `security` lock still defer the step; the next unblocked cycle retries it. `button.pergola_recalibrate` still performs a real close-and-verify on demand.

### Rain handling and safety locks

**The rain sensor is the single authority on whether commands may be sent.** The
controller's own priority lock is a secondary signal — consulted for hardware
alarms and to explain refusals, never to decide about rain. That split exists
because the two disagree badly in practice: on one observed pair of showers the
lock reported `rain` only *after* the rain had stopped, and on another it held
`rain` for ~16 minutes past the rain sensor drying. Treating it as a blocker
meant a value the controller was slow to clear could freeze the pergola.

**`rain_entity`** — any on/off entity. While it reads `on`, and for
`rain_clear_delay` minutes after rain was last seen, the control loop returns
before issuing any command and morning calibration is deferred. The release is
timed from the last moment the sensor was observed `on`, persisted as
`rain_last_on` in the `Store` — so a restart in clear weather never holds, while
a restart mid-shower resumes the remaining delay. `binary_sensor.pergola_rain_hold`
shows the live state. When the hold clears, the next cycle simply drives to the
current solar target from wherever the controller left the blades.

Because nothing fires when the delay merely *expires*, release takes effect on the
next control tick — so the effective hold is `rain_clear_delay` plus up to one
`update_interval`. Erring long is the safe direction here.

**`priority_lock_entity`** — the controller's own priority-lock originator:

- **`temperature` / `security`** → close the pergola and hold. Idempotent: the
  close is only commanded when the blades aren't already shut, so a lock lasting
  hours doesn't re-issue it every tick.
- **`rain`** → ignored for gating, per the above.
- **Any origin** → a command that fails to take effect is logged as *refused*
  and does **not** increment the failure counter or light
  `binary_sensor.pergola_movement_problem`. That keeps the alert meaningful as a
  genuine mechanical-blockage signal. A lock-free failure still counts.

A lock appearing triggers an immediate re-evaluation rather than waiting for the
next tick. There is no separate watchdog task (removed in v1.21.0, along with the
`priority_lock_timer_entity` field it depended on — that sensor proved unreliable
and nothing reads it now).

### Wet-blade protection

The blade channels hold rainwater. Opening tilts them and tips it out, onto whoever is
underneath — so the pergola must not open while the blades are wet. But *humid air* is
not wet blades, and treating it as such is how earlier versions sat frozen for a whole
day on a muggy afternoon.

Wetness is decided like this:

```
wet = wetness pad reads ON                      (authoritative: real water, dew included)
      OR rain within the last dry_floor_delay   (net for a pad that dries before the
                                                 channels do — the pad is small and
                                                 exposed, the channels pool water)
      OR (pad unreadable AND humidity >= humidity_max
          AND rain within humid_dry_delay)      (the pad's stand-in, nothing more)
```

Two properties matter. **A readable pad wins in both directions**: when it says dry, the
pergola opens even if the air is still humid — otherwise a muggy post-rain day would hold
it shut till evening. And **humid air with no rain on record never holds it**: the time
terms are measured from when rain was last actually seen, so with no rain in the log they
are simply false.

The gate is then narrow on purpose:

```
pergola at 0%   +  target higher  +  wet   ->  stay closed
pergola above 0%                            ->  track normally, wet or not
any target at or below current position      ->  always allowed
```

**0% is the only position that counts as closed.** Anything above it means something has
already opened the pergola and already drained the channels — so there is nothing left to
protect, and tracking resumes. That is also what makes a manual command from the physical
remote or the app stick: open it yourself and the integration picks up your position on
the next tick instead of shutting it again.

Closing is never gated, which keeps everything above it intact: the rain sensor still
vetoes all movement while it's raining, and the controller's `temperature` / `security`
freeze guard still closes and holds regardless of any of this.

The one place the gate fires from a position above 0% is the summer phase A→B flip, whose
descent closes *through* 0% and would otherwise reopen in the same cycle. The check runs
again right after that descent — at that instant the pergola is at 0%, so it is the same
rule, not an exception.

### Presence parking (summer)

Configure `presence_entity` and, in summer mode, an empty house eventually holds
the pergola closed. The sequencing is deliberate — leaving doesn't move anything:

```
LEAVE 10:00 (summer, tracking)
  10:00–12:40   keeps tracking normally
  12:40         the phase A→B flip drops the target from ~100% to ~10%,
                so the descent recalibration closes through 0%
                → LATCH: stay at 0% instead of opening back up
  next days     stays shut; calibration is skipped, so nothing moves
RETURN          tracking resumes once presence has been back
                for presence_resume_delay (default 30 min);
                binary_sensor.pergola_closed_away shows
                resume_in_minutes counting it down
MANUAL OPEN     any time while parked: releases the latch on the
                next tick, tracking resumes immediately
```

Parking happens at the **next close the algorithm was going to perform anyway**
— the flip-driven descent recalibration — so it never invents a movement. Leaving
after the flip means the pergola tracks out the rest of the day and the next
morning too, and parks at that day's flip (the dawn step no longer closes).

Once parked, the dawn step is skipped entirely and `ready` stays off. A parked
pergola is at 0% by construction, so an open one was opened by a person — the
latch clears at once and tracking resumes, whoever is home.

The resume delay is one-directional — only coming back is debounced, since a
brief return shouldn't re-open a parked pergola. Winter mode ignores presence
completely.

The resume clock is independent of everything that pauses movement, and of Manual
mode: it runs from the moment presence actually came back, so returning at 22:00
means the latch is already gone by sunrise and the morning calibration runs normally.
Both the latch and the clock are persisted, so a restart mid-countdown neither
restarts the wait nor resurrects a latch that had already cleared.

If the blades are wet when the latch clears, the pergola calibrates (a close is always
allowed) and then sits at 0% until they dry, reporting `blocked_by: wet_blades`.

### Parameter reference

#### Geometry (Step 2 → advanced)

| Parameter | Default | Range | Description |
|---|---|---|---|
| `face_azimuth` | 130° | 0–360 | Compass direction the pergola faces. |
| `max_opening_angle` | 135° | 90–180 | Mechanical blade tilt at 100%. |
| `calibration_offset` | -10° | -30 to +30 | Permanent mechanical correction added to computed blade angle. |
| `blade_pitch_ratio` | 0.92 | 0.5–1.2 | Blade pitch (centre-to-centre) ÷ blade width. Drives the phase B cutoff curve. |
| `flip_profile_threshold` | 80° | 60–90 | Profile angle at which summer blades flip from side A (clamped 100%) to side B (cutoff geometry). |
| `summer_blade_offset` | 0° | -30 to +30 | Additional blade-angle correction applied to phase B only. Positive = closer afternoon side. |
| `phase_a_intercept` | 40% | 0–80 | Target % at profile=0 for the linear morning ramp. |
| `sun_az_min` | face-90° | 0–360 | Below this sun azimuth, building shadows the pergola → fall back to cloudy_target. |
| `sun_az_max` | face+90° | 0–360 | Above this sun azimuth, building shadows the pergola → fall back to cloudy_target. Keep it wide: the summer phase-B cap handles the normal end-of-afternoon resting; this is only the building-shadow guard. |

#### Operation (Step 3)

| Parameter | Default | Range | Description |
|---|---|---|---|
| `update_interval` | 5 min | 1–30 | Control loop period. |
| `step_size` | 5% | 1–10 | Position quantization (reduces mechanical wear). |
| `deadband` | 2% | 1–10 | Minimum change to trigger a movement. |
| `cloudy_target` | 60% | 0–100 | Position when cloudy / in standby / outside sun-exposure window. Also caps the summer phase-B ramp (bounded by perpendicular blades — see Summer mode). |
| `min_useful_percent` | 9% | 0–30 | Below this solar target, switch to cloudy_target (twilight guard). |
| `humidity_max` | 80% | 50–100 | Only used when no wetness sensor is readable: above this humidity, and only within `humid_dry_delay` of real rain, the blades count as wet and a closed pergola stays closed. It no longer pauses the automation on its own. |
| `min_elevation` | 20° | 5–40 | Below this sun elevation, control loop and morning calibration stay idle. |
| `rain_clear_delay` | 10 min | 0–60 | How long the rain hold stays on after `rain_entity` goes dry. `0` = trust the entity as-is. |
| `dry_floor_delay` | 60 min | 0–240 | Minutes after rain during which the blades count as wet even if the wetness pad already reads dry — the channels dry slower than the pad. `0` = trust the pad alone. |
| `humid_dry_delay` | 480 min | 0–720 | Fallback for installs with no wetness pad: minutes after rain during which humidity above `humidity_max` counts as wet blades. `0` = never infer wetness from humidity. |
| `presence_resume_delay` | 30 min | 0–180 | How long presence must be continuously back before summer tracking resumes. `0` = resume on the first present reading. |

#### Cloud detection (Step 4 → advanced; only if PV or light sensor configured)

| Parameter | Default | Range | Description |
|---|---|---|---|
| `pv_max_watts` | 3000 W | 100–20000 | Inverter peak power under ideal conditions. |
| `pv_panel_azimuth` | = face_azimuth | 0–360 | Compass direction PV panels face. Override if panels are on a different roof slope. |
| `pv_panel_tilt` | 30° | 0–90 | PV panel tilt from horizontal. |
| `pv_sunny_ratio` | 0.50 | 0.1–1.0 | Fixed PV threshold: fraction of modelled clear-sky power above which sky is sunny. |
| `pv_smooth_alpha` | 0.4 | 0.1–0.9 | Exponential smoothing weight (higher = more reactive). |
| `hysteresis_duration` | 900 s | 60–3600 | Minimum time before flipping sunny/cloudy state. |
| `lux_sunny_ratio` | 25000 lx | 1000–100000 | Fixed lux threshold (applies sin(elevation) factor). |
| `pv_observable_cos` | 0.4 | 0.0–0.9 | Min cos(AoI) on panel for PV to vote. |
| `lux_az_min` | 120° | 0–360 | Lux observable: min sun azimuth. |
| `lux_az_max` | 260° | 0–360 | Lux observable: max sun azimuth. |
| `clear_sky_ratio` | 0.6 | 0.0–1.0 | Share of the learned clear-sky reading (same sun position) a sensor must exceed to vote sunny. Only ever raises the fixed thresholds. `0` = fixed thresholds only. |

All steps 2–4 parameters are reconfigurable at runtime via **Options** without restarting Home Assistant. When you save Options, the integration reloads automatically.

### Calibration walkthrough

Once installed and running, watch the pergola on a clear day with the **Profile Angle**, **Solar Target**, and **Final Target** sensors graphed in your dashboard.

**To find your `flip_profile_threshold`**: in summer mode, watch the moment a first beam of sun starts to slip between the fully-tilted blades. The value of `sensor.pergola_profile_angle` at that moment is your threshold. Default 80° works for most setups.

**To find your `phase_a_intercept`**: pick any moment in summer phase A where you can visually confirm what closure is "just enough" to block direct rays. Read the profile angle and target. Solve:
```
intercept = (target_pct × flip_threshold - 100 × profile) / (flip_threshold - profile)
```
e.g. if at profile=60° the minimum that blocks rays is 85%, with flip_threshold=85°: intercept ≈ (85·85 − 100·60) / (85−60) = 40%.

**To find your `blade_pitch_ratio`**: measure the centre-to-centre distance between two adjacent blades (pitch) and divide by the blade width. Most products give both in their spec sheet.

**To find your `calibration_offset`**: on a clear morning with default settings, watch whether the pergola is closing too much or too little. Adjust by ±5° at a time. Negative values open more, positive values close more.

### Release process (HACS)

HACS detects new versions only from **GitHub releases**, not plain tags. To ship:

1. Bump `version` in `custom_components/pergola_bioclimatique/manifest.json`.
2. Commit and tag.
3. Create a GitHub release for that tag (`gh release create v1.X.Y …`) — a tag alone is not enough.

### Contributing

Issues and PRs welcome at https://github.com/qelanhari/ha-pergola.

For algorithm / control-loop changes, please add tests in `tests/test_solar.py` (the math module is HA-runtime free and easy to test). For UI / config-flow changes, please keep `strings.json`, `translations/en.json`, and `translations/fr.json` in sync.
