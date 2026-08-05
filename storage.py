import ujson

from mpos import SharedPreferences

APP_NAME = "be.lim-it.fri3dagenda"
DEFAULT_SCHEDULE_URL = "https://content.fri3d.be/fri3dcamp2026/schedule/export/schedule.json"
#DEFAULT_SCHEDULE_URL = "http://192.168.1.120:5108/schedule.json"

_prefs = SharedPreferences(APP_NAME, defaults={
    "schedule_url": DEFAULT_SCHEDULE_URL,
    "followed_guids": [],
    "first_seen": {},
    "notifications_enabled": True,
    "notify_minutes_before": 15,
    "shift_enabled": False,
    "shift_date": "",
    "shift_start": "14:00",
    "screensaver_enabled": False,
    "screensaver_idle_seconds": 60,
    "screensaver_mode": "tijd",
    "screensaver_name_scale": 300,
    "screensaver_animation": "komeet",
    "auto_refresh_enabled": False,
    "auto_refresh_minutes": 30,
})

# Kept as a plain small text file (not in the SharedPreferences blob above,
# which lives in one big config.json) so it's trivial to edit straight from a
# PC (e.g. `mpremote cp screensaver_name.txt :apps/be.lim-it.fri3dagenda/`)
# instead of typing it in on the badge's screen or hunting for it inside a
# large JSON file.
SCREENSAVER_NAME_PATH = "apps/be.lim-it.fri3dagenda/screensaver_name.txt"

# The cached schedule (~200 events, tens of KB) also lives in its own file,
# not in the SharedPreferences blob — that blob gets fully re-serialized and
# rewritten to flash on every single commit(), so keeping this large, rarely
# -changing cache out of it means a small, frequent write (e.g. toggling
# "follow" on one talk) doesn't also rewrite the entire cached schedule
# every time.
EVENTS_CACHE_PATH = "apps/be.lim-it.fri3dagenda/events_cache.json"


def get_schedule_url():
    return _prefs.get_string("schedule_url")


def set_schedule_url(url):
    _prefs.edit().put_string("schedule_url", url).commit()


def get_followed_guids():
    return set(_prefs.get_list("followed_guids"))


def set_followed(guid, followed):
    # list(...) forces a copy: when "followed_guids" was never written yet,
    # get_list() falls back to returning the constructor default list BY
    # REFERENCE (not a copy). Mutating it in place (.append()/.remove()) was
    # silently corrupting our own default, so every future commit() compared
    # the new value against that now-identical, already-mutated default and
    # decided "unchanged from default, skip saving" — the write never
    # actually reached disk. Invisible within one run (get/set both read the
    # same corrupted object), but gone after a real restart resets it.
    guids = list(_prefs.get_list("followed_guids"))
    if followed and guid not in guids:
        guids.append(guid)
    elif not followed and guid in guids:
        guids.remove(guid)
    _prefs.edit().put_list("followed_guids", guids).commit()


def clear_followed():
    _prefs.edit().put_list("followed_guids", []).commit()


def get_cached_events():
    try:
        with open(EVENTS_CACHE_PATH, "r") as f:
            return ujson.load(f)
    except (OSError, ValueError):
        return []


def set_cached_events(event_dicts):
    with open(EVENTS_CACHE_PATH, "w") as f:
        ujson.dump(event_dicts, f)


def get_first_seen_map():
    """guid -> epoch minutes (models.now_minutes() scale) it was first seen."""
    return _prefs.get_dict("first_seen")


def record_first_seen(guid_to_minutes):
    # dict(...) forces a copy — same reasoning as the list(...) in
    # set_followed() above; get_dict() has the identical reference-not-copy
    # behavior when falling back to the constructor default.
    current = dict(_prefs.get_dict("first_seen"))
    current.update(guid_to_minutes)
    _prefs.edit().put_dict("first_seen", current).commit()


def prune_first_seen(valid_guids):
    """Drop entries for events no longer present in the schedule at all,
    so this doesn't grow forever across syncs."""
    current = _prefs.get_dict("first_seen")
    pruned = {g: v for g, v in current.items() if g in valid_guids}
    if len(pruned) != len(current):
        _prefs.edit().put_dict("first_seen", pruned).commit()


def get_notifications_enabled():
    return _prefs.get_bool("notifications_enabled")


def set_notifications_enabled(enabled):
    _prefs.edit().put_bool("notifications_enabled", enabled).commit()


def get_notify_minutes_before():
    return _prefs.get_int("notify_minutes_before")


def set_notify_minutes_before(minutes):
    _prefs.edit().put_int("notify_minutes_before", minutes).commit()


def get_shift_enabled():
    return _prefs.get_bool("shift_enabled")


def set_shift_enabled(enabled):
    _prefs.edit().put_bool("shift_enabled", enabled).commit()


def get_shift_date():
    return _prefs.get_string("shift_date")


def set_shift_date(value):
    _prefs.edit().put_string("shift_date", value).commit()


def get_shift_start():
    return _prefs.get_string("shift_start")


def set_shift_start(value):
    _prefs.edit().put_string("shift_start", value).commit()


def get_screensaver_enabled():
    return _prefs.get_bool("screensaver_enabled")


def get_screensaver_idle_seconds():
    return _prefs.get_int("screensaver_idle_seconds")


def get_screensaver_mode():
    return _prefs.get_string("screensaver_mode")


def get_screensaver_name_scale():
    return _prefs.get_int("screensaver_name_scale")


def get_screensaver_animation():
    return _prefs.get_string("screensaver_animation")


def get_auto_refresh_enabled():
    return _prefs.get_bool("auto_refresh_enabled")


def get_auto_refresh_minutes():
    return _prefs.get_int("auto_refresh_minutes")


def get_screensaver_name():
    try:
        with open(SCREENSAVER_NAME_PATH, "r") as f:
            return f.read().strip()
    except OSError:
        return ""


def set_screensaver_name(value):
    with open(SCREENSAVER_NAME_PATH, "w") as f:
        f.write(value or "")


def save_settings(notifications_enabled, notify_minutes_before, shift_enabled, shift_date, shift_start,
                   screensaver_enabled, screensaver_idle_seconds, screensaver_mode, screensaver_name_scale,
                   screensaver_animation, auto_refresh_enabled, auto_refresh_minutes):
    """Writes all settings-screen values in a single flash write, instead of
    one commit() per individual field (each commit() is a flash write, and
    doing that on every single -/+ button tap was noticeably slow).
    screensaver_name is handled separately — see SCREENSAVER_NAME_PATH."""
    editor = _prefs.edit()
    editor.put_bool("notifications_enabled", notifications_enabled)
    editor.put_int("notify_minutes_before", notify_minutes_before)
    editor.put_bool("shift_enabled", shift_enabled)
    editor.put_string("shift_date", shift_date)
    editor.put_string("shift_start", shift_start)
    editor.put_bool("screensaver_enabled", screensaver_enabled)
    editor.put_int("screensaver_idle_seconds", screensaver_idle_seconds)
    editor.put_string("screensaver_mode", screensaver_mode)
    editor.put_int("screensaver_name_scale", screensaver_name_scale)
    editor.put_string("screensaver_animation", screensaver_animation)
    editor.put_bool("auto_refresh_enabled", auto_refresh_enabled)
    editor.put_int("auto_refresh_minutes", auto_refresh_minutes)
    editor.commit()
