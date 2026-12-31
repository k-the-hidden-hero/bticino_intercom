"""The blueprint that follows a call, with the integration ringing for real."""

import asyncio
import shutil
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.bticino_intercom.button import BticinoOpenEntranceButton
from custom_components.bticino_intercom.const import DOMAIN

from .conftest import DOORLOCK_ID, EXTERNAL_UNIT_2_ID, EXTERNAL_UNIT_ID
from .test_blueprints import BLUEPRINTS


@pytest.fixture
async def home(hass, mock_setup_entry, mock_account, mock_signaling_client, tmp_path, freezer):
    """Two phones, and an automation from the blueprint."""
    shutil.copytree(BLUEPRINTS, tmp_path / "blueprints" / "automation")
    hass.config.config_dir = str(tmp_path)
    paired = MockConfigEntry(domain="mobile_app")
    paired.add_to_hass(hass)
    phones, pushes = [], {}
    for name in ("Anna's Pixel", "iPhone di Marco"):
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=paired.entry_id, identifiers={("mobile_app", name)}, name=name
        )
        phones.append(device.id)
        pushes[name] = []
    services = {"mobile_app_anna_s_pixel": "Anna's Pixel", "mobile_app_iphone_di_marco": "iPhone di Marco"}
    for service, name in services.items():
        hass.services.async_register("notify", service, lambda call, name=name: pushes[name].append(dict(call.data)))

    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    mock_signaling_client.refuse_call = AsyncMock()
    photo = asyncio.Event()

    async def _download(*_args):
        await photo.wait()
        return "unit/call_snapshot.jpg"

    def entity(domain, module_id):
        return next(s.entity_id for s in hass.states.async_all(domain) if s.attributes.get("module_id") == module_id)

    async def settle():
        for _ in range(120):
            await asyncio.sleep(0)

    async def push(message, module_id=None, session_id=None):
        message = deepcopy(message)
        if module_id:
            message["extra_params"]["data"]["session_description"]["module_id"] = module_id
        if session_id:
            message["extra_params"]["session_id"] = session_id
        await coordinator._handle_websocket_message(message)
        await settle()

    async def later(seconds):
        freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(hass, dt_util.utcnow())
        await settle()

    async def start(**inputs):
        inputs = {"phones": phones, "dashboard": "/lovelace/intercom", "door": button, **inputs}
        config = {"alias": "doorbell", "use_blueprint": {"path": "bticino_follow_the_call.yaml", "input": inputs}}
        assert await async_setup_component(hass, "automation", {"automation": [config]})
        await settle()
        assert [state.state for state in hass.states.async_all("automation")] == ["on"]

    def shown(name="Anna's Pixel"):
        """What the phone shows for each push: its text, with what matters of the rest."""
        texts = []
        for sent in pushes[name]:
            data = sent["data"]
            extras = [key for key in ("image", "alert_once") if data.get(key)]
            texts.append(" ".join(["cleared" if sent["message"] == "clear_notification" else sent["message"], *extras]))
        return texts

    async def tap(title, name="Anna's Pixel", index=-1):
        buttons = {item["title"]: item["action"] for item in pushes[name][index]["data"]["actions"]}
        hass.bus.async_fire("mobile_app_notification_action", {"action": buttons[title]})
        await settle()

    button = next(state.entity_id for state in hass.states.async_all("button"))
    with patch.object(coordinator.history, "_download_image", side_effect=_download):
        yield SimpleNamespace(
            account=mock_account,
            button=button,
            coordinator=coordinator,
            lock=entity("lock", DOORLOCK_ID),
            photo=photo,
            phones=phones,
            push=push,
            pushes=pushes,
            later=later,
            settle=settle,
            shown=shown,
            signaling=mock_signaling_client,
            start=start,
            tap=tap,
        )
        photo.set()
        await settle()


UNKNOWN_UNIT_ID = "00:03:50:aa:bb:cc"
RING = "Somebody is at the door (Citofono Strada)"


async def test_the_photo_joins_the_notification_quietly(home, ws_rtc_offer, ws_incoming_call):
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)
    assert home.shown() == [RING]
    home.photo.set()
    await home.settle()
    assert home.shown() == home.shown("iPhone di Marco") == [RING, f"{RING} image alert_once"]


