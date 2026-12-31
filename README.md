# BTicino Classe 100X/300X Integration for Home Assistant

[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/k-the-hidden-hero/bticino_intercom)](https://github.com/k-the-hidden-hero/bticino_intercom/releases/latest)
[![CI](https://github.com/k-the-hidden-hero/bticino_intercom/actions/workflows/ci.yaml/badge.svg)](https://github.com/k-the-hidden-hero/bticino_intercom/actions/workflows/ci.yaml)
[![GitHub Issues](https://img.shields.io/github/issues/k-the-hidden-hero/bticino_intercom)](https://github.com/k-the-hidden-hero/bticino_intercom/issues)
[![License](https://img.shields.io/github/license/k-the-hidden-hero/bticino_intercom)](LICENSE)

A Home Assistant custom integration for **BTicino Classe 100X, 300X and 300 EOS** video intercom systems, and for **BTicino/Legrand EasyKit** WiFi kits. Monitor calls, control door locks, manage staircase lights, stream live video, and talk back — all from your Home Assistant dashboard.

Communicates with the BTicino/Netatmo cloud API via the [pybticino](https://github.com/k-the-hidden-hero/pybticino) library. Uses a persistent WebSocket connection for real-time call notifications and periodic polling for state synchronization.

> [!IMPORTANT]
> This integration works **only with Netatmo cloud-connected devices** (the ones managed via the **Home + Security** app).
>
> - Android: [Home + Security on Google Play](https://play.google.com/store/apps/details?id=com.netatmo.camera)
> - iOS: [Home + Security on App Store](https://apps.apple.com/us/app/home-security/id951725393)
>
> If your device uses the old "BTicino Door Entry" app, it is not compatible. BTicino has announced migration to the Netatmo platform — check with BTicino support for your device's status.
>
> EasyKit WiFi kits (e.g. 310913, 360910) are supported since v2.0.4. Some models send the
> video of a ring only to phones: EasyKit (`BDIY`), Classe 300 EOS (`BNCX`), some
> Classe 100X (`BNC1`, hardware 200) and HDL (`BPAC`). Since v2.0.5 Home Assistant registers
> as one more phone of your Netatmo account, so it can answer on these too. If yours does
> not, [#72](https://github.com/k-the-hidden-hero/bticino_intercom/issues/72) is the place to tell us.

---

## Features

### Highlights

- **WebRTC live video streaming** — On-demand live view from your intercom cameras, directly in the Home Assistant dashboard. Uses native WebRTC via the Netatmo cloud (no go2rtc or RTSP needed).
- **Doorbell event entity** — Modern `EventDeviceClass.DOORBELL` entity for doorbell ring detection, alongside the existing binary sensor for backwards compatibility.
- **Real-time snapshots** — Snapshot and vignette images from incoming call push events, available instantly when someone rings.
- **Multi-camera support** — One camera entity per external unit (BNEU module). Homes with multiple entrance cameras can view each independently.
- **Call history** — Incoming call snapshots and vignettes are saved locally as soon as the doorbell rings. Images remain viewable indefinitely, even after the cloud URLs expire. Browsable from the HA Media Browser. Configurable retention (default: 30 days, 500 events).
- **Per-module call tracking** — Call sessions tracked per module with retransmission deduplication, ensuring reliable event processing.
- **Two-way audio** — Hear the visitor and talk back via WebRTC. On Home Assistant 2026.11 and later the camera's own view has a talk button (see [Native two-way audio](#native-two-way-audio-home-assistant-202611)); on older versions it needs the [bticino_ha_extras](https://github.com/k-the-hidden-hero/bticino_ha_extras) custom card.

### Entities

| Entity type | What it does |
|---|---|
| **Camera** | WebRTC live video streaming and event snapshots. One entity per external unit. |
| **Event** | Doorbell ring detection (`EventDeviceClass.DOORBELL`). Fires on incoming calls. |
| **Lock** | Control door locks (BNDL modules). Open/close with optimistic state and automatic relock timer. |
| **Button — Open calling entrance** | Opens the door of the external unit that rings, is in a call or shows its live view in Home Assistant, like the key on the live video of the app. It is unavailable the rest of the time, when the intercom would open nothing, and while two units are in session, because the wrong door could open. Its `calling_session_id` attribute says which call it is for. For the installations where no **Lock** opens the street door. |
| **Binary Sensor** | On while an external unit (BNEU) rings: until somebody answers or rejects the call, 30 seconds at most. |
| **Sensor — Last Event** | What happened in the last call (incoming, accepted, missed, answered elsewhere, terminated), with timestamp and snapshot URLs. |
| **Sensor — Last Call Timestamp** | Timestamp sensor for the most recent completed call. |
| **Sensor — Calls** | Calls among the last 20 events the cloud returns, with `answered` and `missed` attributes. It is a moving window, not a running total: it goes down as old calls drop out. To act on a ring, use the doorbell **Event** entity, which fires once per ring. |
| **Sensor — Bridge Diagnostics** | Last boot, WiFi strength, WebSocket status, local IP. |
| **Light** | Staircase lights (BNSL modules, or BNVL on the 344742). On/off control. |
| **Select — Do Not Disturb** | Classe 300X (BNC3) only. Ringtone mode, as in the Home + Security app: ringtone on, temporarily muted, always muted. |
| **Number — Do Not Disturb Duration** | Classe 300X (BNC3) only. How many minutes "temporarily muted" lasts (default 60). |
| **Switch / Number — Professional Studio** | Classe 300X (BNC3) only, when Professional Studio is configured on the device. |

Entities also carry a `module_id` attribute. The camera and the doorbell of the same external unit share it, so a card can tell which camera belongs to which doorbell when there are several entrances.

### Real-time events

The integration fires these events on the Home Assistant bus, for automations:

- `bticino_intercom_incoming_call`: someone rang the doorbell
- `bticino_intercom_answered_elsewhere`: the call was answered on another device
- `bticino_intercom_accepted_call`: somebody answered. It carries the call's `session_id`
- `bticino_intercom_missed_call`: nobody answered. It carries the call's `session_id`
- `bticino_intercom_terminated`: the call ended
- `bticino_intercom_call`: the steps of a call, in `type`. All of them carry the call's `session_id`
  - `ring`: somebody rings. It comes once per call, with the camera entity, usually before the visitor's photo
  - `snapshot`: the visitor's photo is there, in `snapshot_url` and `vignette_url`. `stored` says whether the cameras show it too. A ring without a photo has this step as well, with no address and `stored: false`, so whoever waits for the photo can stop
  - `end`: the call is over, for the `reason` given: `rescind` (answered on another device), `terminate`, `rejected`, `missed`, `timeout` or `new_call`

While somebody rings, the call binary sensor has the same details in its `ringing` attribute: `session_id`, `snapshot_url`, `vignette_url` and `stored`.

The `bticino_intercom.reject_call` action rejects the ring for everybody, and fails when the request cannot be sent. An intercom ignores a plain refusal, so the integration takes the call and hangs up: the phones stop ringing at once, and the action lasts about three seconds. The call history says `rejected`. A call that somebody has already answered, or is answering in Home Assistant, goes on. When the video of the ring has not reached Home Assistant there is nothing to end from here: only Home Assistant stops ringing. Some intercoms (reported on a Classe 300 EOS, and on a Classe 100X with hardware 200) ignore a reject that has no audio connection behind it and keep ringing; with the experimental video relay option on, Home Assistant connects a moment of silent audio first. So far, this has only been tested against a simulated intercom.

### While the doorbell rings

The intercom sends its video to one client at a time, and as soon as one takes it the cloud stops the ringing on all the others. So while it rings:

- Everybody gets the visitor's photo, on the doorbell sensor, in the events and on the camera.
- The video goes to whoever answers. With the [BTicino card](https://github.com/k-the-hidden-hero/bticino_ha_extras) that is the answer button.
- A camera that is only opened to look, on a dashboard or in its own dialog, shows the photo and leaves the phones ringing. When the call has no photo, it shows a drawn visitor, with the entrance's name and a colour that each entrance keeps. The integration's options have one colour for all, if you prefer it.
- When the call was answered on one screen, the other screens say so.

![The drawn visitor of three entrances, for a call without a photo](https://raw.githubusercontent.com/k-the-hidden-hero/bticino_intercom/main/docs/images/visitor-at-the-door.png)

### Automation Blueprints

Ready-to-use blueprints for common intercom automations. Click a button to import directly into your Home Assistant:

| Blueprint | Description | Import |
|---|---|---|
| **Incoming Call Notification** | Rings the phone like a call, with "Answer" (opens your dashboard, where the [BTicino card](https://github.com/k-the-hidden-hero/bticino_ha_extras) answers) and "Reject" | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fk-the-hidden-hero%2Fbticino_intercom%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fbticino_incoming_call.yaml) |
| **Notification that Follows the Call** | One notification on all your phones, from the ring to the end: it gets the photo, turns into "answered" or "missed call", and goes away after a reject. "Open" can use the **Open calling entrance** button, for the doors that have no lock of their own | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fk-the-hidden-hero%2Fbticino_intercom%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fbticino_follow_the_call.yaml) |
| **Actionable Doorbell Notification** | Snapshot preview + up to 3 unlock buttons. Rings even on silent (alarm stream). | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fk-the-hidden-hero%2Fbticino_intercom%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fdoorbell_actionable_notification.yaml) |
| **Doorbell Notification** | Mobile notification with snapshot and "Open Door" / "Dismiss" buttons | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fk-the-hidden-hero%2Fbticino_intercom%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fdoorbell_notification.yaml) |
| **Auto-Open on Schedule** | Automatically open the door during a time window (e.g., for deliveries). Test rings don't open it | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fk-the-hidden-hero%2Fbticino_intercom%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fdoorbell_auto_open.yaml) |
| **Snapshot to Service** | Save snapshot to file (`/media/doorbell/` by default) and fire an event for face recognition or logging | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fk-the-hidden-hero%2Fbticino_intercom%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fdoorbell_snapshot_to_service.yaml) |
| **Missed Call Log** | Get notified when a doorbell call goes unanswered | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fk-the-hidden-hero%2Fbticino_intercom%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fmissed_call_log.yaml) |

All blueprints are in the [`blueprints/automation/`](blueprints/automation/) folder. You can also install them manually by copying the YAML file to your `config/blueprints/automation/bticino_intercom/` directory. They need version 2.0.5 or newer of the integration.

Home Assistant keeps its own copy of an imported blueprint. After an update of the integration, open **Settings > Automations & Scenes > Blueprints** and choose **Re-import blueprint** from the blueprint's menu.

> [!WARNING]
> Don't save doorbell snapshots under `/config/www`: Home Assistant serves that folder without a login.

### Companion: bticino_ha_extras

For the full experience, check out [bticino_ha_extras](https://github.com/k-the-hidden-hero/bticino_ha_extras) — a companion repository with:

- **Custom Lovelace card** for WebRTC video with audio support (unmuted playback + microphone talk-back)
- Additional automation blueprints

> [!NOTE]
> Before Home Assistant 2026.11 the built-in camera player has no way to talk back, so the custom card from `bticino_ha_extras` is required to hear the visitor and talk back through the intercom. From 2026.11 the built-in player can do it too: see below.

### Native two-way audio (Home Assistant 2026.11)

Home Assistant 2026.11 added two-way audio to its own camera player, as a Labs preview. The external unit cameras and **Call Home** declare it, so no custom card is needed to talk back:

1. Go to **Settings** → **System** → **Labs** and turn on **Two-way audio**.
2. Open Home Assistant over **HTTPS** (Nabu Casa, or your own certificate). Browsers only give the microphone to secure pages.
3. Open the camera (for example from its more-info dialog) and press the microphone button.

Things to know:

- Pressing the microphone restarts the stream: the player closes the running session and opens a new one that carries your voice. The video drops for a moment.
- To answer a ring, use the BTicino card. While the doorbell rings, Home Assistant's player shows the visitor's photo and keeps its microphone button off (see [While the doorbell rings](#while-the-doorbell-rings)). When the live view was already open, pressing the microphone answers the call.
- The browser limits below still apply: the intercom only works with Chromium-based browsers.

### Experimental live video relay (Firefox, TV, HomeKit)

By default, live video goes straight between the browser and the intercom. The integration options include an experimental **Relay live video for Firefox, TV and HomeKit** toggle (off by default). When enabled:

- Home Assistant opens one live-view session on the intercom and shares it across any number of viewers, translating RTP payload types so Firefox and Home Assistant's own player can receive video and two-way audio.
- Entrance cameras expose a local RTSP stream (`127.0.0.1` only) carrying H264 video and Opus audio for Home Assistant's `stream` component, unlocking HLS, Cast/TV (`camera.play_stream`), HomeKit Bridge and `camera.record`. Because Home Assistant's `stream` component accepts only AAC and MP3 audio, HLS, Cast and `camera.record` have video only (no sound). HomeKit Bridge runs its own `ffmpeg` against the local RTSP stream and can decode/transcode Opus when audio is enabled in HomeKit (not yet verified on a real Apple Home hub).
- Incoming calls are still answered directly between the browser and the intercom, and Call Home is unchanged.
- Turning the option on installs `aiortc` on demand; if it cannot be installed or started, the integration logs a warning and falls back to the direct path.
- Keep Home Assistant's **Preload stream** camera setting off: preloading would hold one of the intercom's peer slots permanently.

### Light as Lock mode

Some BTicino installations use the lighting relay instead of a dedicated lock module. Enable **"Use lighting relay as lock"** in the integration options to expose the light module as a lock entity.

---

## Installation

### HACS (recommended)

> **Prerequisites:** You need [HACS](https://hacs.xyz/) installed in your Home Assistant. If you don't have it yet, follow the [HACS installation guide](https://hacs.xyz/docs/use/download/download/) first.

**Step 1 — Add the repository to HACS:**

[![Add Repository](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=k-the-hidden-hero&repository=bticino_intercom&category=integration)

Click the button above to add the repository. This opens HACS in your Home Assistant and adds the BTicino Intercom repository. If the button doesn't work, add it manually:

1. Open **HACS** > **Integrations** > click the **three-dot menu** (top right) > **Custom repositories**
2. Paste `https://github.com/k-the-hidden-hero/bticino_intercom` as the URL
3. Select **Integration** as the category and click **Add**

**Step 2 — Download the integration:**

1. In HACS, find **BTicino Intercom** in the integration list (search if needed)
2. Click on it, then click **Download** (bottom right)
3. Select the latest version and confirm
4. **Restart Home Assistant**

**Step 3 — Add the integration to Home Assistant:**

[![Add Integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=bticino_intercom)

Click the button above to start the setup, or go to **Settings > Devices & Services > + Add Integration** and search for **BTicino Intercom**.

### Manual

1. Download the [latest release](https://github.com/k-the-hidden-hero/bticino_intercom/releases/latest) zip file
2. Create the folder `config/custom_components/bticino_intercom` in your Home Assistant, and extract the files of the zip into it
3. Restart Home Assistant

---

## Setup

During setup you will be asked to enter your Netatmo account **email** and **password**. If you have multiple homes, you'll select the one with your intercom. You can also enable "Light as Lock" if your setup uses the lighting relay for the door.

> [!TIP]
> **We strongly recommend creating a dedicated Netatmo account** for Home Assistant instead of using your personal account. See the section below for why and how.

---

## Recommended: Use a Dedicated Account

The BTicino/Netatmo cloud API has limitations on concurrent sessions. If you use the same account on both the Home + Security app and Home Assistant, you may experience:

- WebSocket disconnections
- Delayed notifications
- Intermittent API errors

### How to create a dedicated account (5 minutes)

Gmail (and Google Workspace) supports **address aliases** using the `+` character. This lets you create a new Netatmo account without needing a separate email address.

For example, if your email is `yourname@gmail.com`, you can use:

```
yourname+homeassistant@gmail.com
```

All emails sent to this address will arrive in your existing `yourname@gmail.com` inbox. No setup needed — it works automatically. ([Learn more about Gmail aliases](https://support.google.com/mail/answer/22370))

**Step by step:**

1. **Create a new Netatmo account** at [my.netatmo.com](https://my.netatmo.com) using your `+homeassistant` alias email
2. **Set a strong password** for this account
3. **Open the Home + Security app** on your phone (logged in with your main account)
4. Go to your **Home settings** and **invite** the new alias email as a member
5. **Accept the invitation** by logging into the Home + Security app with the new account (you can use a second device, or log out and back in)
6. **Use the new account credentials** when setting up the BTicino Intercom integration in Home Assistant

Now your phone app and Home Assistant use separate accounts, each with their own session, and both have full access to the same home.

---

## How it works

### Architecture

```
BTicino Intercom <---> Netatmo Cloud <---> Home Assistant
                          |
                    +-----------+
                    | REST API  |  Polling every 5 min (status, events; topology hourly)
                    +-----------+
                    | WebSocket |  Real-time push (call events, state changes)
                    +-----------+
                    | Signaling |  WebRTC offer/answer exchange (live video)
                    +-----------+
                    |  WebRTC   |  Direct media (video + audio) via STUN/TURN
                    +-----------+
```

### WebSocket connection

The integration maintains a persistent WebSocket connection to the Netatmo push server (`wss://app-ws.netatmo.net/ws/`). This is the same mechanism used by the official Android/iOS app to receive real-time notifications.

When someone rings your doorbell, the event is delivered via WebSocket in under a second. The integration processes it and immediately updates the binary sensor and the doorbell entity, and fires its events for automations.

As a fallback, the integration also polls the API every 5 minutes. If the WebSocket connection drops, it automatically reconnects with an exponential backoff strategy.

Every hour the integration moves to a new connection with a fresh token, and closes the old one once the new one is ready, so no call is lost in between.

A connection that died without closing, for example after a router restart, is noticed in about two minutes and opened again. During a short cloud outage, entities keep their last known state; when three polls in a row fail, they become unavailable until the cloud answers again. The call sensor and the doorbell stay available, because a ring can still get through. A command that fails says so.

### Data flow

1. **Startup**: authenticates via OAuth2, fetches home topology, creates entities
2. **Polling** (every 5 min): refreshes module status, event history, bridge diagnostics and the Classe 300X settings. The list of modules is read once an hour
3. **WebSocket push**: real-time call events (ring, answer, terminate) update entities immediately
4. **Phone notifications**: some models send the video of a ring only to phones, so Home Assistant registers with Google and Netatmo as one more phone. Removing the integration removes it from the Netatmo account. Two installations on one account are two phones, and both get the calls. A copy of an installation (a restored backup) is the same phone as the original, and Google delivers only to the one that connected last: on the copy, remove the integration and add it again, then reload it on the original
5. **WebRTC signaling**: on-demand live video via a separate signaling WebSocket (`appws/`)
6. **Actions**: lock/unlock and light on/off send commands via the REST API

---

## Troubleshooting

### Enable debug logging

Add to your `configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.bticino_intercom: debug
    pybticino: debug
```

### Debug service: inject test events

When debug logging is active, the integration registers a `bticino_intercom.inject_test_event` service. This injects a fake incoming call into the system, triggering the full event pipeline — useful for testing automations, notifications, and call history without ringing the physical doorbell.

Call it from **Developer Tools > Services**:

```yaml
service: bticino_intercom.inject_test_event
data:
  camera: camera.front_door  # optional: the entrance that rings, needed with more than one
  record_history: false  # optional: true also adds the test to the call history
  snapshot_url: "https://picsum.photos/640/480"  # optional
  vignette_url: "https://picsum.photos/160/120"  # optional
```

> [!NOTE]
> This service is only available when `custom_components.bticino_intercom` is set to `debug` in the logger configuration. Only administrators can call it.

### Common issues

| Problem | Cause | Solution |
|---|---|---|
| WebSocket errors at startup | Normal during first connection attempts | Wait 1-2 minutes, the integration retries automatically |
| Delayed call notifications | WebSocket was disconnected | The integration notices within about two minutes and reconnects. If it keeps happening, check the debug logs |
| Authentication failed | Wrong credentials or expired token | Re-enter credentials in the integration settings |
| No entities created | Modules not found in topology | Check that your intercom appears in the Home + Security app |

---

## Live video and the companion card

| Component | What it does | Install |
|---|---|---|
| **[bticino_intercom](https://github.com/k-the-hidden-hero/bticino_intercom)** | The integration (camera, sensors, locks, events, call history) | HACS or manual |
| **[bticino_ha_extras](https://github.com/k-the-hidden-hero/bticino_ha_extras)** | Custom Lovelace card with live video, two-way audio and the call history | HACS (Frontend) or manual |

On Home Assistant 2026.11 and later the built-in camera player can talk back too (see [Native two-way audio](#native-two-way-audio-home-assistant-202611)). The card is still the way to get the call history and the door buttons in one place.

> [!IMPORTANT]
> **Do NOT use AlexxIT's WebRTC integration** (`custom_components/webrtc`) or other third-party WebRTC players to display the BTicino camera. They are not compatible with the BTicino signaling protocol and will cause crashes, especially on iOS/Safari (WebKit). Use the dedicated card from `bticino_ha_extras`.

### Installing the card

Add `https://github.com/k-the-hidden-hero/bticino_ha_extras` to HACS as a custom repository of type **Dashboard** (Frontend), download **BTicino Intercom Card**, and hard-refresh the browser. HACS registers the card resource by itself. The [bticino_ha_extras README](https://github.com/k-the-hidden-hero/bticino_ha_extras#readme) has the manual install and every option.

### Dashboard card example

The companion card can restore incoming-call controls when opened during a ring.
Each external unit's call binary sensor is the source of ringing state. Its
`ringing` attribute contains the current call's details, and is `null` when ringing stops. The card
reads normal HA state updates, including for non-admin users; no browser clock or extra query is needed.
Update both the integration and card, restart HA, and refresh the dashboard.

```yaml
type: custom:bticino-intercom-card
intercoms:
  - name: Citofono
    camera: camera.bticino_intercom_front_door
    actions:
      - entity: lock.front_gate
        service: lock.unlock
```

For multiple intercoms:

```yaml
type: custom:bticino-intercom-card
intercoms:
  - name: Ingresso principale
    camera: camera.bticino_intercom_front_door
    actions:
      - entity: lock.main_gate
        service: lock.unlock
      - entity: lock.building_door
        service: lock.unlock
  - name: Ingresso laterale
    camera: camera.bticino_intercom_side_entrance
    actions:
      - entity: lock.side_gate
        service: lock.unlock
```

### Browser compatibility

| Browser | Status | Notes |
|---|---|---|
| Chrome / Chromium (Desktop) | Supported | Full video + audio |
| Chrome (Android) | Supported | Full video + audio |
| Edge (Chromium) | Supported | Full video + audio |
| Safari / iOS (any browser) | Depends on the intercom | Not working on a Classe 100X. See the iOS app below for a Classe 300 EOS |
| Firefox | Not supported | The device sends Chrome's RTP payload types whatever the browser asks for |
| HA Companion (Android) | Supported | Uses system WebView (Chromium) |
| HA Companion (iOS) | Works on a Classe 300 EOS | Two owners answered rings from the BTicino card, with video and with sound in both directions ([#72](https://github.com/k-the-hidden-hero/bticino_intercom/issues/72)). Nobody has reported it on the other models yet |

> [!NOTE]
> The browser limitation comes from the firmware of the intercom: a Classe 100X (`BNC1`) sends its sound with Chrome's RTP payload type, whatever the browser asked for. The [Firefox investigation](docs/firefox-webrtc-investigation.md) has the details. The official app works on iOS because it brings the same `libwebrtc` engine as Chrome.

### Reporting issues

When reporting a bug, open an [issue](https://github.com/k-the-hidden-hero/bticino_intercom/issues) with:

1. Your HA version, device model and integration version, and the browser if it is about video
2. The diagnostics file: **Settings > Devices & Services > BTicino Intercom > three-dot menu > Download diagnostics**. It is made to leave personal data out; a quick look before you attach it does no harm
3. If the problem is about a call or a connection, a debug log: enable it (see [Troubleshooting](#troubleshooting)), reproduce the problem, and take the log from **Settings > System > Logs**

> [!WARNING]
> An issue is public, and a log is not cleaned. Send only the lines with `bticino` around the time of the problem, and first remove what is yours: email addresses, tokens (`access_token`, `refresh_token`), the ids and names of your home, coordinates, IP addresses and links to photos.

---

## Requirements

- Home Assistant 2026.5.0 or later (on older versions, use the v1.9.x releases)
- A BTicino Classe 100X, 300X or 300 EOS, or a BTicino/Legrand EasyKit, connected to the Netatmo cloud
- [pybticino](https://github.com/k-the-hidden-hero/pybticino) 1.12.0 (installed automatically)

---

## Contributing

Found a bug or want a feature? [Open an issue](https://github.com/k-the-hidden-hero/bticino_intercom/issues).

Pull requests are welcome. The project uses:
- **ruff** for linting and formatting (the version CI pins)
- **pytest** with `pytest-homeassistant-custom-component` for testing
- **bandit** for security scanning
- CI runs on every push and PR

Code that speaks the Netatmo/BTicino protocol belongs in [pybticino](https://github.com/k-the-hidden-hero/pybticino) rather than here; see [pybticino#31](https://github.com/k-the-hidden-hero/pybticino/issues/31). [CLAUDE.md](CLAUDE.md) has the commands and the device quirks worth knowing before you start.

🌍 **Translations** are written by the maintainer from `strings.json`, so every language follows the English source. Native speakers are welcome to review those pull requests. Translation files sent from outside are not merged.

🚫 **Automated outreach is not tolerated.** Issues and pull requests sent in bulk to many repositories (translation offers, README rewrites, drive-by tweaks) waste the maintainer's time and give the project nothing. They are closed without a reply, and the account may be blocked. What matters is a person guiding the work. A change written with an AI agent is welcome when someone chose it, tested it on their own hardware and answers the review. An agent acting on its own is not.

---

## License

MIT License. See [LICENSE](LICENSE) for details.
