# 70mai 4G cloud and live-view protocol

Notes recovered from the international Android app **com.banyac.midrive.app.intl 4.6.0**
(decompiled dex code plus strings of the Flutter `libapp.so`). Status markers:

* **[C]** confirmed in the Java code;
* **[I]** inferred, from Dart strings or naming only;
* **[W]** seen on the wire: traffic of the app's SDK with a T800, 10 December 2026.

The implementation lives in `custom_components/seventymai/api/` (cloud) and
`custom_components/seventymai/p2p/` (TUTK).

## 1. HTTP API

### 1.1 Envelope [C]

Every call is a `POST` with a JSON body. Authenticated calls carry these fields:

| Field | Value |
|---|---|
| `uuid` | random id of the "phone", stable per installation |
| `channel` | build and region, see below |
| `ts` | server time in ms (local time + offset from `/baseServiceApi/V2/getTs`) |
| `token` | session token |
| `sig` | `md5(token + uuid + channel + ts + SECRET)` (`token` is empty when absent) |

`SECRET` comes from `libbanyackey.so`; see `api/const.py`.

The answer has this shape:
`{"error": bool, "errorCode": int, "errorMessage": str, "resultBodyObject": ...}`.

| Region | iOS channel | Default host |
|---|---|---|
| Europe | 3001013 | `eu-api.70mai.com` |
| International | 3001005 | `int-api.70mai.com` (bundled default of the app) |
| North America | 3001003 | `us-api.70mai.com` |
| Russia | 3001009 | `ru-api.70mai.com` [I] |

The Android channel is 2001005. The real host of an account comes from a configuration file:
1. Its URL is `confFileUrl` in the login answer, or the result of
   `/baseServiceApi/V2/getDeviceConfFileUrl`.
2. Strip the first 32 characters of the file (a signature).
3. The rest is JSON; read `server.host` from it.

**Login** `/accountApi/V3/userLoginPwd` [C]

| Field | Value |
|---|---|
| `email` | account email |
| `passWord` | `md5("dashcam" + password + SECRET)` |
| `deviceType` | `3` |
| `sig` | `md5(deviceType + email + "null" + passWord + ts + SECRET)` |

The answer carries `token`, `userID` and `confFileUrl`.

**One session per account.** A new login invalidates the previous token, which then fails with
error code `500001`.

### 1.2 Error codes [C]

| Code | Meaning |
|---|---|
| 500001 | token invalid |
| 500005 | rate limited |
| 500006 | account deleted |
| 501600 | illegal parameter |
| 502002 | device unbound |
| 502500 | plan expired |
| 502700 | event deleted |
| 503401 | device no longer yours |
| 503402 | no live token (plan or quota) |
| 503403 | 4G module not activated |

### 1.3 Endpoints used

All endpoints take `deviceId` unless noted. Status values marked [C] are confirmed in the Java
code.

