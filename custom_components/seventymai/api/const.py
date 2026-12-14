"""Constants of the 70mai cloud protocol (recovered from the 70mai app v4.6.0)."""

from __future__ import annotations

from enum import StrEnum

# --------------------------------------------------------------------------- #
# Regional API hosts
# --------------------------------------------------------------------------- #


class Region(StrEnum):
    """70mai account regions.

    The app encodes the region in the ``channel`` field of every request
    (see ``com.banyac.midrive.app.country.a``). Sending the wrong channel for
    an account's region is a common cause of "login failed".
    """

    EU = "eu"
    INTL = "int"
    NA = "us"
    RUSSIA = "ru"


REGION_HOSTS: dict[Region, str] = {
    Region.EU: "https://eu-api.70mai.com",
    Region.INTL: "https://int-api.70mai.com",
    Region.NA: "https://us-api.70mai.com",
    Region.RUSSIA: "https://ru-api.70mai.com",
}

# Channel ids per region. 2001xxx = Android build, 3001xxx = iOS build. The
# iOS ids are used because they are the ones confirmed against real traffic.
REGION_CHANNELS: dict[Region, int] = {
    Region.EU: 3001013,
    Region.INTL: 3001005,
    Region.NA: 3001003,
    Region.RUSSIA: 3001009,
}

# Order used by the automatic region detection in the config flow.
REGION_PROBE_ORDER: tuple[Region, ...] = (Region.EU, Region.INTL, Region.NA, Region.RUSSIA)

# --------------------------------------------------------------------------- #
# Signing
# --------------------------------------------------------------------------- #

# Secrets embedded in libbanyackey.so. The first one is confirmed to work for
# both the generic signature and the login password hash; the second one is
# tried as a fallback when the server rejects a signature.
SIGN_SECRETS: tuple[str, ...] = ("0c5269735ed4b129", "94f1462c3d114146")
PASSWORD_PREFIX = "dashcam"
LOGIN_DEVICE_TYPE = 3  # app/phone device type sent with userLoginPwd

USER_AGENT = "70%E8%BF%88/46 CFNetwork/3860.700.1 Darwin/25.6.0"
DEFAULT_HEADERS: dict[str, str] = {
    "Content-Type": "application/json;application/x-www-form-urlencoded",
    "Charset": "UTF-8",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "User-Agent": USER_AGENT,
}

# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #

EP_GET_TS = "/baseServiceApi/V2/getTs"
EP_CONF_FILE_URL = "/baseServiceApi/V2/getDeviceConfFileUrl"
EP_LOGIN = "/accountApi/V3/userLoginPwd"
EP_LOGOUT = "/accountApi/V3/userLogOut"
EP_USER_INFO = "/accountApi/getAllUserInfo"
EP_COUNTRY_CODE = "/accountApi/V4/getUserCountryCode"
EP_DEVICES = "/accountApi/V3/getAllDeviceForUser"
EP_WEBSOCKET_ADDRESS = "/accountApi/V3/getWebsocketAddressForApp"
EP_NOTIFY_LIST = "/accountApi/V4/getAccountNotifyList"

EP_DASHCAM_DETAIL = "/dashcamApi/getDashcamDetail"
EP_DASHCAM_STATUS = "/dashcamApi/getDashcamStatus"
EP_POSITION = "/dashcamApi/getPosition"
EP_SIM_DETAIL = "/dashcamApi/getSimPluginDetail"
EP_SUPPORTED_FEATURES = "/dashcamApi/getSupportedFeatures"
EP_TUTK_TOKEN = "/dashcamApi/getTutkToken"
EP_LIVING = "/dashcamApi/living"
# International builds use the cursor-paged V2 list; the plain V2 list
# (with ``beginTime``) is kept as a fallback.
EP_ALARM_LIST_V2 = "/dashcamApi/V2/getDeviceAlarmListV2"
EP_ALARM_LIST = "/dashcamApi/V2/getDeviceAlarmList"
EP_ALARM = "/dashcamApi/V2/getDeviceAlarm"
EP_ALARM_DELETE = "/dashcamApi/V2/deleteDeviceAlarm"
EP_ALARM_COUNT_BY_DAY = "/dashcamApi/getSumCountGroupByCreateTime"
EP_LOST_ON = "/dashcamApi/lostOn"
EP_LOST_OFF = "/dashcamApi/lostOff"
EP_LOST_STATUS = "/dashcamApi/getLostStatus"
EP_VALUE_ADDED = "/dashcamApi/isActiveValueAddedService"

