"""Constants for the Day Ahead Energy Optimizer integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "daeo"
NAME = "Day Ahead Energy Optimizer"
MANUFACTURER = "DAEO"
VERSION = "2.2.4"

CONF_URL = "url"
CONF_TOKEN = "token"

DEFAULT_URL = "http://homeassistant.local:8099"
DEFAULT_SCAN_INTERVAL = timedelta(minutes=5)
PLAN_STALE_SECONDS = 6 * 3600
PLAN_MAX_AGE_SECONDS = 26 * 3600

# Control-loop resilience. A failed plan refresh used to zero the fleet and disarm
# on any provider hiccup; the current plan stays usable far longer than that.
DEFAULT_MAX_PLAN_AGE_MINUTES = 30.0
DEFAULT_SOC_MISMATCH_PCT = 10.0
DEFAULT_REFRESH_RETRY = timedelta(seconds=60)
ISSUE_CONTROL_DISARMED = "control_disarmed"
ISSUE_REFRESH_FAILED = "refresh_failed"

PLATFORMS = ["sensor", "binary_sensor", "calendar", "button", "select", "switch"]

STRATEGY_OPTIONS = ["minimize_cost", "minimize_import"]
