"""Whole-system sensor collector that runs in the sensor image.

This package is standalone: it never imports from ``benchsuite``.
"""

# Written to the sensors.jsonl meta header as ``sensor_collector_version``.
# Distinct from the host's ``collector.version`` in results.json.
SENSOR_COLLECTOR_VERSION = 1