| Path | Extra fields | Answer |
|---|---|---|
| `/accountApi/V3/getAllDeviceForUser` | `lastBindTime`, `pageCount` (paging by `bindTime`); no `deviceId` | devices |
| `/dashcamApi/getDashcamDetail` | | see below |
| `/dashcamApi/getDashcamStatus` | | see below |
| `/dashcamApi/getPosition` | | see below |
| `/dashcamApi/V2/getDeviceAlarmListV2` | `pageCount`, `createTime` (cursor), `alramTypes` | alarms created before `createTime` |
| `/dashcamApi/V2/getDeviceAlarmList` | `pageCount`, `createTime`, `beginTime`, `alramTypes` | fallback list |
| `/dashcamApi/V2/getDeviceAlarm` | `alarmId` | one alarm |
| `/dashcamApi/V2/deleteDeviceAlarm` | `alarmId` | |
| `/UserspaceApi/getFileDetails` | `fileIds`; no `deviceId` | pre-signed `mainUrl`, `videoCoverUrl` |
| `/dashcamApi/lostOn`, `lostOff`, `getLostStatus` | | `{lost, lostSessionId, remainingCount}` |
| `/deviceSwitchApi/getDeviceSwitch` / `setDeviceSwitch` | `monitorVedioUpload`, `details` | see below |
| `/fenceApi/getFence` | | `{address, coordinatesLat/Lng, radius, radiusUnit, status}` |
| `/fenceApi/createFence` / `updateFence` | `coordinatesLat/Lng`, `radius` (1-300 km), `radiusUnit` (1 km, 2 miles), `address`, `poi`; `status` on update only | boolean |
| `/fenceApi/updateFenceStatus` / `deleteFence` | `status` / - | boolean |
| `/offlineDeviceApi/V3/simPluginSupportOutPower` | | bool |
| `/offlineDeviceApi/V3/getDeviceStatusHistoryDaily(InKeyList)` | see below | voltage history |
| `/versionApi/V3/checkNewRomFromApp` | device module, type, channel | firmware `version` |
| `/accountApi/V3/getWebsocketAddressForApp` | | WebSocket address, token, AES key |
| `/dashcamApi/getTutkToken` | | `{tutkUID, tutkToken, region, remainingTs}` |
| `/dashcamApi/living` | `time` (ms since the last call, ≤ 10000) | `{remainingTs}` |
| `/accountApi/V4/getAccountNotifyList` | `notifyType`, `count`, `lastTime`; `deviceId` optional | `{list: [NotifyMsg]}`, see below |

Field details:

* **getDashcamDetail** returns `deviceStatus`, `simPluginActiveStatus`, `geofenceActiveStatus`,
  `device` and `simPlugin`. In `simPlugin`, the firmware field is spelled
  `pluginSoftwareVersion` in real traffic and `pluginSoftWareVersion` in the app model.
* **getDashcamStatus** returns `status`, `allowPullAlive` and `deviceNetworkLevel` [C]:
  * `status`: 0 offline; 1 awake, vehicle running; 2 awake, parking; 3 sleep; 4 low-power
    standby. States 3 and 4 need a wake-up.
  * `allowPullAlive`: 1 means a wake-up is allowed.
  * `deviceNetworkLevel`: −1 means unknown.
* **getPosition** returns `status` and `position` [C]:
  * `status`: 0 never connected, 1 vehicle running, 2 vehicle off, 3 offline.
  * `position` holds `coordinatesLat`/`coordinatesLng` (strings), `lastUpdateTime`,
    `parkPicUrl`, `parkPicLastUpdateTime` and `parkingPhotoSwitch`.
* **getDeviceAlarmListV2 paging:** page backwards by sending, as the next `createTime`, the
  smallest `createTimestamp` of the previous page. The app stops on a short page, when it passes
  the start of the range, or after 5 pages.
* **Device switch:** `details` is `[{eventType, resourceKeys}]`, with event types 3 (collision),
  6 (suspicious person) and 9 (emergency [I]).
* **checkNewRomFromApp** reports the installed `version`; `newVersion` is not reliable.
* **getTutkToken:** a `remainingTs` of 0 or less means the live view is blocked.
* **getAccountNotifyList** [C] pages backwards: `lastTime` is the `createTimeStamp` of the last
  message already shown; without it the server returns the newest `count` messages. A `NotifyMsg`
  has `id`, `type` (= `notifyType`), `status` (1 unread), `deviceId`, `createTimeStamp` and `body`,
  a JSON document in a string with `triggerType`. The 4G SIM messages have `notifyType` 16 and
  `triggerType` 101 (monthly data running low, `remindMB`), 102 (monthly data used up) and 103 (data
  plan expiring, `remindDays`). The dashcam messages (`notifyType` 6, `triggerType` 2001–2007 and
  2901–2905) repeat the alarms of the alarm center. Reading the list does not mark the messages
  as read, `accountNotifyRead` does [I]. The integration reads `notifyType` 16 for its
  notifications; no real SIM message has been seen yet (on 11 December 2026 the call worked and
  the account had none). The Flutter message center does not handle 16: it files SIM messages
  under `notifyType` 1 with `body.type` 4, 8, 9, 10 or 11, read by parsers named FirstIntoNet,
  Restore, GotPay, Over and Expiring [I]. The integration does not read `notifyType` 1.

