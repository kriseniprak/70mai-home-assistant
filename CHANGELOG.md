# Changelog

All notable changes to 70mai Dashcam 4G are listed here. Versions follow
[semantic versioning](https://semver.org/).

## 0.3.0

First release.

- Cloud of the 70mai dashcams with a 4G module: 4G status, vehicle state, 4G signal, last contact, GPS
  position (every 15 s while anti-theft tracking is on), car battery voltage, firmware of the dashcam and
  of the 4G module. Automatic choice of the server region; when the app takes the only session of the
  account, the integration steps aside for 10 minutes and then signs back in.
- Alarm center: last alarm, daily count, `event` entity and `seventymai_alarm` bus event for collisions,
  geofence, suspicious person, low battery, overheating, end of parking surveillance, remote photos and
  videos, emergency video.
- Automatic local archive of the pictures, videos and covers of every alarm, also on a network share,
  with JSON metadata, retention and the `seventymai.download_alarm_media` action.
- Phone notifications like those of the 70mai app (alarms and 4G SIM data), plus car battery low and
  dashcam offline: alarm picture, Android channels, one notification per type updated in place, test
  button.
- 4G live view of the front, rear and cabin cameras over ThroughTek TUTK, written in Python with no SDK,
  played by go2rtc (WebRTC), with the remaining daily quota.
- 28 dashcam settings read and changed over the same direct connection; parking video upload cameras and
  geofence through the cloud.
- User interface in English and Italian.
- Integration icon (the icon of the 70mai app), shown by Home Assistant 2026.3 and later.
