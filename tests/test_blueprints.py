"""Every blueprint, loaded from its own file and run as an automation."""

import asyncio
import shutil
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import template
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify
from homeassistant.util.yaml import load_yaml
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
    mock_platform,
)

from custom_components.bticino_intercom.const import DOMAIN, EVENT_CALL

from .conftest import DOORLOCK_ID, EXTERNAL_UNIT_ID
from .test_history import _FakeResponse, fake_session, patch_session  # noqa: F401
from .test_ringing_sensor import debug_logging  # noqa: F401

BLUEPRINTS = Path(__file__).parent.parent / "blueprints" / "automation"
DOOR_NOTIFICATIONS = ["doorbell_notification.yaml", "doorbell_actionable_notification.yaml"]
FRONT = "binary_sensor.front_call"
BACK = "binary_sensor.back_call"
PHONE_NAME = "Mario's Pixel"
NOTIFY_SERVICE = slugify(f"mobile_app_{PHONE_NAME}")  # as mobile_app names it


class Phone:
    """A phone with the companion app: keeps what it was sent and taps its buttons."""

    def __init__(self, hass, device_id):
        self.hass = hass
        self.device_id = device_id
        self.pushes = []

    @property
    def buttons(self):
        """Return the buttons of the newest notification."""
        return self.pushes[-1]["data"]["actions"]

    async def tap(self, action):
        self.hass.bus.async_fire("mobile_app_notification_action", {"action": action})
        await _settle()


@pytest.fixture
def phone(hass):
    """Pair a phone. mobile_app itself needs packages the test environment doesn't have."""
    entry = MockConfigEntry(domain="mobile_app")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("mobile_app", "pixel")}, name=PHONE_NAME
    )
    phone = Phone(hass, device.id)

    async def _device_notify(hass, config, variables, context):
        sent = {key: config[key] for key in ("title", "message", "data") if key in config}
        phone.pushes.append(template.render_complex(sent, variables))

    mock_platform(
        hass,
        "mobile_app.device_action",
        SimpleNamespace(
            ACTION_SCHEMA=cv.DEVICE_ACTION_BASE_SCHEMA.extend(
                {
                    vol.Required("type"): "notify",
                    vol.Required("message"): cv.template,
                    vol.Optional("title"): cv.template,
                    vol.Optional("data"): cv.template_complex,
                }
            ),
            async_call_action_from_config=_device_notify,
        ),
    )
    hass.services.async_register("notify", NOTIFY_SERVICE, lambda call: phone.pushes.append(call.data))
    return phone


@pytest.fixture
def start(hass, tmp_path):
    """Return a function that turns (blueprint, inputs) pairs into running automations."""
    hass.config.config_dir = str(tmp_path)
    shutil.copytree(BLUEPRINTS, tmp_path / "blueprints" / "automation")

    async def _start(*automations):
        config = [
            {"alias": f"a{index}", "use_blueprint": {"path": path, "input": inputs}}
            for index, (path, inputs) in enumerate(automations)
        ]
        assert await async_setup_component(hass, "automation", {"automation": config})
        await hass.async_block_till_done()
        assert [state.state for state in hass.states.async_all("automation")] == ["on"] * len(config)

    return _start


@pytest.fixture
def doors(hass):
    """Two entrances at rest, each with its lock. Returns the unlock calls."""
    for sensor in (FRONT, BACK):
        hass.states.async_set(sensor, "off", {"ringing": None})
    hass.states.async_set("lock.front", "locked", {"friendly_name": "Front door"})
    hass.states.async_set("lock.back", "locked", {"friendly_name": "Back gate"})
    return async_mock_service(hass, "lock", "unlock")


async def _settle():
    """Let the automations run. One that waits would hang async_block_till_done."""
    for _ in range(50):
        await asyncio.sleep(0)


async def _pass_time(hass, seconds):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await _settle()


async def _ring(hass, sensor=FRONT, session_id="s1", photo=True):
    """Ring as the call sensor does: on first, then the call's details."""
    hass.states.async_set(sensor, "on", {"ringing": {}})
    ringing = {"session_id": session_id}
    if photo:
        ringing |= {"snapshot_url": "https://example.com/snap.jpg", "stored": True}
    hass.states.async_set(sensor, "on", {"ringing": ringing})
    await _settle()


def _opened(calls):
    return [entity_id for call in calls for entity_id in call.data["entity_id"]]


def _entity(hass, domain, module_id):
    return next(
        state.entity_id for state in hass.states.async_all(domain) if state.attributes.get("module_id") == module_id
    )


