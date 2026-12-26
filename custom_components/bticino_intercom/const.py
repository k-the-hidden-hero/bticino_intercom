"""Constants for the BTicino integration."""

from homeassistant.const import Platform

DOMAIN = "bticino_intercom"
TOKEN_STORAGE_VERSION = 1

PLATFORMS: list[Platform] = [
    Platform.LOCK,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SENSOR,
    Platform.LIGHT,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.SWITCH,
    Platform.NUMBER,
    Platform.SELECT,
]

# BNC3 do-not-disturb (#71): the temporary mute lasts this many minutes unless
# the duration number entity says otherwise. Durations live in the entry's
# hass.data under this key, shared by the number and the select.
DND_DURATION_STORE = "dnd_duration_minutes"
DEFAULT_DND_DURATION_MINUTES = 60


# Default values
DEFAULT_NAME = "BTicino Classe 100X/300X"

# Events / Push Types
EVENT_TYPE_INCOMING_CALL = "incoming_call"
EVENT_TYPE_ANSWERED_ELSEWHERE = "answered_elsewhere"
EVENT_TYPE_TERMINATED = "terminated"
EVENT_TYPE_REJECTED = "rejected"
EVENT_TYPE_MISSED_CALL = "missed_call"
EVENT_TYPE_ACCEPTED_CALL = "accepted_call"

# Module Types (Based on Variant Subtype)
SUBTYPE_DOORLOCK = "bndl_doorlock"
SUBTYPE_STAIRCASE_LIGHT = "bnsl_staircase_light"
SUBTYPE_EXTERNAL_UNIT = "bneu_external_unit"

# Dispatcher signal
SIGNAL_CALL_RECEIVED = f"{DOMAIN}_call_received"

# Logbook Event Types
EVENT_LOGBOOK_INCOMING_CALL = f"{DOMAIN}_incoming_call"
EVENT_LOGBOOK_ANSWERED_ELSEWHERE = f"{DOMAIN}_answered_elsewhere"
EVENT_LOGBOOK_TERMINATED = f"{DOMAIN}_terminated"
EVENT_LOGBOOK_MISSED_CALL = f"{DOMAIN}_missed_call"
EVENT_LOGBOOK_ACCEPTED_CALL = f"{DOMAIN}_accepted_call"

# Frontend / automation event
EVENT_CALL = f"{DOMAIN}_call"

# Data keys for coordinator
DATA_LAST_EVENT = "last_event"

# Coordinator update interval (in minutes)
UPDATE_INTERVAL = 5

# Lock specific constants
LOCK_RELOCK_DELAY = 5  # seconds

# Call sensor specific constants
CALL_SENSOR_TIMEOUT = 30  # seconds: how long the device rings

# Camera specific constants

# --- Call session tracking ---
# Window during which a session_id is remembered as "recently closed",
# so duplicate terminate/rescind RTC events (Netatmo push retransmits
# to multiple receivers) don't trigger redundant API refreshes. Fixes #56.
CLOSED_SESSION_DEDUP_WINDOW = 60  # seconds
# A status push (incoming/missed/accepted call) names its call by session id,
# so a repeat is a duplicate however late it comes; the window only bounds how
# long the ids are remembered. #106 saw copies of one ring arrive in bursts.
STATUS_PUSH_DEDUP_WINDOW = 3600  # seconds

# --- Event history ---
HISTORY_STORAGE_VERSION = 1
HISTORY_DEFAULT_RETENTION_DAYS = 30
HISTORY_DEFAULT_MAX_EVENTS = 500
HISTORY_MAX_RETENTION_DAYS = 365
HISTORY_MAX_MAX_EVENTS = 5000

# Option keys (kept as plain strings to avoid breaking existing entries)
OPT_HISTORY_ENABLED = "history_enabled"
OPT_HISTORY_RETENTION_DAYS = "history_retention_days"
OPT_HISTORY_MAX_EVENTS = "history_max_events"
OPT_VIDEO_RELAY = "video_relay"

# The picture for a call without a photo: a colour for all the entrances, or
# one that each takes from its name. As hue and strength.
OPT_PLACEHOLDER_COLOR = "placeholder_color"
PLACEHOLDER_AUTOMATIC = "automatic"
PLACEHOLDER_COLORS = {
    "blue": (210, 1),
    "green": (155, 1),
    "orange": (32, 1),
    "purple": (255, 1),
    "red": (350, 1),
    "gray": (0, 0),
}

# How long a call waits for the bridge's incoming_call push before it is taken
# or rejected, and an answered one for the browser's media connection. Some
# devices (#137) and clients never report one of them.
INCOMING_CALL_WAIT_SECONDS = 5
