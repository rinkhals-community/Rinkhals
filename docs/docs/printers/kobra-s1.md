---
title: Anycubic Kobra S1
---

## General

- **Software Base**: `GoKlipper`
- **Supported by Rinkhals**: `Yes`
- **SWU password**: `U2FsdGVkX1+lG6cHmshPLI/LaQr9cZCjA8HZt6Y8qmbB7riY`
- **Ex/Im password**: `2YLVrATRvUEnMeXk6Vtc7qxfzYM4TJzrLnEBma8zpUKeGtseGWqp4LXs7e8KeU2u`
- **SSH root password**: `rockchip`

## Components

!!! note "Help wanted"

    We don't have mainboard photos for the Anycubic Kobra S1 yet. If you own
    this printer and can contribute clear photos of the mainboard (front and
    back), please open a pull request or share them on
    [Discord](https://discord.gg/bQcrsteFGU).

## Run the controller fan during bed preheating

On the standard Kobra S1, the controller fan can stay off when only the bed is heating.
To run it at full power whenever the bed or hotend has a nonzero target, first check
that `printer.generated.cfg` already contains `[controller_fan controller_fan]`.
Back up [printer.custom.cfg](../about/printer-configuration.md) and add the following
override there. If you already override this section, edit it in place and preserve
any other heater names you use.

```ini
[controller_fan controller_fan]
heater: extruder,heater_bed
fan_speed: 1
```

Omit spaces after commas in the heater list. This keeps the existing motor triggers
and also runs the fan while the bed holds its target.

Once the printer is idle and cool, reboot it. With the motors off and the hotend
target at zero, briefly preheat just the bed. Check for airflow at the controller
fan, then turn the bed off. The reported fan percentage only indicates the command
sent to the fan.

## Community resources

- [Anycubic Kobra S1 + Rinkhals tuning](https://github.com/IponeRacing/anycubic-kobra-s1-rinkhals-tuning): a start G-code without `G9111` (time to first layer measured from 7:19 to 4:04 with Moonraker), OrcaSlicer presets, `printer.custom.cfg` examples (bed mesh, probing, ACE speeds, macros) and known pitfalls such as `TEMPERATURE_WAIT` in G-code files and `SET_GCODE_OFFSET` being ignored in print files.

## Firmware history

Check https://github.com/rinkhals-community/Rinkhals.Firmwares/blob/main/manifests-anycubic/manifest-ks1.json