EP_FENCE_GET = "/fenceApi/getFence"
EP_FENCE_CREATE = "/fenceApi/createFence"
EP_FENCE_UPDATE = "/fenceApi/updateFence"
EP_FENCE_DELETE = "/fenceApi/deleteFence"
EP_FENCE_STATUS = "/fenceApi/updateFenceStatus"

EP_SWITCH_GET = "/deviceSwitchApi/getDeviceSwitch"
EP_SWITCH_SET = "/deviceSwitchApi/setDeviceSwitch"

EP_OUT_POWER = "/offlineDeviceApi/V3/simPluginSupportOutPower"
EP_STATUS_HISTORY = "/offlineDeviceApi/V3/getDeviceStatusHistoryDaily"
EP_STATUS_HISTORY_KEYS = "/offlineDeviceApi/V3/getDeviceStatusHistoryDailyInKeyList"
EP_CHECK_ROM = "/versionApi/V3/checkNewRomFromApp"

EP_FILE_DETAILS = "/UserspaceApi/getFileDetails"
EP_USERSPACE_BRIEF = "/UserspaceApi/getUserSpaceBrief"

# --------------------------------------------------------------------------- #
# Error codes
# --------------------------------------------------------------------------- #

ERR_TOKEN_INVALID = 500001
ERR_RATE_LIMITED = 500005
ERR_ACCOUNT_DELETED = 500006
ERR_DEVICE_UNBOUND = 502002
ERR_PLAN_EXPIRED = 502500
ERR_ALARM_NOT_FOUND = 502700
ERR_DEVICE_NOT_YOURS = 503401
ERR_NO_LIVE_TOKEN = 503402  # getTutkToken refused (plan / quota)
ERR_4G_NOT_ACTIVATED = 503403

ERROR_MESSAGES: dict[int, str] = {
    ERR_RATE_LIMITED: "too many requests, retry later",
    ERR_ACCOUNT_DELETED: "the 70mai account has been deleted",
    ERR_DEVICE_UNBOUND: "the device is no longer bound to the account",
    ERR_PLAN_EXPIRED: "the 4G plan has expired",
    ERR_ALARM_NOT_FOUND: "the event was deleted",
    ERR_DEVICE_NOT_YOURS: "the device is no longer in your name",
    ERR_NO_LIVE_TOKEN: "live view not available (plan or quota exhausted)",
    ERR_4G_NOT_ACTIVATED: "the 4G module is not activated",
}

# --------------------------------------------------------------------------- #
# Device status (getDashcamStatus.status, see model DashcamStatus)
# --------------------------------------------------------------------------- #

# 1/2 = "alive" (live view possible at once), 3/4 = must be woken up with the
# websocket "call device" command first (only when allowPullAlive == 1).
STATUS_OFFLINE = 0
STATUS_ONLINE = 1  # awake, vehicle running
STATUS_ONLINE_PARKING = 2  # awake, parking surveillance
STATUS_SLEEP = 3  # reachable, must be woken up ("call device")
STATUS_LOW_POWER_STANDBY = 4  # reachable, low-power standby, must be woken up

STATUS_NAMES: dict[int, str] = {
    STATUS_OFFLINE: "offline",
    STATUS_ONLINE: "online",
    STATUS_ONLINE_PARKING: "parking",
    STATUS_SLEEP: "sleep",
    STATUS_LOW_POWER_STANDBY: "standby",
}

# getPosition.status (strings of LocationTrackActivity)
VEHICLE_STATES: dict[int, str] = {
    0: "never_connected",
    1: "running",
    2: "parked",
    3: "offline",
}
POSITION_VEHICLE_RUNNING = 1

# Supply-voltage series of getDeviceStatusHistoryDaily (smartType 51),
# legend of OutPowerCheckActivity; values are in mV.
VOLTAGE_SERIES: dict[str, str] = {
    "1.2": "running",
    "1.3": "parked",
    "1.4": "off",
}