def _notification(blueprint, phone, sensor=FRONT, lock="lock.front"):
    door = {"door_lock": lock} if blueprint == "doorbell_notification.yaml" else {"door_locks": {"entity_id": [lock]}}
    inputs = {"call_sensor": sensor, "snapshot_camera": "camera.snapshot", "notify_device": phone.device_id, **door}
    return blueprint, inputs


def _auto_open(sensor=FRONT, lock="lock.front", **inputs):
    always = {"time_start": "00:00:00", "time_end": "00:00:00", "open_delay": 0}
    return "doorbell_auto_open.yaml", {"call_sensor": sensor, "door_lock": lock, **always, **inputs}


# --- The two notifications with a button that opens the door ---


@pytest.mark.parametrize("blueprint", DOOR_NOTIFICATIONS)
async def test_one_tap_opens_one_door(hass, start, phone, doors, blueprint):
    await start(_notification(blueprint, phone), _notification(blueprint, phone, BACK, "lock.back"))
    await _ring(hass, FRONT)
    await _ring(hass, BACK)
    front, back = phone.pushes

    for old_fixed_id in ("OPEN_DOOR", "BTICINO_UNLOCK_1"):
        await phone.tap(old_fixed_id)
    assert _opened(doors) == []

    await phone.tap(front["data"]["actions"][0]["action"])
    assert _opened(doors) == ["lock.front"]
    await phone.tap(back["data"]["actions"][0]["action"])
    assert _opened(doors) == ["lock.front", "lock.back"]
    assert front["data"]["tag"] != back["data"]["tag"]  # both stay on the phone


@pytest.mark.parametrize("blueprint", DOOR_NOTIFICATIONS)
async def test_a_ring_nobody_reacts_to_opens_no_door(hass, start, phone, doors, blueprint, caplog):
    await start(_notification(blueprint, phone))
    await _ring(hass)
    assert phone.buttons

    await _pass_time(hass, 301)
    assert _opened(doors) == []
    assert "Error" not in caplog.text


@pytest.mark.parametrize("blueprint", DOOR_NOTIFICATIONS)
async def test_the_button_still_opens_during_the_conversation(hass, start, phone, doors, blueprint):
    await start(_notification(blueprint, phone))
    await _ring(hass)
    hass.states.async_set(FRONT, "off", {"ringing": None})  # answered
    await _pass_time(hass, 60)
    await phone.tap(phone.buttons[0]["action"])
    assert _opened(doors) == ["lock.front"]


@pytest.mark.parametrize("blueprint", DOOR_NOTIFICATIONS)
async def test_the_notification_waits_for_the_photo_of_this_ring(hass, start, phone, doors, blueprint):
    await start(_notification(blueprint, phone))
    await _ring(hass, photo=False)
    assert phone.pushes == []
    await _ring(hass)
    assert phone.pushes[0]["data"]["image"] == "/api/camera_proxy/camera.snapshot"

    hass.states.async_set(FRONT, "off", {"ringing": None})
    await _ring(hass, session_id="s2", photo=False)
    await _pass_time(hass, 5)
    assert len(phone.pushes) == 2  # no photo came, but somebody is at the door


@pytest.mark.parametrize(
    ("locks", "labels"), [("lock.front", ["Front door"]), (["lock.front", "lock.back"], ["Front door", "Back gate"])]
)
async def test_every_chosen_lock_has_its_button(hass, start, phone, doors, locks, labels):
    """The picker saves a single lock as a string."""
    blueprint, inputs = _notification("doorbell_actionable_notification.yaml", phone)
    await start((blueprint, {**inputs, "door_locks": {"entity_id": locks}}))
    await _ring(hass)
    assert [button["title"] for button in phone.buttons] == labels
    await phone.tap(phone.buttons[-1]["action"])
    assert _opened(doors) == [locks if isinstance(locks, str) else locks[-1]]


# --- A door that did not open ---


@pytest.mark.parametrize("problem", ["the command fails", "the lock is unavailable"])
@pytest.mark.parametrize("blueprint", [*DOOR_NOTIFICATIONS, "doorbell_auto_open.yaml"])
async def test_the_phone_is_told_when_the_door_did_not_open(hass, start, phone, doors, blueprint, problem):
    if problem == "the command fails":
        async_mock_service(hass, "lock", "unlock", raise_exception=HomeAssistantError("cloud down"))
    else:
        hass.states.async_set("lock.front", "unavailable")
    if blueprint == "doorbell_auto_open.yaml":
        await start(_auto_open(notify_device=phone.device_id))
        await _ring(hass)
    else:
        await start(_notification(blueprint, phone))
        await _ring(hass)
        await phone.tap(phone.buttons[0]["action"])
    assert phone.pushes[-1]["title"] == "Door Not Opened"


# --- Auto-open ---