async def test_a_ring_without_a_photo_still_rings(home, ws_rtc_offer):
    await home.start()
    await home.push(ws_rtc_offer)
    await home.later(25)
    assert home.shown() == [RING]


async def test_somebody_answers_on_another_device(home, ws_rtc_offer, ws_rtc_rescind, ws_accepted_call):
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_rtc_rescind)
    await home.push(ws_accepted_call)
    await home.later(10)
    assert home.shown() == [RING, "Somebody answered the door (Citofono Strada) alert_once"]
    assert "actions" not in home.pushes["Anna's Pixel"][-1]["data"]


async def test_somebody_answers_without_a_rescind(home, ws_rtc_offer, ws_accepted_call):
    """From Home Assistant, or on a bridge that only says that the call was accepted."""
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_accepted_call)
    await home.later(3)
    assert home.shown() == [RING, "Somebody answered the door (Citofono Strada) alert_once"]


@pytest.mark.parametrize("pushes", [["ws_missed_call"], ["ws_rtc_terminate", "ws_missed_call"]])
async def test_nobody_answers(home, ws_rtc_offer, request, pushes):
    """The cloud reports the end and the missed call in either order."""
    await home.start()
    await home.push(ws_rtc_offer)
    for push in pushes:
        await home.push(request.getfixturevalue(push))
    await home.later(5)
    assert home.shown() == [RING, "You missed a call at the door (Citofono Strada) alert_once"]


async def test_a_ring_rejected_in_the_official_app_goes_away(home, ws_rtc_offer, ws_rtc_terminate):
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_rtc_terminate)
    await home.later(4)
    assert home.shown() == [RING, "cleared"]


async def test_reject_stops_the_ring_and_clears_every_phone(
    home, ws_rtc_offer, ws_incoming_call, ws_rtc_rescind, ws_accepted_call, ws_missed_call
):
    """The cloud reports a rejected call as accepted and as missed: nothing of that is shown."""
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)
    home.photo.set()
    await home.settle()
    before = len(home.pushes["iPhone di Marco"])
    await home.tap("Reject")
    for push in (ws_rtc_rescind, ws_accepted_call, ws_missed_call):
        await home.push(push)
    await home.later(10)
    home.signaling.refuse_call.assert_awaited_once()
    assert {text.split()[0] for text in home.shown("iPhone di Marco")[before:]} == {"cleared"}


async def test_reject_refuses_the_call_of_its_own_notification(home, ws_rtc_offer):
    """Two entrances ring together, and the first one is rejected."""
    await home.start()
    await home.push(ws_rtc_offer, session_id="first")
    await home.push(ws_rtc_offer, EXTERNAL_UNIT_2_ID, "second")
    front, back = (sent["data"]["tag"] for sent in home.pushes["Anna's Pixel"])
    assert front != back
    await home.tap("Reject", index=0)
    await home.later(10)
    assert [call.args[0] for call in home.signaling.refuse_call.await_args_list] == ["first"]
    assert {sent["data"]["tag"] for sent in home.pushes["Anna's Pixel"][2:]} == {front}


async def test_a_tap_while_the_photo_is_on_its_way_counts(hass, home, ws_rtc_offer, ws_incoming_call, ws_missed_call):
    """The visitor's photo comes a few seconds after the ring, just when people tap."""
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)
    slow = asyncio.Event()

    async def _slow_phone(call):
        if call.data["message"] != "clear_notification":
            await slow.wait()
        home.pushes["Anna's Pixel"].append(dict(call.data))

    hass.services.async_register("notify", "mobile_app_anna_s_pixel", _slow_phone)
    home.photo.set()
    await home.settle()
    await home.later(1)
    await home.tap("Open")
    home.account.async_open_entrance.assert_awaited_once()
    slow.set()
    await home.settle()
    assert home.shown()[-1].startswith("cleared")
    await home.push(ws_missed_call)
    await home.later(10)
    assert home.shown()[-1].startswith("cleared")  # not missed: somebody opened
    assert home.shown("iPhone di Marco")[-1].startswith("cleared")


