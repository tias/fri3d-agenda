import time

NEW_WINDOW_MINUTES = 24 * 60


def now_minutes():
    # Same epoch/scale as _epoch_minutes() below, so it can be compared
    # directly against an event's or a "first seen" timestamp's minutes.
    try:
        return time.mktime(time.localtime()) // 60
    except Exception:
        return 0


def local_now_hhmm():
    # For display only (e.g. the screensaver clock) — device clock reads as
    # UTC (confirmed on real hardware), Fri3d Camp is always Belgian summer
    # time (+02:00), so apply that fixed offset to show actual wall-clock time.
    try:
        t = time.localtime(time.time() + 2 * 3600)
        return "%02d:%02d" % (t[3], t[4])
    except Exception:
        return "--:--"


def _parse_iso(date_str):
    # "2026-08-13T20:00:00+02:00" -> (y, m, d, hh, mi, utc_offset_minutes)
    y = int(date_str[0:4])
    m = int(date_str[5:7])
    d = int(date_str[8:10])
    hh = int(date_str[11:13])
    mi = int(date_str[14:16])
    offset_minutes = 0
    if len(date_str) >= 25 and date_str[19] in "+-":
        sign = 1 if date_str[19] == "+" else -1
        off_h = int(date_str[20:22])
        off_m = int(date_str[23:25])
        offset_minutes = sign * (off_h * 60 + off_m)
    return y, m, d, hh, mi, offset_minutes


def _epoch_minutes(y, m, d, hh, mi, utc_offset_minutes=0):
    # time.mktime() on this device just linearizes the given fields — it does
    # NOT apply any timezone conversion, and time.localtime() reads back as
    # plain UTC (confirmed: a badge showing the correct local time was still
    # 2 hours off here). So a schedule timestamp's own "+02:00" etc. must be
    # subtracted explicitly to land on the same UTC-ish scale as now_minutes().
    try:
        t = time.mktime((y, m, d, hh, mi, 0, 0, 0))
        return t // 60 - utc_offset_minutes
    except Exception:
        return y * 525600 + m * 43800 + d * 1440 + hh * 60 + mi - utc_offset_minutes


def _duration_minutes(duration_str):
    hh, mi = duration_str.split(":")
    return int(hh) * 60 + int(mi)


class Event:

    def __init__(self, raw=None):
        if raw is None:
            return
        self.id = raw.get("id")
        self.guid = raw.get("guid")
        self.title = raw.get("title", "")
        self.room = raw.get("room", "")
        self.type = raw.get("type", "")
        self.language = raw.get("language", "")
        self.abstract = raw.get("abstract") or ""
        self.do_not_record = bool(raw.get("do_not_record", False))
        persons = raw.get("persons") or []
        self.persons = ", ".join(p.get("public_name", "") for p in persons)

        y, m, d, hh, mi, utc_offset_minutes = _parse_iso(raw["date"])
        self.date_str = raw["date"]
        self.day = "%04d-%02d-%02d" % (y, m, d)
        self.start_str = raw.get("start", "%02d:%02d" % (hh, mi))
        self.duration_str = raw.get("duration", "00:00")
        self.start_minutes = _epoch_minutes(y, m, d, hh, mi, utc_offset_minutes)
        self.duration_minutes = _duration_minutes(self.duration_str)
        self.end_minutes = self.start_minutes + self.duration_minutes

    def overlaps(self, other):
        return self.start_minutes < other.end_minutes and other.start_minutes < self.end_minutes

    def to_dict(self):
        return {
            "id": self.id, "guid": self.guid, "title": self.title, "room": self.room,
            "type": self.type, "language": self.language, "abstract": self.abstract,
            "persons": self.persons, "day": self.day, "start_str": self.start_str,
            "duration_str": self.duration_str, "date_str": self.date_str,
            "start_minutes": self.start_minutes, "end_minutes": self.end_minutes,
            "do_not_record": self.do_not_record,
        }

    @staticmethod
    def from_dict(d):
        e = Event()
        for k, v in d.items():
            setattr(e, k, v)
        return e


SHIFT_DURATION = "02:00"


def shift_guid_for_day(day):
    return "shift-%s" % day


def build_shift_event(day, shift_start_str):
    """A user's own volunteer shift, modeled as a plain Event (fixed 2h
    duration) so it flows through the existing conflict-detection and
    notification code paths without any special-casing."""
    raw = {
        "id": shift_guid_for_day(day),
        "guid": shift_guid_for_day(day),
        "title": "Shift",
        "room": "",
        "type": "Shift",
        "language": "nl",
        "abstract": "Eigen shift (%s)." % SHIFT_DURATION,
        "do_not_record": False,
        # Hardcoded +02:00: this app only ever deals with Fri3d Camp in
        # August (CEST), same assumption the test server's data already uses.
        "date": "%sT%s:00+02:00" % (day, shift_start_str),
        "start": shift_start_str,
        "duration": SHIFT_DURATION,
        "persons": [],
    }
    return Event(raw)


def build_shift_events(days, shift_start_str):
    return [build_shift_event(day, shift_start_str) for day in days]


def parse_schedule(data):
    """data: parsed JSON dict (schedule.json root). Returns Events sorted by start time."""
    events = []
    days = data.get("schedule", {}).get("conference", {}).get("days", [])
    for day in days:
        for talks in day.get("rooms", {}).values():
            for raw in talks:
                try:
                    events.append(Event(raw))
                except Exception:
                    continue
    events.sort(key=lambda e: e.start_minutes)
    return events


def conflicting_guids(events, followed_guids):
    """Guids of followed events that time-overlap with another followed event."""
    followed = [e for e in events if e.guid in followed_guids]
    followed.sort(key=lambda e: e.start_minutes)
    bad = set()
    for i in range(len(followed)):
        for j in range(i + 1, len(followed)):
            if followed[j].start_minutes >= followed[i].end_minutes:
                break
            if followed[i].overlaps(followed[j]):
                bad.add(followed[i].guid)
                bad.add(followed[j].guid)
    return bad


def conflicts_for(events, followed_guids, event):
    """Other followed events that overlap `event`, regardless of whether `event` itself is followed."""
    result = []
    for e in events:
        if e.guid == event.guid or e.guid not in followed_guids:
            continue
        if event.overlaps(e):
            result.append(e)
    return result