async def test_auto_open_tells_the_phone(hass, start, phone, doors):
    await start(_auto_open(notify_device=phone.device_id))
    await _ring(hass)
    assert _opened(doors) == ["lock.front"]
    assert [push["title"] for push in phone.pushes] == ["Door Auto-Opened"]


async def test_auto_open_works_without_a_phone(hass, start, doors):
    await start(_auto_open())
    await _ring(hass)
    assert _opened(doors) == ["lock.front"]


@pytest.mark.parametrize("window", [(1, 2), (-2, -1)])
async def test_auto_open_keeps_to_its_hours(hass, start, doors, window):
    start_at, end_at = [(dt_util.now() + timedelta(hours=hours)).strftime("%H:%M:%S") for hours in window]
    await start(_auto_open(time_start=start_at, time_end=end_at))
    await _ring(hass)
    assert _opened(doors) == []


async def test_auto_open_waits_before_opening(hass, start, doors):
    await start(_auto_open(open_delay=5))
    await _ring(hass)
    assert _opened(doors) == []
    await _pass_time(hass, 5)
    assert _opened(doors) == ["lock.front"]


@pytest.mark.parametrize("blueprint", sorted(path.name for path in BLUEPRINTS.glob("doorbell_*.yaml")))
def test_only_a_doorbell_can_be_chosen_as_the_doorbell(blueprint):
    """The bridge's "busy" sensor is a binary sensor too, and would open the door with nobody there."""
    selector = load_yaml(BLUEPRINTS / blueprint)["blueprint"]["input"]["call_sensor"]["selector"]
    assert selector["entity"]["filter"] == [
        {"domain": "binary_sensor", "integration": "bticino_intercom", "device_class": "sound"}
    ]


async def test_auto_open_opens_once_when_the_cloud_drops_during_a_ring(hass, start, phone, doors):
    await start(_auto_open(notify_device=phone.device_id))
    await _ring(hass)
    hass.states.async_set(FRONT, "unavailable")
    await _ring(hass)
    assert _opened(doors) == ["lock.front"]


async def test_auto_open_ignores_a_test_ring(
    hass,
    start,
    phone,
    debug_logging,  # noqa: F811
    mock_setup_entry,
    mock_account,
    ws_rtc_offer,
):
    """With the real integration: its test service, its sensor and its lock."""
    coord = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    sensor = _entity(hass, "binary_sensor", EXTERNAL_UNIT_ID)
    await start(_auto_open(sensor, _entity(hass, "lock", DOORLOCK_ID), notify_device=phone.device_id))

    entrance = {"camera": _entity(hass, "camera", EXTERNAL_UNIT_ID)}
    await hass.services.async_call(DOMAIN, "inject_test_event", entrance, blocking=True)
    await _settle()
    assert hass.states.get(sensor).state == "on"
    mock_account.async_set_module_state.assert_not_awaited()

    await _pass_time(hass, 31)
    assert hass.states.get(sensor).state == "off"
    await coord._handle_websocket_message(ws_rtc_offer)
    await _settle()
    mock_account.async_set_module_state.assert_awaited_once()


# --- Snapshot to a file ---


def test_the_snapshot_is_not_saved_in_a_public_folder():
    inputs = load_yaml(BLUEPRINTS / "doorbell_snapshot_to_service.yaml")["blueprint"]["input"]
    assert inputs["snapshot_path"]["default"].startswith("/media/")


async def test_the_snapshot_is_the_one_of_this_ring(
    hass,
    start,
    tmp_path,
    mock_setup_entry,
    ws_rtc_offer,
    ws_rtc_terminate,
    ws_incoming_call,
    patch_session,  # noqa: F811
):
    """With the real integration: on most intercoms the photo comes after the ring."""
    coord = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    saved = tmp_path / "media" / "doorbell" / "last_ring.jpg"
    hass.config.allowlist_external_dirs = {str(tmp_path / "media")}
    camera = next(e for e in hass.states.async_entity_ids("camera") if e.endswith("_snapshot"))
    events = async_capture_events(hass, "bticino_doorbell_snapshot")
    actions = async_mock_service(hass, "rest_command", "recognize_face")
    await start(
        (
            "doorbell_snapshot_to_service.yaml",
            {
                "call_sensor": _entity(hass, "binary_sensor", EXTERNAL_UNIT_ID),
                "snapshot_camera": camera,
                "snapshot_path": str(saved),
                "additional_actions": [{"action": "rest_command.recognize_face"}],
            },
        )
    )

    async def _push(message, session_id, visitor=None):
        params = {**message["extra_params"], "session_id": session_id, "tag_id": session_id}
        if visitor:
            params["snapshot_url"] = f"https://example.com/{visitor}.jpg"
            patch_session._responses[params["snapshot_url"]] = _FakeResponse(body=visitor.encode())
        await coord._handle_websocket_message({**message, "extra_params": params})
        await _settle()

    for visitor in ("first", "second"):
        await _push(ws_rtc_offer, visitor)
        await _push(ws_incoming_call, visitor, visitor)
        await hass.async_block_till_done()
        assert saved.read_bytes() == visitor.encode()
        await _push(ws_rtc_terminate, visitor)
    assert [event.data["file_path"] for event in events] == [str(saved)] * 2
    assert len(actions) == 2

    # A ring without a photo must not pass the last visitor off as this one
    await _push(ws_rtc_offer, "third")
    await _pass_time(hass, 5)
    await hass.async_block_till_done()
    assert (len(events), len(actions)) == (2, 2)
    await _push(ws_rtc_terminate, "third")

    # Nor must a ring whose photo could not be downloaded
    await _push(ws_rtc_offer, "fourth")
    await _push(ws_incoming_call, "fourth")
    await _pass_time(hass, 5)
    await hass.async_block_till_done()
    assert (len(events), len(actions)) == (2, 2)