@pytest.mark.parametrize("module_id", [EXTERNAL_UNIT_ID, EXTERNAL_UNIT_2_ID])
async def test_open_uses_the_entrance_that_rings(home, ws_rtc_offer, ws_missed_call, module_id):
    await home.start()
    await home.push(ws_rtc_offer, module_id)
    await home.tap("Open")
    home.account.async_open_entrance.assert_awaited_once()
    home.account.async_set_module_state.assert_not_awaited()
    await home.push(ws_missed_call)
    await home.later(10)
    assert home.shown()[1:] == home.shown("iPhone di Marco")[1:] == ["cleared"]  # not missed: somebody opened


@pytest.mark.parametrize(
    ("then", "text"),
    [
        ("ws_rtc_rescind", "Somebody answered the door alert_once"),
        ("ws_accepted_call", "Somebody answered the door alert_once"),
        ("ws_missed_call", "You missed a call at the door alert_once"),
        ("ws_rtc_terminate", "cleared"),
    ],
)
async def test_an_entrance_that_is_not_among_the_devices(home, ws_rtc_offer, request, then, text):
    """It has no sensor, no camera and no name, but it rings and its door opens."""
    await home.start()
    await home.push(ws_rtc_offer, UNKNOWN_UNIT_ID)
    await home.push(request.getfixturevalue(then))
    await home.later(4)
    assert home.shown() == ["Somebody is at the door", text]


async def test_the_buttons_of_an_entrance_that_is_not_among_the_devices(home, ws_rtc_offer):
    await home.start()
    await home.push(ws_rtc_offer, UNKNOWN_UNIT_ID)
    assert [button["title"] for button in home.pushes["Anna's Pixel"][0]["data"]["actions"]] == ["Open", "Reject"]
    await home.tap("Open", index=0)
    home.account.async_open_entrance.assert_awaited_once()
    await home.tap("Reject", index=0)
    await home.later(10)
    home.signaling.refuse_call.assert_awaited_once()


async def test_two_phones_open_the_door_once(home, ws_rtc_offer):
    await home.start()
    await home.push(ws_rtc_offer)
    await home.tap("Open", index=0)
    await home.later(5)
    await home.tap("Open", "iPhone di Marco", index=0)
    home.account.async_open_entrance.assert_awaited_once()


async def test_a_door_that_stays_shut_says_so_and_can_be_tried_again(home, ws_rtc_offer):
    await home.start()
    home.account.async_open_entrance.side_effect = HomeAssistantError("offline")
    await home.push(ws_rtc_offer)
    await home.tap("Open")
    assert home.shown()[-1] == "The door did not open"
    home.account.async_open_entrance.side_effect = None
    await home.tap("Try again")
    assert home.account.async_open_entrance.await_count == 2
    assert home.shown()[-1] == "cleared"


async def test_the_entrance_button_says_so_when_the_call_is_over(home, ws_rtc_offer, ws_rtc_terminate):
    """Home Assistant skips an unavailable button without an error."""
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_rtc_terminate)
    await home.tap("Open", index=0)
    home.account.async_open_entrance.assert_not_awaited()
    assert home.shown()[-1] == "The door did not open"


async def test_a_lock_opens_too(home, ws_rtc_offer):
    await home.start(door=home.lock)
    await home.push(ws_rtc_offer)
    await home.tap("Open")
    home.account.async_set_module_state.assert_awaited_once()
    home.account.async_open_entrance.assert_not_awaited()
    assert home.shown()[-1] == "cleared"


async def test_an_old_notification_opens_nothing(home, ws_rtc_offer):
    await home.start(door=home.lock)
    await home.push(ws_rtc_offer)
    await home.later(600)
    await home.tap("Open", index=0)
    home.account.async_set_module_state.assert_not_awaited()


async def test_only_the_buttons_that_can_work(home, ws_rtc_offer):
    await home.start(door="", dashboard="", loud=False)
    await home.push(ws_rtc_offer)
    data = home.pushes["Anna's Pixel"][0]["data"]
    assert [button["title"] for button in data["actions"]] == ["Reject"]
    assert data["channel"] == "bticino_call_vibrate"


