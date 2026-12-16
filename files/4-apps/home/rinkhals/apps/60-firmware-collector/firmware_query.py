"""
Single-shot Anycubic OTA query for this printer.

Uses the printer's own device certificate to ask Anycubic's MQTT OTA broker
whether a firmware newer than the currently installed version exists. The
check itself lives in /opt/rinkhals/lib/anycubic_cloud.py, shared with the
Rinkhals UI; collector.py puts that folder on sys.path.

No data is sent to anywhere other than Anycubic's own OTA broker (which
already knows this printer exists), directly or through cloud2lan-bridge
when it runs. The result is returned to the caller for the collector daemon
to decide what to do with it.

Adapted from rinkhals-firmware-site/firmware-fetcher/check_updates.py
which Martin Bogomolni wrote for the central scrape pipeline. This
version is single-printer-single-shot, no model spoofing, no chain walk.
"""

from typing import Any

import anycubic_cloud

def query_anycubic_ota() -> dict[str, Any]:
    """
    Ask Anycubic if a firmware newer than the printer's current version exists.

    Returns:
      {
        "current_version": "...",
        "next_version": "...",         # may be None if no update
        "package_url": "...",          # may be None
        "package_md5": "...",          # may be None
        "package_size": int,           # may be None
        "model_id": "...",
        "zone": "us"|"eu"|"cn"|...,
        "raw": {...}                   # full Anycubic response data, for debugging
      }

    Raises OSError when device.ini is missing, RuntimeError on other
    failures (missing api.cfg or version file, MQTT refused, timeout). A
    response with no update available is NOT an error; it just returns
    next_version=None.
    """
    cloud = anycubic_cloud.read_cloud_config()
    model_id = anycubic_cloud.read_model_id()
    if model_id is None:
        raise RuntimeError(f"Missing API config: {anycubic_cloud.API_CFG_PATH}")
    current_version = anycubic_cloud.read_firmware_version()
    if current_version is None:
        raise RuntimeError(f"Missing version file: {anycubic_cloud.VERSION_PATH}")

    route = anycubic_cloud.pick_route(own_identity=True)
    target = anycubic_cloud.ota_target(route, cloud, model_id, anycubic_cloud.OtaPurpose.COLLECTOR)
    answer = anycubic_cloud.query_ota(target, cloud, current_version)
    if answer.error:
        raise RuntimeError(answer.error)

    data = answer.data or {}
    return {
        "current_version": current_version,
        "next_version": data.get("firmware_version"),
        "package_url": data.get("firmware_url") or data.get("package_url"),
        "package_md5": data.get("firmware_md5") or data.get("package_md5"),
        "package_size": data.get("firmware_size") or data.get("package_size"),
        "model_id": model_id,
        "zone": cloud.zone,
        "raw": data,
    }