# --- Incoming call ---


def _call_event(kind, **data):
    return {"type": kind, "entry_id": "entry", "session_id": "s1", "module_name": "Street", **data}


async def _incoming_call(hass, start, dashboard="lovelace/0", vignette="https://example.com/vig.jpg"):
    inputs = {"notify_service": f"notify.{NOTIFY_SERVICE}", "dashboard_path": dashboard}
    await start(("bticino_incoming_call.yaml", inputs))
    hass.bus.async_fire(EVENT_CALL, _call_event("ring", camera_entity_id="camera.street", vignette_url=vignette))
    await _settle()


@pytest.mark.parametrize(
    ("dashboard", "uri"),
    [
        ("lovelace/0", "/lovelace/0?answer=camera.street"),
        ("/intercom/door?kiosk", "/intercom/door?kiosk&answer=camera.street"),
    ],
)
async def test_answer_opens_the_card_that_answers(hass, start, phone, dashboard, uri):
    await _incoming_call(hass, start, dashboard)
    assert phone.buttons[0] == {"action": "URI", "title": "Answer", "uri": uri}
    hass.bus.async_fire(EVENT_CALL, _call_event("end", reason="rescind"))
    await _settle()
    assert phone.pushes[-1]["message"] == "clear_notification"
    assert phone.pushes[-1]["data"]["tag"] == phone.pushes[0]["data"]["tag"]


async def test_reject_ends_the_call_that_rang(hass, start, phone):
    rejected = async_mock_service(hass, DOMAIN, "reject_call", raise_exception=HomeAssistantError("already over"))
    await _incoming_call(hass, start)
    await phone.tap(phone.buttons[1]["action"])
    assert [call.data for call in rejected] == [{"entry_id": "entry", "session_id": "s1"}]
    assert phone.pushes[-1]["message"] == "clear_notification"


async def test_the_incoming_call_waits_for_its_photo(hass, start, phone):
    await _incoming_call(hass, start, vignette=None)
    assert phone.pushes == []
    hass.bus.async_fire(EVENT_CALL, _call_event("photo", vignette_url="https://example.com/late.jpg"))
    await _settle()
    assert phone.pushes[0]["data"]["image"] == "https://example.com/late.jpg"


async def test_a_call_that_ends_before_its_photo_is_not_notified(hass, start, phone):
    await _incoming_call(hass, start, vignette=None)
    hass.bus.async_fire(EVENT_CALL, _call_event("end", reason="rescind"))
    await _settle()
    assert phone.pushes == []


# --- Missed call ---


async def test_a_missed_call_is_notified_once(hass, start, phone):
    hass.states.async_set("sensor.last_event", "incoming_call")
    inputs = {"event_sensor": "sensor.last_event", "snapshot_camera": "camera.snapshot"}
    await start(("missed_call_log.yaml", {**inputs, "notify_device": phone.device_id}))
    hass.states.async_set("sensor.last_event", "missed_call")
    await _settle()
    assert [push["title"] for push in phone.pushes] == ["Missed Call"]
    assert phone.pushes[0]["data"]["image"] == "/api/camera_proxy/camera.snapshot"


@pytest.mark.parametrize("gone", ["unavailable", "unknown"])
async def test_an_old_missed_call_is_not_notified_after_an_outage(hass, start, phone, gone):
    hass.states.async_set("sensor.last_event", "missed_call")
    inputs = {"event_sensor": "sensor.last_event", "snapshot_camera": "camera.snapshot"}
    await start(("missed_call_log.yaml", {**inputs, "notify_device": phone.device_id}))
    hass.states.async_set("sensor.last_event", gone)
    hass.states.async_set("sensor.last_event", "missed_call")
    await _settle()
    assert phone.pushes == []
