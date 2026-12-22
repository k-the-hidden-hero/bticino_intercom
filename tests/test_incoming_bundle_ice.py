"""ICE follows negotiated transports, independent of media section ordering."""

import pytest

from custom_components.bticino_intercom.camera import BticinoWebRTCCamera

from .test_incoming_sdp import BROWSER_OFFER, DEVICE_OFFER, SESSION


def mapping(source, target, media):
    return BticinoWebRTCCamera._incoming_ice_indexes(source, target, media)


def test_both_directions_use_the_receiving_bundle_tag():
    assert mapping(DEVICE_OFFER, BROWSER_OFFER, {0: 1, 1: 0}) == {0: 0, 1: 0}
    assert mapping(BROWSER_OFFER, DEVICE_OFFER, {0: 1, 1: 0}) == {0: 0, 1: 0}


def test_bundle_tag_is_a_mid_reference_not_always_index_zero():
    target = BROWSER_OFFER.replace("a=group:BUNDLE 0 1", "a=group:BUNDLE 1 0")
    assert mapping(DEVICE_OFFER, target, {0: 1, 1: 0}) == {0: 1, 1: 1}


def test_no_bundle_preserves_independent_media_mapping():
    source = DEVICE_OFFER.replace("a=group:BUNDLE video0 audio1\r\n", "")
    target = BROWSER_OFFER.replace("a=group:BUNDLE 0 1\r\n", "")
    assert mapping(source, target, {0: 1, 1: 0}) == {0: 1, 1: 0}


def test_omitted_bundled_media_keeps_shared_candidates_but_unbundled_media_does_not():
    assert mapping(DEVICE_OFFER, BROWSER_OFFER, {1: 0}) == {0: 0, 1: 0}
    unbundled = DEVICE_OFFER.replace("a=group:BUNDLE video0 audio1\r\n", "")
    assert mapping(unbundled, BROWSER_OFFER, {1: 0}) == {1: 0}


def test_rejected_sections_and_unknown_indexes_cannot_receive_candidates():
    source = DEVICE_OFFER.replace("m=video 9", "m=video 0")
    target = BROWSER_OFFER.replace("m=video 9", "m=video 0")
    assert mapping(source, target, {0: 1, 1: 0, 9: 0}) == {1: 0}
    assert mapping(DEVICE_OFFER, target, {0: 1}) == {}
    assert mapping(SESSION, target, {}) == {}


def test_invalid_group_members_do_not_invent_a_transport():
    source = DEVICE_OFFER.replace("BUNDLE video0 audio1", "BUNDLE missing video0 audio1")
    target = BROWSER_OFFER.replace("BUNDLE 0 1", "BUNDLE 0 missing 1")
    assert mapping(source, target, {0: 1, 1: 0}) == {0: 0, 1: 0}
    empty_group = DEVICE_OFFER.replace("BUNDLE video0 audio1", "BUNDLE ")
    assert mapping(empty_group, target, {0: 1, 1: 0}) == {0: 0, 1: 0}


def test_one_source_transport_cannot_be_split_across_independent_target_transports():
    target = BROWSER_OFFER.replace("a=group:BUNDLE 0 1\r\n", "")
    with pytest.raises(ValueError, match="separate transports"):
        mapping(DEVICE_OFFER, target, {0: 1, 1: 0})
