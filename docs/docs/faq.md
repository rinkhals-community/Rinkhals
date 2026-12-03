---
title: FAQ
weight: 4
#hide:
#  - navigation
---

## My printer is stuck with error 11407
GoKlipper (1) is not starting properly, it's most likely due to a printer configuration issue.
{ .annotate }

1. GoKlipper is Anycubic's reimplementation of Klipper in Go

Please check the information in [I got 11407 or my printer doesn't boot anymore](about/printer-configuration.md#i-got-11407-or-my-printer-doesnt-boot-anymore)

## The load average is huge (10+) - is the printer overloaded?

Almost certainly not. The single-core CPU on these printers is typically idle 30-50% of the time even when the load average reads 10-13. The number looks alarming because Linux's load average counts a category of processes that don't actually use the CPU.

A handful of kernel threads on this hardware are permanently parked in **uninterruptible-sleep (D state)** waiting on hardware semaphores:

- **5 Realtek WiFi driver threads** (`RTW_XMIT_THREAD`, `RTW_RECV_THREAD`, `RTW_CMD_THREAD`, `RTWHALXT` x2) from the out-of-tree `RTL8723DS` vendor driver. They block on a kernel semaphore until a packet or command arrives.
- **6 Anycubic vision pipeline threads** (`vmcu`, `vsys`, `vpss`, `vrga`, `vrgn`, `vlog`) from the stock kernel modules that drive the camera and AI failure-detection hardware. They block on hardware events.

Linux counts both **R** (runnable) and **D** (uninterruptible-sleep) tasks toward the load average. On a desktop, D-state usually means a process is stuck on disk I/O, which is real work. On this printer, D-state is the resting state of those 11 kernel threads, so they contribute a permanent floor of ~11 to the load average regardless of what the system is actually doing.

When evaluating whether the printer is under real pressure, look at:

- **`top` idle %** - the CPU usage panel. If you have meaningful idle time, the CPU is not saturated.
- **The 4th field of `/proc/loadavg`** - it reads `running/total`. On a single core, sustained values above 2 or 3 in the `running` count indicate genuine queueing.
- **`free`** - this device ships with very little RAM headroom. Real performance issues here usually come from memory pressure, not CPU load.

There is no practical way to remove these kernel threads. The Realtek driver is a closed-source vendor driver that would need to be replaced with the upstream `rtw88` driver and rebuilt against the kernel; the Anycubic vision threads are part of proprietary modules with no source available, and disabling them would break the camera and failure detection. The load number is misleading on this hardware by design, but the system itself is fine.

## I'm getting "Timer too close" errors during prints
This is often caused by MCU starvation when GoKlipper receives too many small, high-resolution G-Code segments combined with rapid Dynamic Cooling fan adjustments (frequent `M106` / `M160` commands). 

If you are using **Anycubic Slicer Next** or **Orca Slicer**:
1. Increase your **Max Deviation** settings (under Print settings > Precision) to reduce the G-Code fragment density.
2. Consider disabling **Dynamic overhang cooling** or reducing the frequency of fan speed changes, as the constant back-and-forth commands can overwhelm the host proxy.
*(Note: As of Rinkhals 20260501_01, core priority processes have been optimized to better mitigate this, but slicer adjustments remain the best practice.)*

## Leveling always probes the whole bed, never an adaptive mesh

The printer firmware decides on adaptive leveling by reading four comment lines from your G-code. If they are missing, ticking Leveling when you send a print runs a full-bed mesh every time. Some printer presets, especially older custom ones, don't write them.

To fix it, open your printer preset in Anycubic Slicer Next, go to **Machine G-code > Machine start G-code**, and add these lines after your `G9111` line:

```
; print_bed_min = {print_bed_min[0]},{print_bed_min[1]}
; print_bed_max = {print_bed_max[0]},{print_bed_max[1]}
; first_layer_print_min = {first_layer_print_min[0]},{first_layer_print_min[1]}
; first_layer_print_max = {first_layer_print_max[0]},{first_layer_print_max[1]}
```

Re-slice, and check that the lines in your G-code now show numbers, for example `; first_layer_print_min = 148.088,6.37019`. Then send the print with Leveling ticked. The printer will probe only the area around your first layer, plus a small margin. Very small prints get a slightly larger area, because the firmware enforces a minimum mesh size.

On a Kobra S1 with firmware 2.7.2.7, the adaptive mesh also shows up in the Mainsail and Fluidd Heightmap while the print is running. On other models and firmware, the Heightmap still shows the saved default mesh.

## Should I use installer-\*.swu or update-\*.swu?

The installer-\*.swu is the Rinkhals Installer tool. It's like a web installer on steroids. Using this tool you can download any Rinkhals or system firmware and perform some other operations. Check more details on the [Installer page](about/rinkhals-installer.md)

The update-\*.swu is the full Rinkhals package. There's no installation screen here, it will just install the downloaded Rinkhals version on your printer. Useful for offline installations for example.

Either way, select the right SWU for your printer, download it and install it as described in the [installation page](about/installation-and-firmware-updates.md).

## How can I print multicolor / with the ACE from Orca Slicer?
Filament mapping is stored in the gcode and depends on your slicer configuration.

In Orca, you can add 4 filaments and they will be mapped with the 4 slots of the ACE Pro from left to right. You can then either export gcode or print directly.

![Orca Slicer Filament settings panel with 4 filaments](./assets/orca-filament.webp)

Later, if you need to print with only one filament, you’ll need to remove the other and keep only one before exporting gcode or printing.

## Does Rinkhals feed filament from the ACE at print start?
Yes, in one case: the touchscreen Color Match → Print flow does not load filament, so a print started after the ACE retracted would begin with an empty nozzle. Rinkhals fills that gap when all of these hold:

- no ACE gate is loaded into the toolhead,
- the file selects no tool itself (no `T0`, `T1`, ... or `MMU_CHANGE_TOOL`; the printer loads those at the first tool change),
- a gate was picked with Color Match.

It then waits until the nozzle target is at least 190 °C and the nozzle is within 10 °C of it, so it does not feed during bed probing, and sends `FEED_FILAMENT` for that gate. It gives up after 10 minutes, or as soon as the print stops or a gate gets loaded another way.

Settings, under `[mmu_ace]` in `moonraker.custom.conf`:

```ini
[mmu_ace]
auto_feed: True
auto_feed_length: 80
auto_feed_speed: 25
```

| Setting | Default | What it does |
| --- | --- | --- |
| `auto_feed` | `True` | `False` turns the auto-feed off and leaves all loading to the printer, for example if it ever feeds at the wrong moment. |
| `auto_feed_length` | `80` | Millimetres to feed. Raise it for a longer tube between ACE and toolhead. Must be above 0. |
| `auto_feed_speed` | `25` | Feed speed in mm/s. Must be above 0. |

Reboot the printer after changing them. On the Kobra S1, do not restart only Moonraker; GoKlipper stops responding until the printer is power-cycled.

## After installing Rinkhals, the camera doesn't work in Anycubic apps

The camera cannot work both in OctoApp / Mainsail / Fluidd and Anycubic apps at the same time.
Rinkhals uses mjpg-streamer by default (available as an app).

When the app is started and enabled, the camera will be available in OctoApp, Mainsail, Fluidd and other Moonraker clients.

You have to disable and stop the app to make the camera work in Anycubic apps.

## My printer disappeared from the Anycubic app after turning on LAN mode

On recent firmware, the touchscreen's LAN mode toggle also removes the printer from your Anycubic account, so the app shows "Scan to add device". To keep using the Anycubic app in LAN mode, use the Cloud to LAN bridge app and its own LAN mode setting instead, see [Anycubic app in LAN mode](guides/anycubic-app-in-lan-mode.md).

## Can I use OctoApp with Rinkhals?
Yes, Rinkhals supports OctoApp out of the box. To work properly, OctoApp needs the Moonraker app and one of Mainsail and Fluidd app to be enabled.

You don’t need the octoapp companion from this repo: [Rinkhals.apps](https://github.com/rinkhals-community/Rinkhals.apps/) for OctoApp to work. This companion app will allow you to get live notifications if this is something you want.

## I cannot see my camera in OctoApp / Mainsail / Fluidd

First, make sure the mjpg-streamer app is enabled as described above. Then you will need to add your camera in Mainsail or Fluidd for it to be available in other apps. Default settings will work.

## How do I make Spoolman work?
Follow this guide: [https://github.com/utkabobr/DuckPro-Kobra3/issues/54#issuecomment-2540040852](https://github.com/utkabobr/DuckPro-Kobra3/issues/54#issuecomment-2540040852)

The code modifications are already in Rinkhals.

## How to get SSH access?
If Rinkhals is running on your printer, you can already connect to port 22 on your printer.

If you’re running stock firmware or any other, you’ll need to use the SSH SWU tool. This tool will start a SSH server on port 2222 on any firmware at any time.
1. Go to the releases page: [https://github.com/rinkhals-community/Rinkhals/releases](https://github.com/rinkhals-community/Rinkhals/releases)
2. Download the right SWU tools for your printer (tools-xxx.zip)
3. Extract and get the SSH tool you want
4. Copy the tool as `update.swu` on a FAT32 USB drive in a `aGVscF9zb3Nf` directory (same as during Rinkhals installation)
5. Use any SSH client to connect to your printer IP on port 2222


## How does Rinkhals work with official updates (stock OTA)?
When you install an official update, Rinkhals startup files will be overwritten and thus Rinkhals won't boot anymore.

In this case, you can reflash a Rinkhals version that supports your firmware version and it will start again. Your configuration will be kept.

If you update your printer firmware to a version that's not supported with Rinkhals, you can either:

- Wait for the new Rinkhals version to be released. Please do not open issues or ask for ETA, I'm working on my free time!
- Reinstall a supported version of your printer firmware and install a matching Rinkhals version
- Starting from 20250316_01, you can create a .enable-rinkhals file at the root of a USB drive, plug it and reboot your printer. It will force Rinkhals to start, but you might experience weird behavior or even worse as the version was not tested.