async def test_answer_opens_the_card_at_the_entrance_that_rings(home, ws_rtc_offer):
    await home.start()
    await home.push(ws_rtc_offer)
    data = home.pushes["Anna's Pixel"][0]["data"]
    answer = data["actions"][0]
    assert answer["action"] == "URI"
    assert answer["uri"].startswith("/lovelace/intercom?answer=camera.")
    assert data["channel"] == "alarm_stream"


async def test_two_entrances_have_a_notification_each(home, ws_rtc_offer, ws_rtc_rescind):
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_rtc_offer, EXTERNAL_UNIT_2_ID, "the-other-call")
    front, back = (sent["data"]["tag"] for sent in home.pushes["Anna's Pixel"])
    assert front != back
    await home.push(ws_rtc_rescind)
    last = home.pushes["Anna's Pixel"][-1]
    assert last["data"]["tag"] == front
    assert last["message"].startswith("Somebody answered")


async def test_ringing_again_starts_over(home, ws_rtc_offer):
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_rtc_offer, session_id="again")
    await home.later(3)
    assert sorted(home.shown()) == [RING, RING, "cleared"]
    assert _on_screen(home) == [RING]


async def test_taps_on_other_notifications_do_nothing(hass, home, ws_rtc_offer):
    await home.start()
    await home.push(ws_rtc_offer)
    hass.bus.async_fire("mobile_app_notification_action", {"action": "SOMETHING_ELSE"})
    hass.bus.async_fire("mobile_app_notification_action", {})
    await home.settle()
    assert home.shown() == [RING]


@pytest.mark.parametrize(("session", "text"), [("mine", "You missed a call at the door"), ("another", "cleared")])
async def test_only_its_own_missed_call_counts(home, ws_rtc_offer, ws_rtc_terminate, ws_missed_call, session, text):
    """Two calls can end together, and only one of them was missed."""
    await home.start()
    await home.push(ws_rtc_offer, session_id="mine")
    await home.push(ws_rtc_terminate, session_id="mine")
    await home.push(ws_missed_call, session_id=session)
    await home.later(4)
    assert home.shown()[-1].startswith(text)


@pytest.mark.parametrize(("session", "text"), [("mine", "Somebody answered the door"), ("another", "Somebody is at")])
async def test_only_its_own_answer_counts(home, ws_rtc_offer, ws_accepted_call, session, text):
    """An entrance that is not among the devices has only this event to tell it."""
    await home.start()
    await home.push(ws_rtc_offer, UNKNOWN_UNIT_ID, "mine")
    await home.push(ws_accepted_call, session_id=session)
    await home.later(4)
    assert home.shown()[-1].startswith(text)


@pytest.mark.parametrize("module_id", [EXTERNAL_UNIT_2_ID, UNKNOWN_UNIT_ID])
async def test_an_old_notification_does_not_open_another_entrance(home, ws_rtc_offer, ws_rtc_terminate, module_id):
    """The button opens whoever rings now, and the tap was meant for the one before."""
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_rtc_terminate)
    await home.later(20)
    await home.push(ws_rtc_offer, module_id, "another")
    await home.tap("Open", index=0)
    home.account.async_open_entrance.assert_not_awaited()
    assert home.shown()[-1] == "The door did not open"
    await home.tap("Open", index=-2)  # the notification of the entrance that rings
    home.account.async_open_entrance.assert_awaited_once()


async def test_a_ring_that_names_no_entrance_can_be_opened(home, ws_rtc_offer):
    """With several entrances an offer without a unit counts under the bridge."""
    await home.start()
    offer = deepcopy(ws_rtc_offer)
    del offer["extra_params"]["data"]["session_description"]["module_id"]
    await home.push(offer)
    await home.tap("Open")
    home.account.async_open_entrance.assert_awaited_once()


def _slow(hass, home) -> asyncio.Event:
    """Make the first phone take its time for whatever is not a clear."""
    arrived = asyncio.Event()

    async def _slow_phone(call):
        if call.data["message"] != "clear_notification":
            await arrived.wait()
        home.pushes["Anna's Pixel"].append(dict(call.data))

    hass.services.async_register("notify", "mobile_app_anna_s_pixel", _slow_phone)
    return arrived


