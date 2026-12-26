"""The picture for a call without a photo."""

import io
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from PIL import Image, ImageChops

from custom_components.bticino_intercom.const import DOMAIN, OPT_PLACEHOLDER_COLOR, PLACEHOLDER_COLORS
from custom_components.bticino_intercom.history import EventHistoryStore, _fit_name, draw_placeholder

from .conftest import _setup_integration

LONG_NAME = "Videocamera Cancello Esterno Lato Strada Provinciale Numero Quarantadue"


def _picture(name: str) -> Image.Image:
    return Image.open(io.BytesIO(draw_placeholder(name))).convert("RGB")


@pytest.mark.parametrize("name", ["Gate", "Videocamera Cancello Esterno", LONG_NAME, "\u9580\u53e3", ""])
def test_somebody_is_at_the_door(name: str) -> None:
    picture = _picture(name)
    assert picture.size == (640, 480)
    wall, door, head, body = (picture.getpixel(at) for at in ((40, 240), (220, 240), (320, 224), (320, 330)))
    assert len({wall, door, head, body}) == 4
    assert sum(door) < sum(body) < sum(head)


@pytest.mark.parametrize("name", ["Gate", "Videocamera Cancello Esterno", LONG_NAME])
def test_the_name_is_never_cut_off_at_the_edge(name: str) -> None:
    text, font = _fit_name(name, 580)
    assert font.getlength(text) <= 580
    assert name.startswith(text.removesuffix("..."))
    # What is written changes the picture, but not at its sides
    caption = ImageChops.difference(
        _picture(name).crop((0, 400, 640, 480)), _picture("\u9580").crop((0, 400, 640, 480))
    )
    assert caption.getbbox() is not None
    picture = _picture(name)
    for x in (10, 629):
        assert sum(picture.getpixel((x, 436))) < 200


def test_a_name_that_the_font_cannot_write_is_left_out() -> None:
    """Empty boxes would say less than the colour does."""
    assert _fit_name("\u9580\u53e3", 580) is None
    assert _fit_name(" ", 580) is None


def test_the_picture_does_not_need_the_interface_s_font(tmp_path) -> None:
    """The font belongs to another package, which can move it."""
    with patch.dict("sys.modules", hass_frontend=SimpleNamespace(where=lambda: tmp_path)):
        assert _fit_name("Gate", 580) is not None


def test_each_unit_keeps_its_colour() -> None:
    """Also after a restart."""
    assert draw_placeholder("Front door") == draw_placeholder("Front door")
    assert _picture("Front door").getpixel((40, 40)) != _picture("Gate").getpixel((40, 40))
    assert _picture("Gate").getpixel((40, 40)) == pytest.approx((96, 65, 120), abs=2)


def test_one_colour_for_every_entrance() -> None:
    """The colour the user chose takes the place of each unit's own."""
    corners = set()
    for color in PLACEHOLDER_COLORS:
        pictures = [
            Image.open(io.BytesIO(draw_placeholder(name, color))).convert("RGB") for name in ("Gate", "Front door")
        ]
        assert pictures[0].getpixel((40, 40)) == pictures[1].getpixel((40, 40))
        corners.add(pictures[0].getpixel((40, 40)))
    assert len(corners) == len(PLACEHOLDER_COLORS)
    red, green, blue = Image.open(io.BytesIO(draw_placeholder("Gate", "gray"))).convert("RGB").getpixel((40, 40))
    assert red == green == blue


async def test_the_chosen_colour_reaches_the_camera(hass: HomeAssistant, mock_setup_entry) -> None:
    hass.config_entries.async_update_entry(mock_setup_entry, options={OPT_PLACEHOLDER_COLOR: "red"})
    camera = next(c for c in hass.data["entity_components"]["camera"].entities if c.unique_id.endswith("_call_home"))
    assert await camera.async_camera_image() == draw_placeholder("Call Home", "red")


async def test_the_chosen_colour_reaches_the_history(hass: HomeAssistant, tmp_path) -> None:
    with patch.object(hass.config, "path", side_effect=lambda *parts: str(tmp_path.joinpath(*parts))):
        store = EventHistoryStore(hass, "entry_color", "red")
        await store.async_load()
        await store.async_record_call(
            event_id="call", module_id="unit", module_name="Gate", snapshot_url=None, vignette_url=None
        )
        await store.async_close_call(event_id="call", event_type="terminated")
    assert store.resolve_image_path("call", "snapshot").read_bytes() == draw_placeholder("Gate", "red")


async def test_the_history_is_set_up_with_the_chosen_colour(
    hass: HomeAssistant,
    mock_config_entry,
    mock_auth_handler,
    mock_account,
    mock_websocket_client,
    mock_signaling_client,
    enable_custom_integrations,
) -> None:
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_config_entry, options={OPT_PLACEHOLDER_COLOR: "green"})
    entry = await _setup_integration(
        hass, mock_config_entry, mock_auth_handler, mock_account, mock_websocket_client, mock_signaling_client
    )
    assert hass.data[DOMAIN][entry.entry_id]["coordinator"].history._placeholder_color == "green"
