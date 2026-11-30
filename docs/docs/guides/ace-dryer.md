# ACE Pro dryer

The ACE Pro has a built-in filament dryer. Rinkhals exposes it as a heater named `mmu0` (one per ACE unit: `mmu0`, `mmu1`, ...). You can start, watch and stop it from Fluidd or Mainsail.

## Start and stop

**Heater row (Fluidd and Mainsail Thermals / Temperatures):**

- Type a temperature in **Target** and press Enter to start the dryer at that temperature.
- Set **Target** to `0` to stop it.

The run length comes from the `dryer_duration` setting (default 120 minutes, see [Settings](#settings)).

**Console or macro:**

| Command | What it does |
| --- | --- |
| `MMU_DRYER [UNIT=0] DURATION=<min> TEMP=<°C>` | Start a run on ACE `UNIT` (0-based, default 0) of `DURATION` minutes (default `dryer_duration`) at `TEMP` °C (default 45). An ACE that is not connected is refused with a warning. Works from the console and the macro button. |
| `MMU_DRYER_DURATION DURATION=<min>` | Set the run length for later starts. Not saved across restarts. |
| `SET_HEATER_TEMPERATURE HEATER=mmu0 TARGET=<°C>` | Start at `TARGET` °C with the current run length. `TARGET=0` stops. |
| `MMU_DRYER_STOP UNIT=0` | Stop the dryer on unit 0. |
| `MMU_DRYER_START UNIT=0 DURATION=<min> TEMP=<°C>` | Full start command. `DURATION` and `TEMP` are optional; the defaults are the run length and 45 °C. |

Duration is in whole minutes. The minimum is 1 minute.

## The MMU_DRYER macro

Add this to `printer.custom.cfg` (or any config file Klipper loads):

```ini
[gcode_macro MMU_DRYER]
description: Dry an ACE: UNIT=ACE index from 0 DURATION=minutes TEMP=celsius
gcode:
    MMU_DRYER_STOP UNIT={params.UNIT|default(0)}
    MMU_DRYER_DURATION DURATION={params.DURATION|default(120)}
    MMU_DRYER_START TEMP={params.TEMP|default(45)} UNIT={params.UNIT|default(0)}
```

- `UNIT` (default 0) picks the ACE: `0` is the first, `1` the second, matching the heaters `mmu0`, `mmu1`.
- `DURATION` (minutes, default 120) sets the run length. Fluidd and Mainsail fill in the macro's default, so the button always sends it and `dryer_duration` is not used there. If you change `dryer_duration`, change `default(120)` in the macro to match.
- `TEMP` (°C, default 45) sets the target.
- Run it from the Macros panel, or type `MMU_DRYER UNIT=1 DURATION=90 TEMP=50` in the console.
- Reboot the printer after editing the file (touch screen or power cycle). Do not use `RESTART` or `FIRMWARE_RESTART`: GoKlipper does not support them and hangs until power-cycled.

`MMU_DRYER` is handled by Rinkhals in Moonraker, so the macro button and the console both start the dryer. The Klipper macro is there so Fluidd and Mainsail show the `UNIT`, `DURATION` and `TEMP` inputs; its body is not what starts the dryer, because GoKlipper cannot run `MMU_DRYER_START` from inside a macro.

`MMU_DRYER` only starts the dryer when it is sent through Moonraker: the macro button or the console. In a print file, GoKlipper runs the macro body instead, which cannot start the dryer. Use the console or the heater row for that.

When you edit the macro:

- Keep each parameter first on its own line. Fluidd reads only the first `params.NAME` on a line, so a parameter that only appears second gets no input box. That is why `UNIT` has the `MMU_DRYER_STOP` line to itself.
- Do not use `{% set %}` statements. GoKlipper failed to start (error 11407) with them.

## Watching a run

The heater row shows:

- **Temperature**: current hub temperature.
- **Target**: the setpoint (0 when stopped).
- **Power**: 100 % while drying, 0 when stopped. This is on/off only: the ACE does not report how hard its heater works, so it stays at 100 % even while holding temperature.

Moonraker also reports these fields on the object `heater_generic mmu0`:

| Field | Meaning |
| --- | --- |
| `dryer_status` | `drying`, `stop`, or `heater_err` when the ACE reports a heater fault |
| `dryer_duration` | Total minutes of the current run (0 when stopped) |
| `dryer_remaining` | Minutes left |

Query it with:

```
curl -s "http://<printer>:7125/printer/objects/query?heater_generic%20mmu0"
```

## Settings

Set these under `[mmu_ace]` in `moonraker.custom.conf`:

```ini
[mmu_ace]
dryer_duration: 120
temperature_sensor: True
humidity_sensor: False
```

| Setting | Default | What it does |
| --- | --- | --- |
| `dryer_duration` | `120` | Run length in minutes when a start gives no `DURATION` (heater row Target, `SET_HEATER_TEMPERATURE`, `MMU_DRYER` without `DURATION`). |
| `temperature_sensor` | `True` | Publish `heater_generic mmuN` for each ACE. `False` removes the heater row, its graph line and starting from **Target**; the `MMU_DRYER*` commands still work. |
| `humidity_sensor` | `False` | Also publish `temperature_sensor mmuN_humidity`, with the humidity in percent as its reading. Off by default because the ACE Pro reports 0. |

Reboot the printer after changing them (touch screen or power cycle). On the Kobra S1, do not restart only Moonraker; GoKlipper stops responding until the printer is power-cycled.

For the ACE's print-start auto-feed settings (`auto_feed`, `auto_feed_length`, `auto_feed_speed`), see the [FAQ](../faq.md#does-rinkhals-feed-filament-from-the-ace-at-print-start).

## Limits

- **Duration** is in whole minutes. The ACE's maximum run length is not confirmed; runs of 120 and 240 minutes have been seen on the hub.
- **Humidity:** the ACE Pro reports humidity as 0, so no humidity is shown unless `humidity_sensor` is on.
- **Restarts:** a dryer run is not restored after a Klipper or Moonraker restart. Start it again if needed.
- **Happy Hare:** the dryer is not part of Happy Hare; these are Rinkhals commands.
