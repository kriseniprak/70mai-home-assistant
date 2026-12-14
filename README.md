<p align="center">
  <img src="custom_components/seventymai/brand/icon.png" alt="70mai Dashcam 4G" width="128" height="128">
</p>

<h1 align="center">70mai Dashcam 4G for Home Assistant</h1>

<p align="center">
  <a href="https://github.com/kriseniprak/70mai-home-assistant/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/kriseniprak/70mai-home-assistant"></a>
  <a href="LICENSE"><img alt="License: GPL-3.0" src="https://img.shields.io/badge/license-GPL--3.0-blue"></a>
</p>

---

Custom integration that brings the cloud features of 70mai dashcams with a **4G module** into
Home Assistant: position, status, car battery voltage, the alarm center with an **automatic local
archive** of pictures and videos, anti-theft mode with real-time tracking, remote wake-up,
**4G live view** and the dashcam settings. The integration is all you need: no containers or
helper services.

The protocol was reconstructed from the 70mai 4.6.0 app for Android (details in
[docs/PROTOCOL.md](docs/PROTOCOL.md)). This is not an official 70mai product.

> **Status:** the cloud features follow the behavior of the app closely and are covered by
> automated tests. The live view (front, rear and cabin) and the settings were tested on a
> 70mai 4K T800 with the 4G module; see [4G live view](#4g-live-view-experimental) and
> [Dashcam settings](#dashcam-settings).

The user interface of the integration (setup, options, entities and notifications) is available in
English and Italian and follows the language of Home Assistant.

## Features

| Area | What you get |
|---|---|
| Status | 4G status (offline / driving / parking surveillance / sleep / standby), vehicle (driving / parked), 4G signal, last contact |
| Position | GPS `device_tracker`; updated every 15 s in real time while anti-theft tracking is on |
| Battery | car battery voltage as seen by the 4G module, with the vehicle state at the time of the reading |
| Alarm center | last alarm sensor (type, status, coordinates), daily count, `event` entity, `seventymai_alarm` bus event |
| Notifications | phone notifications like those of the 70mai app (alarms and 4G SIM data), plus car battery low and dashcam offline, with the alarm picture and an icon of your choice |
| Archive | automatic download of the pictures, videos and covers of every alarm into the HA media folder, with JSON metadata files and automatic cleanup |
| Images | parking photo and picture of the last alarm (from the local file, when archived) |
| Controls | anti-theft tracking on/off, parking video upload on/off and choice of cameras, wake-up, refresh, manual archiving |
| Geofence | create, move and delete it with an action, switch and radius |
| Settings | 28 dashcam settings (parking surveillance, video, sounds, screen), read and changed directly in the dashcam |
| 4G live | `camera` entity with the three cameras, "Live view" switch, remaining quota in minutes |
| Diagnostics | firmware of the dashcam and of the 4G module, IMEI (disabled by default), SIM active, geofence active, tracking sessions left this month |

Recognized alarm types (`alramType` in the API, with the server's spelling):

| Code | Name | Meaning |
|---|---|---|
| 101 | `collision` | collision while parked (`status`: `suspected`, `cancelled`, `confirmed` = video uploaded) |
| 102 / 109 | `geofence_exit` / `geofence_enter` | leaving or entering the geofence (`fence_name`) |
| 103 / 106 | `remote_video` / `remote_photo` | video or photo requested remotely |
| 104 | `overheat` | turned off because of the temperature |
| 105 | `low_battery` | turned off because of low voltage |
| 107 | `suspicious_person` | suspicious person detected |
| 108 | `parking_timeout` | end of the parking surveillance time |
| 110 | `emergency_video` | emergency video (code inferred, not confirmed) |

## Requirements

* A 70mai dashcam with an activated 4G module, linked to a 70mai account (e.g. A810, A510, Omni,
  4K Omni, A810S, A800SE, A900, M800, M500, T800 with the 4G module).
* Home Assistant 2025.4 or later.
* For the live view: go2rtc, already included in Home Assistant.

## Installation

**HACS:** in HACS open the menu at the top right → *Custom repositories*, add
`https://github.com/kriseniprak/70mai-home-assistant` with type *Integration*, install
**70mai Dashcam 4G** and restart.

**Manual:** copy `custom_components/seventymai` into `config/custom_components/` and restart.

Then go to *Settings → Devices & services → Add integration → 70mai Dashcam 4G* and enter the
email and password of the app. With the **Automatic** region the integration tries the servers
(Europe, International, North America, Russia) and picks the one where it finds your dashcams;
it also reads the host assigned to the account from the cloud configuration file.

### One session per account

The 70mai cloud accepts **one session at a time**: opening the app on the phone logs Home
Assistant out and vice versa. The integration saves the token to avoid needless logins; when the
app takes the session, Home Assistant stays out for 10 minutes (the entities are unavailable) and
then signs back in by itself, closing the session of the app. If you use the app often, consider a
second account with the dashcam shared.

## Options

| Option | Default | Notes |
|---|---|---|
| Polling interval | 120 s | status, position and alarms; details and battery every 15 min, firmware every 12 h |
| Archive alarm media automatically | yes | |
| Also download videos | yes | videos can weigh tens of MB |
| Archive folder | `/media/70mai` | inside an HA media folder the files are visible in the Media Browser |
| Picture folder | empty | pictures and covers in a separate folder (e.g. another NAS share); empty = next to the videos |
| Write only to a mounted network share | no | if the folders are on a NAS and the share is not mounted, nothing is written instead of filling the HA disk |
| Keep archived media for (days) | 30 | `0` = forever; the oldest daily folders are deleted |
| Live camera | front | front, rear or cabin |
| Maximum live duration | 3 min | protects the daily remote-live quota of the 70mai account |

The second page of the options is about [notifications](#notifications).

## Notifications

Like the 70mai app, the integration notifies the phone of the alarms of the alarm center and of the
messages about the data of the 4G SIM. It also reports two things the cloud does not send: the car
battery running down while parked and the dashcam staying offline. They are set up in *Settings →
Devices & services → 70mai Dashcam 4G → Configure*, second page **Notifications**. Nothing is sent
until you choose a recipient.

| Option | Default | Notes |
|---|---|---|
| Send to | none | the `notify.mobile_app_…` service of each phone (picture, icon, channels, updates); other notify services and entities receive text only |
| Events to notify | all | collision, suspicious person, emergency video, leaving and entering the geofence, low battery, turned off by the battery protection or by overheating, end of parking surveillance, offline, 4G SIM data, remote photos and videos, other alarms |
| Car battery warning below | 12.2 V | double on 24 V vehicles; keep it above the battery protection of the dashcam |
| Offline warning after | 30 min | |
| Notification icon (Android) | empty | address of a picture, e.g. `/local/dashcam.png` for a file in `config/www/` |
| Page opened by tapping a notification | empty | e.g. `/lovelace/car`; empty = opens Home Assistant |

How they behave with the Home Assistant companion app (`notify.mobile_app_…` services):

* **One notification per type and per dashcam.** A new collision replaces the notification of the
  previous one instead of adding another. If it comes within 10 minutes of the one that rang and
  that notification is still on the screen, it updates it silently with the count ("3 alarms like
  this since 14:02"); if you had already dismissed it, it rings again.
* **Picture and outcome.** When the alarm picture (or the video cover) reaches the archive, the
  notification is updated silently with the image; if a collision is confirmed (video uploaded) or
  cancelled (the car was started) the text changes. If you dismissed the notification with a swipe
  the update does not arrive; if you tapped it, Android cannot tell the difference and the
  notification comes back with the picture, ringing once. The picture is only there with automatic
  archiving on and inside a Home Assistant media folder (e.g. `/media/...`).
* **Never the same alarm twice**, even after a restart. Alarms found more than 2 hours late (for
  example after Home Assistant was off) are not notified but stay in the events; they enter the
  archive by themselves if they are less than 6 hours old, otherwise with the
  `seventymai.download_alarm_media` action.
* **Battery.** The warning comes once, with the car parked and a reading from the last 6 hours, and
  comes back only after a drive or if the voltage rises at least 0.4 V above the threshold (0.8 V on
  24 V). If the dashcam then turns off because of the low battery, that notification takes the place
  of the warning.
* **Offline.** One warning at a time, with the time of the last contact, and then "back online" when
  it can be reached again. It does not warn if the dashcam turned itself off (battery protection,
  overheating or end of parking surveillance in the hour before the last contact), nor if it turns
  off with the car: parking surveillance off in the last settings read from the dashcam or, if they
  were never read, offline right after a drive.
* **4G SIM data.** Like the app: data of the month running low, data used up, data plan expiring.
  The integration reads the messages of the account every 15 minutes; those already present when you
  turn on notifications are not notified. The format comes from the app and has not yet been checked
  with a real message.
* **Android channels.** Collision, suspicious person, emergency video, geofence, low battery and
  turned off by the battery protection or by overheating use the *70mai alarms* channel (high
  importance, immediate delivery even with the phone idle; if the phone cannot be reached the
  message waits up to 6 hours). Everything else uses *70mai notices*. Sound and vibration are changed
  in the notification settings of the Home Assistant app on the phone, channel by channel.
* **Test.** The *Test notification* button of the dashcam (or the
  `seventymai.send_test_notification` action) sends a test message.
* If a recipient does not exist (notify service or entity, for example after renaming the phone in
  the app) a warning appears in *Settings → Repairs*, and goes away when a message gets through
  again.

The other recipients (notify entities, groups and other services) receive a text-only message for
each notification that rings, without icon, picture, channels or updates. In recent versions of
Home Assistant the phone also appears as a `notify.<phone name>` entity: for pictures and updates
choose the `notify.mobile_app_<phone name>` service.

The phone downloads pictures and icon from Home Assistant: away from home they only arrive with
remote access (Home Assistant Cloud or an external address set in the app). On iPhone the large icon
is not supported; title, text and picture are.

### 70mai icon

The integration ships the icon of the 70mai app in `custom_components/seventymai/brand/icon.png`:
from Home Assistant 2026.3 it appears in the Home Assistant pages without further steps.

To use it in the notifications too, copy it into `config/www/` (e.g.
`config/www/seventymai/icon.png`) and enter `/local/seventymai/icon.png` in the *Notification icon*
option. If the `www` folder did not exist, restart Home Assistant so that `/local/` works.

## Local archive of the alarm center

At every update the integration downloads the media of the alarms of the last 6 hours that it has
not saved yet (on the first start: the last 7 days). The videos of collisions often arrive a few
minutes after the alarm: they are fetched in the following rounds without downloading again what is
already there.

```
/media/70mai/<dashcam>/<YYYY-MM-DD>/
    14-03-27_collision_<id>_picture.jpg
    14-03-27_collision_<id>_front_video.mp4
    14-03-27_collision_<id>_front_video_cover.jpg
    14-03-27_collision_<id>.json        ← alarm metadata
```

### Archive on a NAS

To avoid filling the Home Assistant disk you can save everything on a NAS:

1. In **Settings → System → Storage → Add network storage** create a share with usage **Media** for
   the videos (e.g. name `nas_dashcam_video`, share `Video/Dashcam`) and, if you want the pictures
   elsewhere, a second one (e.g. `nas_dashcam_photos`, `Pictures/Dashcam`).
2. In the options of the integration set **Archive folder** to `/media/nas_dashcam_video`,
   **Picture folder** to `/media/nas_dashcam_photos` and turn on **Write only to a mounted network
   share**.

Every folder that receives files of an alarm has its own `.json` listing the files it contains. If
the NAS cannot be reached the downloads stay pending and resume when the share is mounted again
(alarms older than 6 hours are recovered with the action below).

To recover a longer period use the `seventymai.download_alarm_media` action (`days`: up to 90). The
action returns the number of files saved.

When a group of files is saved, the `seventymai_media_saved` event fires with the paths (`files`)
and the `media-source://` URIs (`media_content_ids`).

## Example automations

The built-in [notifications](#notifications) cover the common cases. For special needs, for example
an automation that sends the alarm picture to the phone as soon as it is archived (if you use it,
remove the same events from the built-in notifications, otherwise you get two messages):

```yaml
automation:
  - alias: "70mai: alarm with picture"
    triggers:
      - trigger: event
        event_type: seventymai_media_saved
    conditions:
      - condition: template
        value_template: "{{ 'picture' in trigger.event.data.files }}"
    actions:
      - action: notify.mobile_app_phone
        data:
          title: "Dashcam {{ trigger.event.data.device_name }}"
          message: "Alarm: {{ trigger.event.data.type_name }}"
          data:
            image: >-
              /media/local/{{ trigger.event.data.files.picture.split('/media/')[-1] }}
```

Turning on anti-theft tracking if the car leaves the geofence while you are at home. The cloud
allows a limited number of tracking sessions per month (*Tracking sessions left* sensor): do not
turn it on at every departure.

```yaml
automation:
  - alias: "70mai: anti-theft if the car leaves without me"
    triggers:
      - trigger: event
        event_type: seventymai_alarm
        event_data:
          type_name: geofence_exit
    conditions:
      - condition: state
        entity_id: person.me  # adapt to your person
        state: home
    actions:
      - action: switch.turn_on
        target:
          entity_id: switch.my_car_anti_theft_tracking  # adapt to the name of your dashcam
```

Reacting only to confirmed collisions:

```yaml
triggers:
  - trigger: event
    event_type: seventymai_alarm
    event_data:
      type_name: collision
conditions:
  - condition: template
    value_template: "{{ trigger.event.data.status != 'cancelled' }}"
```

## 4G live view (experimental)

The 70mai app streams the live view over 4G with the **ThroughTek TUTK/Kalay** P2P protocol. The
integration speaks it on its own, in Python (folder `custom_components/seventymai/p2p`): it needs
neither the ThroughTek SDK, nor the libraries of the app, nor its license key, nor an emulator.
go2rtc (included in Home Assistant) plays the H.264 stream in the camera card (WebRTC).

```
HA (seventymai) ──70mai cloud──▶ wakes the dashcam, getTutkToken, "living" heartbeat
       │
       ├──TUTK P2P + tunnel──▶ dashcam
       │       port 80: handshake (SecretKeyConfirm, getstreamlicensed), settings
       │       port 554: RTSP livestream/12 (front); AV channels 4/5 (rear, cabin)
       │
       └─▶ /api/seventymai/live/<random id> ──▶ go2rtc ──▶ browser   (H.264 Annex-B)
```

Like the app, the integration connects to the dashcam through TUTK (directly, or through a relay
until the direct path opens), opens the tunnel to its ports and negotiates the session key with the
RSA public key of the dashcam. Once it has the stream license, it reads the video and reassembles it
into H.264 frames.

The address of the stream does not ask for authentication, because go2rtc cannot provide it: it is
protected by the random id, which changes at every live view and stops working when the live view
ends.

There is nothing to configure: in the options you only choose the default camera and the maximum
duration. The `seventymai.start_live` action also returns the URL of the stream and accepts an
optional `camera` field (`front`, `rear`, `cabin`) that overrides the one of the options.

The live view starts when you open the camera (or with the switch/action), not when Home Assistant
restarts: the check HA makes at startup to choose the player does not wake the dashcam.

### What happens and limits

* A sleeping dashcam is woken through the cloud (up to 40 s); if it is offline (4G module without
  power or without network) the live view does not start.
* The live view uses the **daily remote-live quota** that the 70mai cloud gives the account (about
  30 min a day, `remainingTs` in the TUTK token). It does not depend on the SIM or its traffic: it
  applies with a SIM of another carrier too. The *Live quota left* sensor shows it; the session
  closes by itself at the maximum duration, when the quota runs out or when nobody has been watching
  for 30 s.
* Startup measured on 10 December 2026 while parked, with the dashcam awake: front 3 s, rear and
  cabin 8–10 s. The connection takes about 1 s; the rest is the time of the dashcam. Whoever
  connects gets the last key frame right away. If the dashcam is asleep (status 3/4) it must first
  be woken by the cloud, which takes longer.
* While parked the dashcam sends 3 frames per second on the front camera (RTSP) and 15 on rear and
  cabin.
* **Quality of the live view:** the dashcam compresses the remote stream on purpose for 4G; the app
  says so and has no quality setting for the live view (it only sends the start, stop, camera
  switch, audio and intercom commands). The front camera arrives at 848×480 H.264, the same as in
  the app; Home Assistant shows it without transcoding (go2rtc → WebRTC).
* **Quality of the archived videos:** they are the copies the dashcam uploads to the cloud for the
  alarms, the same as in the app. Measured on 9 December 2026 on 61 clips: front 848×480
  (2.3–4.4 Mbit/s), cabin 1920×1080 (1.9–6.4 Mbit/s). The cloud has no better version; the
  full-resolution files stay only on the SD card.
* The **front** camera works on the RTSP stream `livestream/12` through the tunnel. At startup the
  integration reads the state of the dashcam (`getdvrstate.cgi`) and, if an interrupted session
  left the stream on another camera, puts it back on the front one.
* **Rear and cabin work both while driving and with the ignition off** (checked on 9 December 2026:
  video visible in Home Assistant). The T800 answers `remote_switch_enable=1` to the stream license,
  and the integration does what the app does: TUTK AV channel 3 (front), then IOCTRL `0x900` and
  channel 4 (rear) or 5 (cabin). First it checks that the rear camera is connected (`backcam`) and
  that cabin recording is on (`internal_record_enable`).
* Like the app, the integration asks for the other camera only when the front video arrives on
  channel 3 (waiting at most 10 s). While parked the front camera takes about 5 s; a switch sent
  earlier is ignored and the rear camera stays silent. If no video arrives within 15 s of the
  switch, or if the video stops for 10 s, the session closes by itself.
* On models without `remote_switch_enable`, the integration switches camera in the RTSP stream with
  `setwifistream.cgi`, like the RTSP player of the app. On the T800 this does not work: after the
  switch the dashcam stops the video.
* If the browser blocks the automatic start of the video (page opened without a click), press Play
  in the player.
* The HLS fallback player of Home Assistant cannot read the stream (raw H.264 without timestamps,
  "No dts" in the log): go2rtc/WebRTC is required, and it is already included in Home Assistant.
* In case of error the message appears in the `error` attribute of the *Live view* sensor. For the
  detailed log use the `logger.set_level` action with `custom_components.seventymai.p2p: debug`.

## Dashcam settings

The settings live in the dashcam, not in the cloud: they are read and changed over the same direct
connection as the live view and with the same commands as the app. The entities appear after the
first reading (**Read settings** button, or by themselves during a live view) and stay after a
restart.

| Group | Settings |
|---|---|
| Parking surveillance | main switch, collisions, motion and time-lapse; collision and motion sensitivity, collision detection start, duration, recording cameras, battery protection (11.8–12.6 V), indicator lights |
| Video | cabin recording, infrared light, audio, emergency video and its sensitivity, speed, coordinates and logo on the video, defog mode |
| Sounds and screen | volume, mute, button and power sounds, voice control, fatigue reminder, screen when idle, auto-off when stationary |

* Home Assistant shows the **last values read** (*Settings read* sensor). If you change something
  from the app or on the dashcam, press *Read settings* again.
* Without a live view in progress every reading or change opens a short connection to the dashcam
  (about 2 s if it is awake) that uses a few seconds of the daily live quota. Changes made together
  share one connection.
* According to the app, the changes take effect when the remote connection closes.
* **Careful with the main switch:** with all surveillance off the dashcam turns off together with
  the car, so you may not be able to turn it back on remotely until the car starts again. When you
  turn it back on, the previous modes are active again.
* Over 4G the app shows only part of the parking surveillance; the other items are on its Wi-Fi
  page, but the T800 accepts them remotely too.
* Only in the app: resolution, codec and length of the clips (the *Settings read* sensor shows their
  values), ADAS and calibration, Wi-Fi, language, clock, SD card formatting and reset.

### Cameras uploaded to the cloud and geofence

These features go through the cloud, without a direct connection to the dashcam. The *Collision
upload* and *Motion upload* switches choose which cameras upload the video after an event: at least
one must stay on. Only what the dashcam records while parked arrives (*Parking cameras*).

The `seventymai.set_geofence` action creates or moves the geofence (`radius` from 1 to 300 km;
without coordinates it uses the Home Assistant home); then the switch and the radius appear.
`seventymai.delete_geofence` deletes it. The app marks it as a Premium feature.

## Known issues and open checks

* The TUTK client is reconstructed from the traffic of a single dashcam (T800, European servers).
  With the dashcam offline or a refused connection the behavior is inferred from the SDK code.
* The server for Russia (`ru-api.70mai.com`) is inferred; the automatic region reads the real host
  from the cloud configuration file anyway.
* Alarm code 110 (emergency video) and type 9 of the upload settings are inferred from the Flutter
  code of the app.
* The battery voltage comes from the daily history of the 4G module: the value can be a few minutes
  old.
* Remote photos/videos (WebSocket command 200011) are not exposed as a command yet: the message code
  is inferred and must be confirmed in the field.

## Development

```
pip install pytest-homeassistant-custom-component ruff PyTurboJPEG
ruff check . && ruff format --check .
pytest
```

Home Assistant does not support Windows: to run the tests on Windows you need stub `fcntl` and
`resource` modules on the `PYTHONPATH` (the tests normally run on Linux and in WSL).

## License

[GPL-3.0-or-later](LICENSE).

## Legal notes

Independent project, not affiliated with 70mai or ThroughTek. The cloud APIs are used with your own
account and your own devices. The repository contains no binaries or libraries of 70mai or
ThroughTek. It does contain some fixed values taken from the 70mai app and its traffic, the same for
every user of the app and needed to talk to the cloud and to the dashcam: the secrets the app uses
to sign requests and to hash the password (`api/const.py`), the values of the TUTK license visible
on the network and the packet obfuscation key (`p2p/iotc.py`), the credentials of the video channel
(`p2p/dashcam.py`). One of these values also appears in `docs/PROTOCOL.md`. The icon of the
integration is the icon of the 70mai app, a trademark of its owner, used only to identify the
device.