**Battery voltage.** The status-history call is
`getDeviceStatusHistoryDaily(year, month, day, smartType 51, keyIndex | keyIndexList, timeOffset)`:

* `timeOffset` is `{timezoneOffset, dstOffset}`, both in quarter hours.
* The series are 1.2 (vehicle running), 1.3 (parked) and 1.4 (dashcam off).
* `latest`, `max` and `min` are millivolts.

### 1.4 Alarm model [C]

`DeviceAlarm` has these fields:

| Field | Content |
|---|---|
| `id` | alarm id |
| `alramType` | type code (sic) |
| `eventStatus` | |
| `createTimestamp`, `updateTimestamp` | times |
| `coordinatesLat`, `coordinatesLng` | position |
| `pictureUrl`, `videoUrl`, `coverUrl` | media links |
| `fenceName` | geofence name |
| `sychronized` | upload status (sic): 1 or more = uploaded, −1 = stopped |
| `attachment` | JSON string `[{key, userspaceFileId}]` |

Attachment keys are `front_video`, `backend_video`, `internal_video`, `front_picture`,
`back_picture` and `internal_picture`.

| alramType | Meaning |
|---|---|
| 101 | parking collision (`eventStatus` 1 suspected, 2 cancelled, 3 confirmed + video) |
| 102 / 109 | geofence exit / enter |
| 103 / 106 | remote video / photo |
| 104 | overheat shutdown |
| 105 | low-voltage shutdown |
| 107 | suspicious person |
| 108 | parking surveillance timeout |
| 110 | emergency video [I] |

## 2. Cloud WebSocket [C]

The WebSocket is used to wake the dashcam, for real-time position and for push notifications.

**Session:**
1. Connect to `websocketAddress`.
2. Send the plain JSON `{"type": 100000, "token": websocketToken, "ts": ms}`.
3. The server answers in plain JSON `{"type": 10000, "obj": {"code": 200}}`.
4. Every later frame is JSON encrypted with AES/ECB/PKCS5, using the key
   `base64decode(websocketAesKey)`. The client sends URL-safe base64; the server answers with
   standard base64.

**Requests** look like
`{"type", "deviceId", "ts", "obj": {"operateId": "WsRequest-<ts>"}}`. The answer shares the
last three digits of the request type and has the shape
`{"type", "obj": {"code", "message", "object"}}`.

| Type | Use |
|---|---|
| 200005 → 20005 | wake the dashcam ("call device"); code 200 means accepted |
| 20003 (push) | real-time position `{coordinatesLat, coordinatesLng, address, poi, timestamp}` |
| 90002 (push) | anti-theft tracking status |
| 200011, 90003 | remote photo and its report [I] |
| 200012/200013, 90004–90008 | media upload requests and progress [I] |

**Wake flow:**
1. Send 200005; this is only possible when `allowPullAlive` is 1 and `status` is 3 or 4.
2. Poll `getDashcamStatus` every 2 s until `status` is 1 or 2.
3. Request `getTutkToken`.

## 3. Live view over TUTK [C] [W]

The app uses the ThroughTek SDK 4.3.8.2 (`com.tutk.IOTC`, package `com.banyac.p2pmanager`). The
integration has its own client instead. No DTLS was seen: the packets are only obfuscated.

### 3.1 Sequence

1. IOTC session with `tutkUID`, auth key `"00000000"`, in the `region` of `getTutkToken`.
2. `tunnelav` in ASCII on channel 1 (the mode command), repeated until the dashcam opens channel 2.
3. Tunnel on channel 2, login with `tutkToken`. It reaches ports 80 and 554 of the dashcam.
4. Front camera: RTSP `livestream/12` through the tunnel, after the stream licence on port 80.
5. Rear and cabin: AV login on channel 3 (`terry` / `xiaoming`) and IOCTRL `0x1FF` to start the video.
   When the front video flows, send `0x900` with `[1]` (rear) or `[2]` (cabin), then log in on AV
   channel 4 or 5 and send `0x1FF` there. `0x2FF` stops the video.