def _on_screen(home, name="Anna's Pixel") -> list[str]:
    """What is left on the phone: a push replaces the one with the same tag."""
    screen = {}
    for sent in home.pushes[name]:
        screen.pop(sent["data"]["tag"], None)
        if sent["message"] != "clear_notification":
            screen[sent["data"]["tag"]] = sent["message"]
    return list(screen.values())


@pytest.mark.parametrize("ends", [["ws_rtc_terminate"], ["ws_rtc_terminate", "ws_missed_call"]])
async def test_a_call_that_is_over_leaves_the_next_ring_alone(home, ws_rtc_offer, request, ends):
    """Whoever gets no answer rings again at once, at the same entrance."""
    await home.start()
    await home.push(ws_rtc_offer, session_id="first")
    await home.push(request.getfixturevalue(ends[0]), session_id="first")
    await home.push(ws_rtc_offer, session_id="second")
    for end in ends[1:]:
        await home.push(request.getfixturevalue(end), session_id="first")
    await home.later(5)
    assert RING in _on_screen(home)
    assert len(_on_screen(home)) == len(ends)  # with the missed call, when there was one


@pytest.mark.parametrize("module_id", [EXTERNAL_UNIT_2_ID, UNKNOWN_UNIT_ID])
async def test_another_ring_while_the_photo_is_on_its_way(hass, home, ws_rtc_offer, ws_incoming_call, module_id):
    """The first entrance still rings."""
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)
    arrived = _slow(hass, home)
    home.photo.set()
    await home.settle()
    await home.later(1)
    await home.push(ws_rtc_offer, module_id, "another")
    arrived.set()
    await home.settle()
    await home.later(1)
    assert RING in _on_screen(home)
    assert len(_on_screen(home)) == len(_on_screen(home, "iPhone di Marco")) == 2


async def test_the_call_ends_while_the_photo_is_on_its_way(hass, home, ws_rtc_offer, ws_incoming_call, ws_rtc_rescind):
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)
    arrived = _slow(hass, home)
    home.photo.set()
    await home.settle()
    await home.push(ws_rtc_rescind)
    arrived.set()
    await home.later(3)
    assert _on_screen(home) == _on_screen(home, "iPhone di Marco") == ["Somebody answered the door (Citofono Strada)"]


async def test_the_photo_comes_while_the_ring_is_on_its_way(hass, home, ws_rtc_offer, ws_incoming_call):
    await home.start()
    arrived = _slow(hass, home)
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)
    home.photo.set()
    await home.settle()
    arrived.set()
    await home.settle()
    await home.later(1)
    assert home.shown() == home.shown("iPhone di Marco") == [RING, f"{RING} image alert_once"]


async def test_an_old_notification_does_not_open_for_a_later_call(home, ws_rtc_offer, ws_rtc_terminate):
    """With one external unit an inner door rings as that unit too (#128)."""
    await home.start()
    await home.push(ws_rtc_offer, session_id="gate")
    await home.push(ws_rtc_terminate, session_id="gate")
    await home.later(20)
    await home.push(ws_rtc_offer, session_id="inner door")
    await home.tap("Open", index=0)
    home.account.async_open_entrance.assert_not_awaited()
    await home.tap("Open", index=-2)
    home.account.async_open_entrance.assert_awaited_once()


async def test_the_next_door_opens_a_moment_after_the_first(home, ws_rtc_offer, ws_rtc_terminate):
    """A visitor is at the inner door seconds after the gate."""
    await home.start()
    await home.push(ws_rtc_offer, session_id="gate")
    await home.tap("Open")
    await home.push(ws_rtc_terminate, session_id="gate")
    await home.later(8)
    await home.push(ws_rtc_offer, session_id="inner door")
    await home.tap("Open")
    assert home.account.async_open_entrance.await_count == 2