# --------------------------------------------------------------------------- #
# Alarm center (DeviceAlarm.getAlarmTitle in the app)
# --------------------------------------------------------------------------- #

ALARM_TYPES: dict[int, str] = {
    101: "collision",  # parking collision, see eventStatus
    102: "geofence_exit",
    103: "remote_video",
    104: "overheat",  # shut down because of the temperature
    105: "low_battery",  # shut down at the low-voltage threshold
    106: "remote_photo",
    107: "suspicious_person",
    108: "parking_timeout",  # parking surveillance time elapsed
    109: "geofence_enter",
    110: "emergency_video",  # inferred from the Flutter code
}

# Message center of the account (getAccountNotifyList): the notifyType of the
# messages about the data plan of the 4G SIM (NotifySimBossMsgBody in the app)
NOTIFY_TYPE_SIM = 16

# eventStatus of collision alarms (101)
COLLISION_STATUS: dict[int, str] = {
    1: "suspected",
    2: "cancelled",  # the owner got in: normal boarding
    3: "confirmed",  # video uploaded
}

# DeviceSwitch.details[].eventType
SWITCH_EVENT_TYPES: dict[int, str] = {
    3: "collision",
    6: "suspicious_person",
    9: "emergency",  # inferred
}

# Events whose videos can be uploaded, and the key of each camera's video
UPLOAD_EVENTS: dict[str, int] = {"collision": 3, "motion": 6}
UPLOAD_CAMERAS: dict[str, str] = {"front": "front_video", "rear": "backend_video", "cabin": "internal_video"}

# Geofence (radiusUnit); the app allows 1-300 km
FENCE_UNIT_KM = 1
FENCE_UNIT_MILES = 2
FENCE_MAX_RADIUS_KM = 300

# Notification triggerType (getAccountNotifyList, type 6)
NOTIFY_TRIGGERS: dict[int, str] = {
    2001: "parking_video",
    2002: "geofence_exit",
    2003: "overheat",
    2004: "low_battery",
    2005: "suspicious_person",
    2006: "parking_timeout",
    2007: "geofence_enter",
    2901: "parking_video_uploaded",
    2902: "remote_video_uploaded",
    2903: "remote_photo_uploaded",
    2904: "suspicious_person_video_uploaded",
    2905: "emergency_video_uploaded",
}

# --------------------------------------------------------------------------- #
# Models (assets/70mai_device.json, international build): device type -> name
# --------------------------------------------------------------------------- #

MODEL_NAMES: dict[int, str] = {
    29: "Lite 2",
    41: "Pro Plus+",
    42: "M500",
    47: "Omni",
    48: "4G module",
    65: "A810",
    68: "S500",
    69: "A510",
    70: "A200",
    71: "DR1200",
    79: "M800",
    83: "M310",
    86: "4K Omni",
    87: "T800",
    89: "N500",
    91: "A410",
    94: "M310 Plus",
    95: "A800SE",
    98: "S410",
    99: "A810S",
    101: "T800E",
    105: "2821",
    109: "T400",
    116: "A810 Lite",
    118: "A210",
    119: "A410 Neo",
    125: "A800 Nano",
    127: "A900",
    128: "F800",
    129: "A900 Ultra",
    131: "A810 Lite SpeedEye",
    134: "M210",
    139: "A810 Lite2",
}

# --------------------------------------------------------------------------- #
# Cloud WebSocket (com.banya.socket)
# --------------------------------------------------------------------------- #

WS_TYPE_AUTH = 100000  # client -> server, plain JSON {type, token, ts}
WS_TYPE_AUTH_RESULT = 10000  # server -> client, plain JSON {type, obj:{code}}
WS_TYPE_CALL_DEVICE = 200005  # wake the dashcam before a live session
WS_TYPE_TRACK_POS = 20003  # real-time position while lost mode is on
WS_TYPE_TRACK_STATUS = 90002  # lost-mode tracking status

# --------------------------------------------------------------------------- #
# Live view (TUTK / ThroughTek Kalay), see live.py
# --------------------------------------------------------------------------- #

LIVE_HEARTBEAT_SECONDS = 10
LIVE_HEARTBEAT_CAP_MS = 10_000