6. Every ~10 s, call `/dashcamApi/living` with the elapsed milliseconds (at most 10000). The
   server decrements the live quota and returns what is left.

### 3.2 IOTC packets (`iotc.py`)

UDP, obfuscated with rotations, byte swaps and the text `Charlie is the designer of P2P!!`. Clear
header, little endian, 16 bytes:
`04 02 1d stage | length16 | seq16 | type16 | flags16 | session16 | channel8 | 00`.

| Step | Request → answer |
|---|---|
| Master server, `<region>-c-master-<realm>.iotcplatform.com:10240` | 1007 → 1008: the two P2P servers of the dashcam |
| Our public address | 8003 → 8004 |
| Is the dashcam online? | 0214 → 0216; no answer when it is not [I] |
| Introduction | 0203 → 0301: addresses, NAT type and recent ports of the dashcam |
| Direct path | 0401 / 0402 / 0404 on known ports, 0403 / 0405 on guessed ones |
| Relay | 020a → 020b (−7 received, 0 ready, −1 refused [I]), 0209 → 0303 → 030c |
| Data | direct 0407 / 0408, relay 0504 / 0503 |
| Keep-alive, every 2 s | direct 0427 / 0428, relay 0524 |
| Close, three times | direct 0417 / 0418, relay 0514 / 0513 |

* The realm is the only part of the app's licence key that reaches the network.
* Data bodies start with `0c000000` and the 8 random bytes of the session.
* The mobile operator gives the dashcam another port for each peer, within about 64 of the recent
  ones: the client looks a step further from those every 0.1 s. Meanwhile it uses the relay.

### 3.3 Reliable stream and tunnel (`tunnel.py`)

Segments on channel 2: `5a97c2f1 | type8 | 05 | length16 | seq64 | attempt8 | index8 | 0000`, then at
most 1280 bytes. Types: 01 / 41 heartbeat and answer, 02 data, 46 cumulative and 45 selective
acknowledgement, 03 / 43 end, 04 quit, 20 / 60 abort.

The stream carries messages `type8 | connection8 | length16 | body`:

| Type | Body |
|---|---|
| 07 → 08 | login: SDK version, token length, token → status (0 is good) |
| 01 | connect: a `sockaddr_in` for 127.0.0.1 and the port, 52 bytes |
| 02 | data |
| 03, 04 | this side has finished; connection closed |

Before closing, the client waits for the answer to the RTSP `TEARDOWN` and for the acknowledgement of
these messages. When they are lost, the next live view gets only part of the frames: a T800 sent 7
frames/s of the rear camera instead of 15, and once stopped after 2 s.

### 3.4 AV channels (`av.py`)

* Login: 570 bytes with the identity in clear at offset 24 and the SHA-256 of the password at 281.
* Commands: type 7000 (IOCTRL) and 1000 (internal) share one counter and are repeated until a
  counters packet (type 0009) acknowledges them. Internal probes 0x22 are echoed as 0x23.
* Frames come in numbered chunks (first byte 05 for key frames, 07 for the others). Flag 01 marks the
  last chunk, which ends with 16 bytes of frame info; flag 08 means 8 more header bytes.
* Frame info: codec id in bytes 0-1 (0x4E H.264, 0x50 H.265, 0x4F MJPEG), key frame in byte 2,
  timestamp in bytes 12-15. The payload is raw Annex-B.
* Lost chunks are not sent again.

## 4. Dashcam settings over the tunnel

The settings live in the dashcam. They use the same signed CGI requests as the stream licence
(port 80 of the tunnel, connect key from `SecretKeyConfirm`, `source=4G`), with or without video.

* `getAllMenu.cgi` returns every setting; one `set*.cgi` per item writes it. The list is in
  `p2p/settings.py`.
* `getparkingwire.cgi`: with `parkingwire` = 1 the app refuses the parking switches (cable missing).
* Over 4G the app only offers parking surveillance items. The others are on its Wi-Fi page; a T800
  accepted all 28 over 4G (2026-12-09).
* The app keeps sending `/dashcamApi/living` while its settings page is open, so the integration
  reports the time of these connections as live time too.