async def test_a_call_without_a_session(home, ws_incoming_call, ws_missed_call):
    """A bridge that sends no offer may not say which call it is about."""
    await home.start()
    ring, missed = deepcopy(ws_incoming_call), deepcopy(ws_missed_call)
    for message in (ring, missed):
        message["extra_params"].pop("session_id", None)
    with patch.object(home.coordinator, "_resolve_calling_module", return_value=EXTERNAL_UNIT_ID):
        await home.push(ring)
    await home.later(5)
    assert _on_screen(home) == [RING]
    await home.tap("Open")
    home.account.async_open_entrance.assert_awaited_once()
    assert _on_screen(home) == []


@pytest.mark.parametrize(
    ("module_id", "then", "text"),
    [
        (EXTERNAL_UNIT_ID, "ws_missed_call", "You missed a call at the door"),
        (EXTERNAL_UNIT_ID, "ws_accepted_call", "Somebody answered the door"),
        (UNKNOWN_UNIT_ID, "ws_missed_call", "You missed a call at the door"),
        (UNKNOWN_UNIT_ID, "ws_accepted_call", "Somebody answered the door"),
    ],
)
async def test_a_status_that_does_not_name_its_call(home, ws_rtc_offer, request, module_id, then, text):
    """With one call open there is no doubt which one it is about."""
    await home.start()
    await home.push(ws_rtc_offer, module_id)
    status = deepcopy(request.getfixturevalue(then))
    status["extra_params"].pop("session_id", None)
    await home.push(status)
    await home.later(4)
    assert home.shown()[-1].startswith(text)


async def test_an_old_notification_without_the_help_of_the_button(hass, home, ws_rtc_offer, ws_rtc_terminate):
    """The button of 2.0.5 does not say which call it is for, but the call sensor does."""
    await home.start()
    await home.push(ws_rtc_offer, session_id="gate")
    await home.push(ws_rtc_terminate, session_id="gate")
    await home.later(20)
    with patch.object(BticinoOpenEntranceButton, "extra_state_attributes", None):
        await home.push(ws_rtc_offer, session_id="inner door")
        assert "calling_session_id" not in hass.states.get(home.button).attributes
        await home.tap("Open", index=0)
        home.account.async_open_entrance.assert_not_awaited()
        assert home.shown()[-1] == "The door did not open"
        await home.tap("Open", index=-2)
        home.account.async_open_entrance.assert_awaited_once()


async def test_an_old_lock_notification_cannot_be_retried_open(home, ws_rtc_offer):
    """An expired notification offers no Retry button, and a Retry keeps the original 5-minute window."""
    await home.start(door=home.lock)
    home.account.async_set_module_state.side_effect = HomeAssistantError("offline")
    await home.push(ws_rtc_offer)
    await home.later(250)
    await home.tap("Open", index=0)
    assert home.shown()[-1] == "The door did not open"
    home.account.async_set_module_state.side_effect = None
    await home.later(100)  # 350s since the ring: past the 5-minute window
    await home.tap("Try again")
    assert home.account.async_set_module_state.await_count == 1
    assert "actions" not in home.pushes["Anna's Pixel"][-1]["data"]


async def test_two_phones_retrying_a_lock_open_it_once(home, ws_rtc_offer):
    await home.start(door=home.lock)
    home.account.async_set_module_state.side_effect = HomeAssistantError("offline")
    await home.push(ws_rtc_offer)
    await home.tap("Open")
    assert home.shown()[-1] == "The door did not open"
    home.account.async_set_module_state.side_effect = None
    await home.tap("Try again", "Anna's Pixel")
    await home.later(2)
    await home.tap("Try again", "iPhone di Marco", index=-2)
    assert home.account.async_set_module_state.await_count == 2


async def test_a_stale_sessionless_notification_does_not_open_a_later_call(
    home, ws_incoming_call, ws_rtc_offer, ws_rtc_terminate
):
    await home.start()
    ring = deepcopy(ws_incoming_call)
    ring["extra_params"].pop("session_id", None)
    with patch.object(home.coordinator, "_resolve_calling_module", return_value=EXTERNAL_UNIT_ID):
        await home.push(ring)
    await home.push(ws_rtc_terminate)
    await home.later(10)
    await home.push(ws_rtc_offer, EXTERNAL_UNIT_2_ID, "later-call")
    await home.tap("Open", index=0)
    home.account.async_open_entrance.assert_not_awaited()


