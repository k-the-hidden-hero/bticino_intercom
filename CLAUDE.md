# CLAUDE.md

Home Assistant custom integration for BTicino Classe 100X/300X, Classe 300 EOS and EasyKit intercoms on the Netatmo cloud (Home + Security app). The cloud protocol lives in [pybticino](https://github.com/k-the-hidden-hero/pybticino), checked out next to this repo at `../pybticino`.

## Where code goes

Protocol knowledge belongs in pybticino: payloads, message parsing, firmware quirks, what an error means. This repo holds the Home Assistant side: entities, the coordinator, storage, the config flow and the lifecycle. Protocol code that still lives here is moving in the steps of k-the-hidden-hero/pybticino#31. Write new protocol work in pybticino, as new API first; the integration switches to it afterwards.

## Commands

- Tests: `.venv/bin/python -m pytest` (about 2.5 minutes for the full suite). The local `.venv` installs pybticino in editable mode from `../pybticino`, so library changes are live in the integration's tests.
- Lint and format: `uvx ruff@0.16.7 check .` and `uvx ruff@0.16.7 format --check .`. CI pins ruff 0.16.7 on purpose (see the comment in `.github/workflows/ci.yaml`); bump it in its own commit together with the reformat it causes.
- HA validation: hassfest and HACS run in CI. Locally: `docker run --rm -v "$PWD":/github/workspace ghcr.io/home-assistant/hassfest`.
- Dev instance: `docker-compose.dev.yml` runs HA stable with the component mounted from this checkout.

`pytest-homeassistant-custom-component` still pins HA 2026.10, so the tests that need 2026.11 APIs skip themselves (`tests/test_webrtc_two_way_audio.py`).

## Architecture

All code is in `custom_components/bticino_intercom/`.

- `__init__.py` sets up the entry: `AuthHandler`, `AsyncAccount`, the push `WebsocketClient` (`/ws/`), the `SignalingClient` for WebRTC (`/appws/`), and the coordinator. It runs its own push reconnect loop with backoff, and registers the services (`reject_call`, and `inject_test_event` when the logger is at debug).
- `coordinator.py` polls every 5 minutes (home status, events; the topology once an hour) and handles pushes: RTC `offer`/`rescind`/`terminate` and the `incoming_call`/`missed_call`/`accepted_call` status pushes. It keeps the calls in progress per unit in `_active_calls`: every push touches only the call it names, and the camera asks it before taking or ending one. It fires `bticino_intercom_call` bus events (`ring`, `snapshot`, `end`) and dispatcher signals. Pushes are handled one at a time, so downloads and refreshes run in tasks.
- `auth.py`: pybticino renews a refused token by itself. Its `AuthError` means that the password was refused too, and becomes `ConfigEntryAuthFailed`, which starts reauth.
- `camera.py`: one WebRTC camera per external unit (`BNEU`), plus Call Home, which sends the same offer to the bridge's own module id and rings the indoor monitor. Offer mode for live view, answer mode for an incoming call's offer. One viewer per camera: a new one replaces the old one, and never a call that was answered. A view that ended on purpose cannot be opened again for 3 seconds, because HA's player retries once by itself and would take the video back.
- Entities: `lock` (`BNDL`), `button` (the entrance in session), call `binary_sensor` and doorbell `event` (`BNEU`), `light` (`BNSL`/`BNVL`), `sensor`, and `select`/`switch`/`number` for `BNC3` settings. Entities carry a `module_id` attribute; the camera and doorbell of one unit share it, and cards pair them on it.
- `history.py` and `media_source.py` keep the call history on disk; `websocket_api.py` serves it to cards as `bticino_intercom/history`.

## Device facts

What the config and the code don't tell you:

- The module subtype comes from `variant`, or from `type` when `variant` is missing (EasyKit, EOS `BNCX`). The 344742 staircase light reports `BNVL`. Use `utils.get_module_subtype`.
- Pushes arrive in copies, so they are deduplicated (#106). Every Subscribe sent on the push socket adds a subscription that lasts until the socket closes, and each one delivers every push again, so the hourly token refresh opens a new connection instead of subscribing again. An RTC push also comes as several pushes, each with its own `tag_id`. The push socket belongs to the account, so pushes are filtered by home (#95).
- Snapshot and vignette URLs expire within minutes, so the history downloads the images as soon as `incoming_call` arrives.
- The bridge has very few peer slots. Every WebRTC session ends with `send_terminate(session_id)` naming its own session; without an id, pybticino terminates the most recent session, which may belong to another camera.
- BNC1 firmware reboots when an offer's SDP grows past about 8 KB, so the offer is trimmed to H264. The filter removes payload types and keeps their numbers, so the device's answer stays valid.
- The device sends Opus as payload type 111, as Chrome does, whatever the SDP says, so live video works in Chrome/Chromium only on a `BNC1`. Its H264 is 96 in its own offer, and has the number of the client's offer in a live view. A Classe 300 EOS also works in the iOS app (#72). Analysis: `docs/firefox-webrtc-investigation.md`.
- A ring is answered with the formats of the device's own offer and nothing else (`pybticino.sdp.answer_with_offered`). After an answer with all of Chrome's formats a `BNC1` (2.03.11) sent video that Chrome counted and could not decode: sound, and no picture. Confirmed with real rings on 2026-12-26. In Chrome 96 is VP8, so the card gives that number to H264 in its offer.
- An offline bridge is missing from `homestatus`, which only names it in `errors` with code 2. pybticino adds it to the modules as not reachable. A `BDIY` loses its cloud connection for a few seconds right when it rings, so locks stay available.
- The offer of an HDL `BPAC` (audio only) has no `BUNDLE`: PCMU/PCMA on one connection, and VP8 with one black frame per second on another (#137). Map ICE candidates on the negotiated answer, never on the browser's proposal, which is always bundled.
- An EOS clock ran seven minutes ahead (#72). Polled events carry the bridge's time and pushes the server's, so the coordinator shifts polled times by the lead it reads in `homestatus`.
- After a restart Google delivers the pushes that it kept in a burst: a `rescind` came 82 ms after its offer. pybticino holds an offer that is older than the connection for a second.
- A `BDIY` cuts an answered call after 60 seconds, and often no push says that a call is over: one answered elsewhere is closed after 5 minutes.
- On some installations no `BNDL` opens the street door (#57). The app's key on the live video sends `lock: false` to the bridge, which opens the door of the unit it has a session with, also a unit that is not in the topology (#128). Without a session the cloud says ok and nothing opens.
- A restart does not end the sessions open on the device, and each one keeps a peer slot. pybticino hands the list over at every change, `__init__.py` stores it, and the next start closes them.
- A call can have no photo. The `snapshot` event and the sensor's `ringing.stored` say so.
- HA 2026.11 native two-way audio: the talk button closes the stream and sends a new offer with the mic track, so closing a session must free its peer slot before the next offer goes out.
- How the device microphone is switched on in live view is unsettled: pybticino `docs/webrtc-audio.md` and `camera.py` disagree (pybticino#31, step 4).
- The device streams to one client at a time. When a client takes the video of a ring (its SDP answer), the cloud sends `rescind` to all the others and the phones stop ringing, even before `unmute` (#72). So during a ring only an offer that can talk (audio `sendrecv`) takes the call. A watch-only offer (`recvonly`, HA's own player) is refused in `camera.py` without telling the device, and everybody gets the photo.
- Answering a call takes two messages: the answer, then one `{"type":"player","value":"unmute"}`, without which the device keeps ringing with its microphone closed. The device drops an `unmute` sent before its own `incoming_call` push, and `unmute` toggles, so a second one mutes the call. A `BNC1` hw 200 can also ack an `unmute` sent before the media flows and still end the ring as missed (#147). `camera.py` sends it once, after both the session's `incoming_call` push and the card's `bticino_intercom/webrtc_connected`, or after `INCOMING_CALL_WAIT_SECONDS` when one is missing: an HDL `BPAC` never sends the push (#137), and HA's own camera dialog never sends the command.
- A `terminate` ends only a call that was taken: a `BNC1` acks it while it rings, and rings on for its 25 seconds, also right after an answer. So a reject answers, sends `unmute` and hangs up (`refuse_call` in pybticino). `refuse_call` has no media behind its answer: that stopped a `BNC1` (2.03.11) on 2026-12-26, three seconds after the tap. A `BNC1` hw 200 ignored an `unmute` without media (#147), and a Classe 300 EOS (4.00.18) also acked `unmute` and rang on until missed (#72); with `video_relay` on, `refuse_call_with_media` connects Opus silence first, though this is not yet proven on hardware.
- EasyKit `BDIY`, Classe 300 EOS `BNCX`, `BNC1` hw 200 (all reported on #72) and HDL `BPAC` (#137): an incoming call's offer arrives only as an FCM push. pybticino's `FcmClient` registers Home Assistant as one more Android phone of the account, without an API key, and hands its offers to the same handler as the push WebSocket. It runs for every bridge, because the type does not tell which ones need it; a bridge that sends both copies is covered by the deduplication. The registration is stored, or every start would add a phone to the account.

## Workflow

- Conventional commits (`fix:`, `feat:`, `chore:`, `test:`, `docs:`, `ci:`). PRs merge with a merge commit.
- Release: bump `manifest.json` (`2.0.5-rc1`) and `pyproject.toml` (`2.0.5rc1`) in a `chore: bump version to X` commit on main, then push a signed `vX` tag. `release.yaml` builds the zip and marks `-rc` tags as prereleases. Replace the generated notes with hand-written ones (`gh release edit --notes-file`). RC tags stay on GitHub.
- When the integration needs a new pybticino release, change the requirement in `manifest.json` (`pybticino==…`) in the same change. It is exact, because the two change together.
