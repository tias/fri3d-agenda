import logging

from mpos import Service, TaskManager, NotificationManager, Notification

import models
import storage

logger = logging.getLogger(__name__)

POLL_INTERVAL_MS = 30 * 1000


class AgendaNotifyService(Service):
    """Boot-time service: polls the cached schedule every 30s and fires a
    Notification (sound included, via NotificationManager) for any followed
    talk (or the user's own configured shift) starting within the
    configured notice window. Runs independently of whether the app's own
    screen is open."""

    def __init__(self):
        super().__init__()
        self._task = None
        self._running = True
        self._notified_guids = set()

    def onStart(self, intent=None):
        self._running = True
        self._task = TaskManager.create_task(self._poll_loop())

    def onDestroy(self):
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()

    async def _poll_loop(self):
        while self._running:
            try:
                if storage.get_notifications_enabled():
                    window = storage.get_notify_minutes_before()
                    now = models.now_minutes()
                    self._check_upcoming(now, window)
                    self._check_shift(now, window)
            except Exception as e:
                logger.error("AgendaNotifyService: check failed: %s", e)
            await TaskManager.sleep_ms(POLL_INTERVAL_MS)

    def _check_upcoming(self, now, window):
        followed = storage.get_followed_guids()
        if not followed:
            return

        for raw in storage.get_cached_events():
            guid = raw.get("guid")
            if guid not in followed or guid in self._notified_guids:
                continue

            event = models.Event.from_dict(raw)
            minutes_until = event.start_minutes - now
            if 0 <= minutes_until <= window:
                self._notified_guids.add(guid)
                self._notify(event, minutes_until)

    def _check_shift(self, now, window):
        if not storage.get_shift_enabled():
            return
        shift_date = storage.get_shift_date()
        shift_start = storage.get_shift_start()
        if not shift_date or not shift_start:
            return

        guid = models.shift_guid_for_day(shift_date)
        if guid in self._notified_guids:
            return

        event = models.build_shift_event(shift_date, shift_start)
        minutes_until = event.start_minutes - now
        if 0 <= minutes_until <= window:
            self._notified_guids.add(guid)
            self._notify(event, minutes_until)

    def _notify(self, event, minutes_until):
        NotificationManager.notify(Notification(
            notification_id="fri3dagenda-%s" % event.guid,
            title="Start binnenkort: %s" % event.title,
            text="Om %s in %s (nog %d min)" % (event.start_str, event.room, minutes_until),
            priority=Notification.PRIORITY_HIGH,
            app_fullname="be.lim-it.fri3dagenda",
        ))
        logger.info("AgendaNotifyService: notified for %s", event.title)