async def test_on_205_an_old_notification_does_not_open_during_live_view_or_sensorless_call(
    hass, home, ws_rtc_offer, ws_rtc_terminate
):
    """Without calling_session_id, fail closed when no call sensor confirms the session."""
    await home.start()
    await home.push(ws_rtc_offer, session_id="gate")
    await home.push(ws_rtc_terminate, session_id="gate")
    await home.later(20)
    with patch.object(BticinoOpenEntranceButton, "extra_state_attributes", None):
        home.coordinator.async_set_live_view(EXTERNAL_UNIT_2_ID, True)
        await home.settle()
        assert "calling_session_id" not in hass.states.get(home.button).attributes
        await home.tap("Open", index=0)
        home.account.async_open_entrance.assert_not_awaited()
        home.coordinator.async_set_live_view(EXTERNAL_UNIT_2_ID, False)
        await home.push(ws_rtc_offer, UNKNOWN_UNIT_ID, "inner-door")
        await home.tap("Open", index=0)
        home.account.async_open_entrance.assert_not_awaited()


async def test_a_sessionless_call_gets_its_photo_and_times_out_as_missed(home, ws_incoming_call):
    """Events for a call without a session carry session_id=None, not an empty string."""
    await home.start()
    ring = deepcopy(ws_incoming_call)
    ring["extra_params"].pop("session_id", None)
    with patch.object(home.coordinator, "_resolve_calling_module", return_value=EXTERNAL_UNIT_ID):
        await home.push(ring)
    home.photo.set()
    await home.settle()
    assert home.shown() == [RING, f"{RING} image alert_once"]
    await home.later(31)
    assert home.shown()[-1] == "You missed a call at the door (Citofono Strada) image alert_once"


async def test_answering_before_the_photo_arrives_still_shows_answered(home, ws_rtc_offer, ws_incoming_call):
    """A photo arriving during the 2-second sensor-off window must not turn answered into cleared."""
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)
    home.coordinator.mark_call_answered(ws_rtc_offer["extra_params"]["session_id"])
    await home.settle()
    await home.later(1)
    home.photo.set()
    await home.settle()
    await home.later(3)
    assert _on_screen(home) == ["Somebody answered the door (Citofono Strada)"]


async def test_notification_fields_for_android_and_ios_lifecycle(
    home, ws_rtc_offer, ws_incoming_call, ws_rtc_terminate
):
    """Ringing auto-expires on Android, quiet updates mute iOS sound, and every clear is high priority and minimal."""
    await home.start()
    await home.push(ws_rtc_offer)
    await home.push(ws_incoming_call)
    ring_data = home.pushes["Anna's Pixel"][0]["data"]
    assert ring_data["timeout"] == 120
    home.photo.set()
    await home.settle()
    photo_data = home.pushes["Anna's Pixel"][1]["data"]
    assert photo_data["push"] == {"interruption-level": "passive", "sound": "none"}

    # Clear after terminate (over)
    await home.push(ws_rtc_terminate)
    await home.later(4)
    over_clear = home.pushes["Anna's Pixel"][-1]
    assert over_clear == {
        "message": "clear_notification",
        "data": {"tag": ring_data["tag"], "ttl": 0, "priority": "high"},
    }

    # Clear on Reject
    await home.push(ws_rtc_offer, session_id="second")
    tag_second = home.pushes["Anna's Pixel"][-1]["data"]["tag"]
    await home.tap("Reject")
    reject_clear = home.pushes["Anna's Pixel"][-1]
    assert reject_clear == {
        "message": "clear_notification",
        "data": {"tag": tag_second, "ttl": 0, "priority": "high"},
    }

    # Clear on Open
    await home.push(ws_rtc_offer, session_id="third")
    tag_third = home.pushes["Anna's Pixel"][-1]["data"]["tag"]
    await home.tap("Open")
    open_clear = home.pushes["Anna's Pixel"][-1]
    assert open_clear == {
        "message": "clear_notification",
        "data": {"tag": tag_third, "ttl": 0, "priority": "high"},
    }
