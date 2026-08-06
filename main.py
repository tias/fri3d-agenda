#test
import logging
import random
import ujson

import lvgl as lv
import mpos.ui
from mpos import Activity, DownloadManager, TaskManager, MposKeyboard, FontManager

import models
import storage

logger = logging.getLogger(__name__)


class Main(Activity):

    def __init__(self):
        super().__init__()
        self.events = []
        self.days = []
        self.selected_day = None
        self.followed = set()

        self.list_screen = None
        self.list_container = None
        self.day_tabs_container = None
        self.status_label = None
        # The status label shows self._status_text when non-empty (e.g.
        # "Synchroniseren...", error messages), and falls back to the last
        # successful sync time otherwise -- one label, so an idle "Laatst
        # gesync" line doesn't permanently eat a row of screen space.
        self._status_text = ""
        # Kept as plain instance state (not a widget) so a sync that happens
        # while the list screen isn't the visible one (auto-refresh in the
        # background, or triggered from another screen) still gets picked up
        # and shown the next time _refresh_list() runs.
        self._last_sync_display = ""
        self.detail_conflict_lbl = None
        self.last_opened_guid = None

        self.followed_screen = None
        self.followed_container = None

        self.new_items_container = None
        self.new_items_screen = None
        self.new_items_list_container = None
        self.new_items_btn = None

        self.settings_screen = None
        self._settings_draft = None

        self.volg_btn = None
        # Which top-bar button to re-focus the next time _refresh_list() runs,
        # e.g. after finish()'ing out of the "Nieuw"/"Volg" screen restores
        # focus to it, only for _rebuild_new_items_button() to immediately
        # destroy/recreate that same button and lose it again.
        self._pending_topbar_focus = None

        self.screensaver_screen = None
        self.screensaver_name_label = None
        self.screensaver_time_label = None
        self._screensaver_timer = None
        self._screensaver_name_ta = None
        self.screensaver_border_labels = []
        self._screensaver_border_phase = 0
        self._screensaver_anim_timer = None

        self._last_sync_minutes = None

        self.load_task = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def onCreate(self):
        self.followed = storage.get_followed_guids()
        self._load_cached_events()

        self.list_screen = self._build_list_screen()
        self.setContentView(self.list_screen)
        self._refresh_list()

        if not self.events:
            self.do_sync()

        # Runs for the whole lifetime of the app (not tied to any one screen),
        # checking LVGL's own input-inactivity clock — covers touch and
        # physical buttons/joystick alike, since both are registered as LVGL
        # input devices.
        self._screensaver_timer = lv.timer_create(self._screensaver_tick, 1000, None)

    def onResume(self, screen):
        super().onResume(screen)
        if screen is self.list_screen:
            self.followed = storage.get_followed_guids()
            self._refresh_list()
        elif screen is self.followed_screen:
            self.followed = storage.get_followed_guids()
            self._refresh_followed_list()
        elif screen is self.new_items_screen:
            self.followed = storage.get_followed_guids()
            self._refresh_new_items_list()

    def onPause(self, screen):
        super().onPause(screen)
        if self.load_task and not self.load_task.done():
            self.load_task.cancel()
            self.load_task = None

    def onBackPressed(self, screen):
        # The physical back button goes through here (back_screen() ->
        # finish_current_activity()) rather than through the on-screen
        # "< Terug" button's CLICKED handler, so it was bypassing
        # _save_settings_and_finish() and silently discarding the draft.
        if screen is self.settings_screen:
            self._save_settings_and_finish()
            return True
        if screen is self.screensaver_screen:
            self._dismiss_screensaver()
            return True
        return False

    # ------------------------------------------------------------------
    # Data loading
    # ------------------------------------------------------------------

    def _load_cached_events(self):
        cached = storage.get_cached_events()
        self.events = [models.Event.from_dict(d) for d in cached]
        self._recompute_days()

    def _recompute_days(self):
        seen = []
        for e in self.events:
            if e.day not in seen:
                seen.append(e.day)
        seen.sort()
        self.days = seen
        if self.selected_day not in self.days:
            self.selected_day = self.days[0] if self.days else None

    def do_sync(self):
        if self.load_task and not self.load_task.done():
            return
        self._set_status("Synchroniseren...")
        self.load_task = TaskManager.create_task(self._do_sync_async())

    async def _do_sync_async(self):
        url = storage.get_schedule_url()
        # Retry a few times with a short pause: re-entering the app after
        # having been backgrounded seems to leave the wifi connection in a
        # temporarily broken state (a device/OS-level quirk, not something
        # fixable from here) that appears to clear up on its own after a
        # few seconds — this just gives it that chance instead of failing
        # on the very first attempt.
        raw = None
        last_error = None
        for attempt in range(4):
            try:
                raw = await DownloadManager.download_url(url)
                break
            except Exception as e:
                last_error = e
                logger.warning("Sync attempt %d failed: %s", attempt + 1, e)
                if attempt < 3:
                    await TaskManager.sleep_ms(1500)

        if raw is None:
            logger.error("Sync failed after retries: %s", last_error)
            self.update_ui_threadsafe_if_foreground(self._set_status, "Sync mislukt, cache behouden")
            return

        try:
            data = ujson.loads(raw)
            events = models.parse_schedule(data)
        except Exception as e:
            logger.error("Parse failed: %s", e)
            self.update_ui_threadsafe_if_foreground(self._set_status, "Ongeldige data ontvangen")
            return

        # Only flag guids as "new" when this isn't the very first sync ever —
        # otherwise a fresh install would show its entire schedule as new.
        old_guids = {e.guid for e in self.events}
        if old_guids:
            fresh_guids = {e.guid for e in events if e.guid not in old_guids}
            if fresh_guids:
                now = models.now_minutes()
                storage.record_first_seen({g: now for g in fresh_guids})
        storage.prune_first_seen({e.guid for e in events})

        storage.set_cached_events([e.to_dict() for e in events])
        self.events = events
        self._recompute_days()
        self._last_sync_display = models.local_now_hhmm()
        self.update_ui_threadsafe_if_foreground(self._on_sync_done)

    def _recent_new_guids(self):
        first_seen = storage.get_first_seen_map()
        now = models.now_minutes()
        return {g for g, seen_at in first_seen.items() if now - seen_at < models.NEW_WINDOW_MINUTES}

    def _on_sync_done(self):
        self._set_status("")
        self._refresh_list()

    def _set_status(self, text):
        self._status_text = text
        self._refresh_status_label()

    def _update_last_sync_label(self):
        self._refresh_status_label()

    def _refresh_status_label(self):
        if not self.status_label:
            return
        if self._status_text:
            self.status_label.set_text(self._status_text)
        elif self._last_sync_display:
            self.status_label.set_text("Laatst gesync: %s" % self._last_sync_display)
        else:
            self.status_label.set_text("")

    # ------------------------------------------------------------------
    # List screen
    # ------------------------------------------------------------------

    def _build_list_screen(self):
        screen = lv.obj()
        screen.set_style_pad_all(0, lv.PART.MAIN)
        screen.set_flex_flow(lv.FLEX_FLOW.COLUMN)

        top_bar = lv.obj(screen)
        top_bar.set_width(lv.pct(100))
        top_bar.set_height(lv.SIZE_CONTENT)
        top_bar.set_style_pad_all(4, lv.PART.MAIN)
        top_bar.set_style_border_width(0, lv.PART.MAIN)
        top_bar.set_flex_flow(lv.FLEX_FLOW.ROW)

        self.day_tabs_container = lv.obj(top_bar)
        self.day_tabs_container.set_style_border_width(0, lv.PART.MAIN)
        self.day_tabs_container.set_style_pad_all(0, lv.PART.MAIN)
        self.day_tabs_container.set_style_pad_left(6, lv.PART.MAIN)
        self.day_tabs_container.set_flex_grow(1)
        self.day_tabs_container.set_height(lv.SIZE_CONTENT)
        self.day_tabs_container.set_flex_flow(lv.FLEX_FLOW.ROW)

        # Populated/emptied by _rebuild_new_items_button() — only visible
        # when a sync actually turned up new items.
        self.new_items_container = lv.obj(top_bar)
        self.new_items_container.set_style_border_width(0, lv.PART.MAIN)
        self.new_items_container.set_style_pad_all(0, lv.PART.MAIN)
        self.new_items_container.set_width(lv.SIZE_CONTENT)
        self.new_items_container.set_height(lv.SIZE_CONTENT)

        self.volg_btn = lv.button(top_bar)
        volg_lbl = lv.label(self.volg_btn)
        volg_lbl.set_text(lv.SYMBOL.EYE_OPEN)
        self.volg_btn.add_event_cb(lambda e: self._open_followed_list(), lv.EVENT.CLICKED, None)
        self._focus_highlight(self.volg_btn)

        sync_btn = lv.button(top_bar)
        sync_lbl = lv.label(sync_btn)
        sync_lbl.set_text(lv.SYMBOL.REFRESH)
        sync_btn.add_event_cb(lambda e: self.do_sync(), lv.EVENT.CLICKED, None)
        self._focus_highlight(sync_btn)

        settings_btn = lv.button(top_bar)
        settings_lbl = lv.label(settings_btn)
        settings_lbl.set_text(lv.SYMBOL.SETTINGS)
        settings_btn.add_event_cb(lambda e: self._open_settings(), lv.EVENT.CLICKED, None)
        self._focus_highlight(settings_btn)

        self.status_label = lv.label(screen)
        self.status_label.set_style_text_font(lv.font_montserrat_12, lv.PART.MAIN)
        self._refresh_status_label()

        self.list_container = lv.obj(screen)
        self.list_container.set_width(lv.pct(100))
        self.list_container.set_flex_grow(1)
        self.list_container.set_flex_flow(lv.FLEX_FLOW.COLUMN)
        self.list_container.set_style_border_width(0, lv.PART.MAIN)

        return screen

    def _events_with_shift(self):
        """self.events plus the user's own shift (if configured), as a plain
        Event, so conflict-detection needs no special-casing for it."""
        if storage.get_shift_enabled():
            shift_date = storage.get_shift_date()
            if shift_date:
                return self.events + [models.build_shift_event(shift_date, storage.get_shift_start())]
        return self.events

    def _followed_with_shift(self):
        followed = set(self.followed)
        if storage.get_shift_enabled():
            shift_date = storage.get_shift_date()
            if shift_date:
                followed.add(models.shift_guid_for_day(shift_date))
        return followed

    def _refresh_list(self):
        self._update_last_sync_label()
        self._rebuild_day_tabs()
        self._rebuild_new_items_button()

        if self._pending_topbar_focus == "volg" and self.volg_btn:
            lv.group_focus_obj(self.volg_btn)
        elif self._pending_topbar_focus == "new" and self.new_items_btn:
            lv.group_focus_obj(self.new_items_btn)
        self._pending_topbar_focus = None

        self.list_container.clean()

        if not self.selected_day:
            lbl = lv.label(self.list_container)
            lbl.set_text("Nog geen agenda geladen.\nDruk op Sync.")
            return

        day_events = [e for e in self.events if e.day == self.selected_day]
        day_events.sort(key=lambda e: e.start_minutes)
        conflict_guids = models.conflicting_guids(self._events_with_shift(), self._followed_with_shift())
        new_guids = self._recent_new_guids()

        selected_row = None
        for e in day_events:
            row = self._build_event_row(
                self.list_container, e, e.guid in self.followed, e.guid in conflict_guids, e.guid in new_guids)
            if e.guid == self.last_opened_guid:
                selected_row = row

        # Rows are torn down and rebuilt every refresh, so returning from the
        # detail screen would otherwise leave the joystick focus on whatever
        # the framework happens to fall back to. Put it back on the talk the
        # user just came from.
        if selected_row:
            lv.group_focus_obj(selected_row)

    def _rebuild_day_tabs(self):
        self.day_tabs_container.clean()
        selected_btn = None
        for day in self.days:
            btn = lv.button(self.day_tabs_container)
            btn.set_style_pad_all(4, lv.PART.MAIN)
            lbl = lv.label(btn)
            lbl.set_text(day[8:10])
            if day == self.selected_day:
                btn.set_style_bg_color(lv.palette_main(lv.PALETTE.BLUE), lv.PART.MAIN)
                selected_btn = btn
            btn.add_event_cb(lambda e, d=day: self._select_day(d), lv.EVENT.CLICKED, None)
            self._focus_highlight(btn)

        # The old (focused) button was just destroyed by .clean() above, so the
        # framework's focus group would otherwise fall back to some other
        # widget (e.g. the Sync button). Re-focus the day button that replaced it.
        if selected_btn:
            lv.group_focus_obj(selected_btn)

    def _select_day(self, day):
        self.selected_day = day
        self._refresh_list()

    def _rebuild_new_items_button(self):
        self.new_items_container.clean()
        self.new_items_btn = None
        new_guids = self._recent_new_guids()
        if not new_guids:
            return
        btn = lv.button(self.new_items_container)
        lbl = lv.label(btn)
        lbl.set_text(lv.SYMBOL.BELL)
        btn.add_event_cb(lambda e: self._open_new_items_list(), lv.EVENT.CLICKED, None)
        self._focus_highlight(btn)
        self.new_items_btn = btn

    # ------------------------------------------------------------------
    # Followed-events screen
    # ------------------------------------------------------------------

    def _open_followed_list(self):
        self._pending_topbar_focus = "volg"
        mpos.ui.save_and_clear_current_focusgroup()
        screen = self._build_followed_screen()
        self.followed_screen = screen
        self.setContentView(screen)

    def _build_followed_screen(self):
        screen = lv.obj()
        screen.set_style_pad_all(0, lv.PART.MAIN)
        screen.set_flex_flow(lv.FLEX_FLOW.COLUMN)

        top_bar = lv.obj(screen)
        top_bar.set_width(lv.pct(100))
        top_bar.set_height(lv.SIZE_CONTENT)
        top_bar.set_style_pad_all(4, lv.PART.MAIN)
        top_bar.set_style_border_width(0, lv.PART.MAIN)
        top_bar.set_flex_flow(lv.FLEX_FLOW.ROW)
        top_bar.set_style_flex_cross_place(lv.FLEX_ALIGN.CENTER, lv.PART.MAIN)

        back_btn = lv.button(top_bar)
        back_lbl = lv.label(back_btn)
        back_lbl.set_text("< Terug")
        back_btn.add_event_cb(lambda e: self.finish(), lv.EVENT.CLICKED, None)
        mpos.ui.add_focus_highlight(back_btn)

        title_lbl = lv.label(top_bar)
        title_lbl.set_text("Gevolgde events")
        title_lbl.set_style_pad_left(10, lv.PART.MAIN)
        title_lbl.set_style_text_font(lv.font_montserrat_16, lv.PART.MAIN)

        self.followed_container = lv.obj(screen)
        self.followed_container.set_width(lv.pct(100))
        self.followed_container.set_flex_grow(1)
        self.followed_container.set_flex_flow(lv.FLEX_FLOW.COLUMN)
        self.followed_container.set_style_border_width(0, lv.PART.MAIN)

        self._refresh_followed_list()
        return screen

    def _refresh_followed_list(self):
        self.followed_container.clean()

        followed_events = [e for e in self.events if e.guid in self.followed]
        followed_events.sort(key=lambda e: e.start_minutes)
        conflict_guids = models.conflicting_guids(self._events_with_shift(), self._followed_with_shift())
        new_guids = self._recent_new_guids()

        if not followed_events:
            lbl = lv.label(self.followed_container)
            lbl.set_text("Je volgt nog geen events.")
            return

        selected_row = None
        for e in followed_events:
            row = self._build_event_row(
                self.followed_container, e, True, e.guid in conflict_guids, e.guid in new_guids)
            if e.guid == self.last_opened_guid:
                selected_row = row

        # Same reasoning as _refresh_list(): rows are rebuilt from scratch, so
        # restore joystick focus to the talk the user just came back from.
        if selected_row:
            lv.group_focus_obj(selected_row)

    # ------------------------------------------------------------------
    # New-items screen
    # ------------------------------------------------------------------

    def _open_new_items_list(self):
        self._pending_topbar_focus = "new"
        mpos.ui.save_and_clear_current_focusgroup()
        screen = self._build_new_items_screen()
        self.new_items_screen = screen
        self.setContentView(screen)

    def _build_new_items_screen(self):
        screen = lv.obj()
        screen.set_style_pad_all(0, lv.PART.MAIN)
        screen.set_flex_flow(lv.FLEX_FLOW.COLUMN)

        top_bar = lv.obj(screen)
        top_bar.set_width(lv.pct(100))
        top_bar.set_height(lv.SIZE_CONTENT)
        top_bar.set_style_pad_all(4, lv.PART.MAIN)
        top_bar.set_style_border_width(0, lv.PART.MAIN)
        top_bar.set_flex_flow(lv.FLEX_FLOW.ROW)
        top_bar.set_style_flex_cross_place(lv.FLEX_ALIGN.CENTER, lv.PART.MAIN)

        back_btn = lv.button(top_bar)
        back_lbl = lv.label(back_btn)
        back_lbl.set_text("< Terug")
        back_btn.add_event_cb(lambda e: self.finish(), lv.EVENT.CLICKED, None)
        mpos.ui.add_focus_highlight(back_btn)

        title_lbl = lv.label(top_bar)
        title_lbl.set_text("Nieuwe events")
        title_lbl.set_style_pad_left(10, lv.PART.MAIN)
        title_lbl.set_style_text_font(lv.font_montserrat_16, lv.PART.MAIN)

        self.new_items_list_container = lv.obj(screen)
        self.new_items_list_container.set_width(lv.pct(100))
        self.new_items_list_container.set_flex_grow(1)
        self.new_items_list_container.set_flex_flow(lv.FLEX_FLOW.COLUMN)
        self.new_items_list_container.set_style_border_width(0, lv.PART.MAIN)

        self._refresh_new_items_list()
        return screen

    def _refresh_new_items_list(self):
        self.new_items_list_container.clean()

        new_guids = self._recent_new_guids()
        new_events = [e for e in self.events if e.guid in new_guids]
        new_events.sort(key=lambda e: e.start_minutes)
        conflict_guids = models.conflicting_guids(self._events_with_shift(), self._followed_with_shift())

        if not new_events:
            lbl = lv.label(self.new_items_list_container)
            lbl.set_text("Geen nieuwe items meer.")
            return

        selected_row = None
        for e in new_events:
            row = self._build_event_row(
                self.new_items_list_container, e, e.guid in self.followed, e.guid in conflict_guids, True)
            if e.guid == self.last_opened_guid:
                selected_row = row

        if selected_row:
            lv.group_focus_obj(selected_row)

    # ------------------------------------------------------------------
    # Settings screen
    # ------------------------------------------------------------------

    def _open_settings(self):
        # Buffered in memory and only written to flash once, when "Terug" is
        # pressed (_save_settings_and_finish) — a commit() per -/+ tap was a
        # flash write each time and made the screen feel sluggish.
        default_shift_date = self.days[0] if self.days else ""
        current_shift_date = storage.get_shift_date()
        if current_shift_date not in self.days:
            current_shift_date = default_shift_date
        self._settings_draft = {
            "notifications_enabled": storage.get_notifications_enabled(),
            "notify_minutes_before": storage.get_notify_minutes_before(),
            "shift_enabled": storage.get_shift_enabled(),
            "shift_date": current_shift_date,
            "shift_start": storage.get_shift_start(),
            "screensaver_enabled": storage.get_screensaver_enabled(),
            "screensaver_idle_seconds": storage.get_screensaver_idle_seconds(),
            "screensaver_mode": storage.get_screensaver_mode(),
            "screensaver_name_scale": storage.get_screensaver_name_scale(),
            "screensaver_animation": storage.get_screensaver_animation(),
            "screensaver_name": storage.get_screensaver_name(),
            "auto_refresh_enabled": storage.get_auto_refresh_enabled(),
            "auto_refresh_minutes": storage.get_auto_refresh_minutes(),
        }
        self._screensaver_name_ta = None

        mpos.ui.save_and_clear_current_focusgroup()
        screen = self._build_settings_screen()
        self.settings_screen = screen
        self.setContentView(screen)

    def _save_settings_and_finish(self):
        # Only the name textarea isn't kept in sync with the draft on every
        # keystroke — pull its current value in now, but only for a real
        # save (a reset already put the final "" directly into the draft).
        if self._screensaver_name_ta is not None:
            self._settings_draft["screensaver_name"] = self._screensaver_name_ta.get_text()
        self._persist_settings_and_finish()

    def _persist_settings_and_finish(self):
        d = self._settings_draft
        storage.save_settings(
            d["notifications_enabled"], d["notify_minutes_before"],
            d["shift_enabled"], d["shift_date"], d["shift_start"],
            d["screensaver_enabled"], d["screensaver_idle_seconds"],
            d["screensaver_mode"], d["screensaver_name_scale"], d["screensaver_animation"],
            d["auto_refresh_enabled"], d["auto_refresh_minutes"])
        storage.set_screensaver_name(d["screensaver_name"])
        self.finish()

    def _confirm_reset_settings(self):
        mbox = lv.msgbox()
        mbox.set_width(lv.pct(75))
        mbox.add_title("Reset instellingen")
        mbox.add_text("Alle instellingen terugzetten naar standaard?")

        yes_btn = mbox.add_footer_button("Ja")
        yes_btn.add_event_cb(lambda e, m=mbox: self._do_reset_settings(m), lv.EVENT.CLICKED, None)
        no_btn = mbox.add_footer_button("Nee")
        no_btn.add_event_cb(lambda e, m=mbox: m.close(), lv.EVENT.CLICKED, None)

    def _do_reset_settings(self, mbox):
        mbox.close()
        # Matches the constructor defaults in storage.py, so this is exactly
        # what a fresh install would have.
        self._settings_draft = {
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
            "screensaver_name": "",
            "auto_refresh_enabled": False,
            "auto_refresh_minutes": 30,
        }
        storage.clear_followed()
        self.followed = set()
        # Skip _save_settings_and_finish()'s textarea read — we just set the
        # final "" directly above, and the textarea is about to be destroyed
        # anyway once this screen closes.
        self._persist_settings_and_finish()

    def _build_settings_screen(self):
        screen = lv.obj()
        screen.set_flex_flow(lv.FLEX_FLOW.COLUMN)
        screen.set_style_pad_all(8, lv.PART.MAIN)

        top_bar = lv.obj(screen)
        top_bar.set_width(lv.pct(100))
        top_bar.set_height(lv.SIZE_CONTENT)
        top_bar.set_style_pad_all(0, lv.PART.MAIN)
        top_bar.set_style_border_width(0, lv.PART.MAIN)
        top_bar.set_flex_flow(lv.FLEX_FLOW.ROW)
        top_bar.set_style_flex_cross_place(lv.FLEX_ALIGN.CENTER, lv.PART.MAIN)

        back_btn = lv.button(top_bar)
        back_lbl = lv.label(back_btn)
        back_lbl.set_text("< Terug")
        back_btn.add_event_cb(lambda e: self._save_settings_and_finish(), lv.EVENT.CLICKED, None)
        mpos.ui.add_focus_highlight(back_btn)

        title_lbl = lv.label(top_bar)
        title_lbl.set_text("Instellingen")
        title_lbl.set_style_pad_left(10, lv.PART.MAIN)
        title_lbl.set_style_text_font(lv.font_montserrat_16, lv.PART.MAIN)

        # --- Notifications on/off ---
        notif_row = self._settings_row(screen)
        notif_lbl = lv.label(notif_row)
        notif_lbl.set_text("Notificaties")
        notif_lbl.align(lv.ALIGN.LEFT_MID, 0, 0)

        notif_btn = lv.button(notif_row)
        notif_btn.align(lv.ALIGN.RIGHT_MID, 0, 0)
        notif_btn_lbl = lv.label(notif_btn)
        self._set_onoff_text(notif_btn_lbl, self._settings_draft["notifications_enabled"])
        notif_btn.add_event_cb(
            lambda e, lbl=notif_btn_lbl: self._toggle_draft("notifications_enabled", lbl), lv.EVENT.CLICKED, None)
        mpos.ui.add_focus_highlight(notif_btn)

        # --- Minutes before ---
        self._build_stepper_row(
            screen, "Melding vooraf (min)", str(self._settings_draft["notify_minutes_before"]),
            lambda lbl: self._step_notify_minutes(-1, lbl),
            lambda lbl: self._step_notify_minutes(1, lbl))

        # --- Auto-refresh on/off ---
        refresh_row = self._settings_row(screen)
        refresh_lbl = lv.label(refresh_row)
        refresh_lbl.set_text("Auto-sync")
        refresh_lbl.align(lv.ALIGN.LEFT_MID, 0, 0)

        refresh_btn = lv.button(refresh_row)
        refresh_btn.align(lv.ALIGN.RIGHT_MID, 0, 0)
        refresh_btn_lbl = lv.label(refresh_btn)
        self._set_onoff_text(refresh_btn_lbl, self._settings_draft["auto_refresh_enabled"])
        refresh_btn.add_event_cb(
            lambda e, lbl=refresh_btn_lbl: self._toggle_draft("auto_refresh_enabled", lbl), lv.EVENT.CLICKED, None)
        mpos.ui.add_focus_highlight(refresh_btn)

        # --- Auto-refresh interval ---
        self._build_stepper_row(
            screen, "Auto-sync (min)", str(self._settings_draft["auto_refresh_minutes"]),
            lambda lbl: self._step_auto_refresh_minutes(-5, lbl),
            lambda lbl: self._step_auto_refresh_minutes(5, lbl))

        # --- Shift on/off ---
        shift_row = self._settings_row(screen)
        shift_lbl = lv.label(shift_row)
        shift_lbl.set_text("Eigen shift (2u)")
        shift_lbl.align(lv.ALIGN.LEFT_MID, 0, 0)

        shift_btn = lv.button(shift_row)
        shift_btn.align(lv.ALIGN.RIGHT_MID, 0, 0)
        shift_btn_lbl = lv.label(shift_btn)
        self._set_onoff_text(shift_btn_lbl, self._settings_draft["shift_enabled"])
        shift_btn.add_event_cb(
            lambda e, lbl=shift_btn_lbl: self._toggle_draft("shift_enabled", lbl), lv.EVENT.CLICKED, None)
        mpos.ui.add_focus_highlight(shift_btn)

        # --- Shift date/time (only meaningful once a schedule is loaded) ---
        if not self.days:
            hint_lbl = lv.label(screen)
            hint_lbl.set_style_pad_top(10, lv.PART.MAIN)
            hint_lbl.set_long_mode(lv.label.LONG_MODE.WRAP)
            hint_lbl.set_width(lv.pct(95))
            hint_lbl.set_text("Sync eerst de agenda om een shift-datum te kunnen kiezen.")
        else:
            self._build_stepper_row(
                screen, "Shift dag", self._settings_draft["shift_date"],
                lambda lbl: self._step_shift_day(-1, lbl),
                lambda lbl: self._step_shift_day(1, lbl))

            cur_h, cur_m = self._settings_draft["shift_start"].split(":")
            self._build_stepper_row(
                screen, "Shift start uur", cur_h,
                lambda lbl: self._step_shift_hour(-1, lbl),
                lambda lbl: self._step_shift_hour(1, lbl))
            self._build_stepper_row(
                screen, "Shift start minuut", cur_m,
                lambda lbl: self._step_shift_minute(-1, lbl),
                lambda lbl: self._step_shift_minute(1, lbl))

        # --- Screensaver on/off ---
        ss_row = self._settings_row(screen)
        ss_row.set_style_pad_top(20, lv.PART.MAIN)
        ss_lbl = lv.label(ss_row)
        ss_lbl.set_text("Screensaver")
        ss_lbl.align(lv.ALIGN.LEFT_MID, 0, 0)

        ss_btn = lv.button(ss_row)
        ss_btn.align(lv.ALIGN.RIGHT_MID, 0, 0)
        ss_btn_lbl = lv.label(ss_btn)
        self._set_onoff_text(ss_btn_lbl, self._settings_draft["screensaver_enabled"])
        ss_btn.add_event_cb(
            lambda e, lbl=ss_btn_lbl: self._toggle_draft("screensaver_enabled", lbl), lv.EVENT.CLICKED, None)
        mpos.ui.add_focus_highlight(ss_btn)

        # --- Screensaver idle time ---
        self._build_stepper_row(
            screen, "Screensaver na (sec)", str(self._settings_draft["screensaver_idle_seconds"]),
            lambda lbl: self._step_screensaver_idle(-5, lbl),
            lambda lbl: self._step_screensaver_idle(5, lbl))

        # --- Screensaver mode: clock or name ---
        self._build_stepper_row(
            screen, "Screensaver toont", self._settings_draft["screensaver_mode"].replace("_", " "),
            lambda lbl: self._step_screensaver_mode(-1, lbl),
            lambda lbl: self._step_screensaver_mode(1, lbl))

        # --- Screensaver name size ---
        self._build_stepper_row(
            screen, "Naam grootte (%)", str(self._settings_draft["screensaver_name_scale"]),
            lambda lbl: self._step_screensaver_name_scale(-50, lbl),
            lambda lbl: self._step_screensaver_name_scale(50, lbl))

        # --- Screensaver border animation ---
        self._build_stepper_row(
            screen, "Rand-animatie", self._settings_draft["screensaver_animation"],
            lambda lbl: self._step_screensaver_animation(-1, lbl),
            lambda lbl: self._step_screensaver_animation(1, lbl))

        # --- Screensaver name (only relevant in "naam" mode, but always
        # editable so it's ready whenever that mode gets picked) ---
        name_row = self._settings_row(screen)
        name_lbl = lv.label(name_row)
        name_lbl.set_text("Naam")
        name_lbl.align(lv.ALIGN.LEFT_MID, 0, 0)

        name_ta = lv.textarea(name_row)
        name_ta.set_width(150)
        name_ta.set_height(36)
        name_ta.set_one_line(True)
        name_ta.set_text(self._settings_draft["screensaver_name"])
        name_ta.align(lv.ALIGN.RIGHT_MID, 0, 0)
        self._focus_highlight(name_ta)
        self._screensaver_name_ta = name_ta

        keyboard = MposKeyboard(screen)
        keyboard.set_textarea(name_ta)
        keyboard.add_flag(lv.obj.FLAG.HIDDEN)

        # --- Reset ---
        reset_row = self._settings_row(screen)
        reset_row.set_style_pad_top(20, lv.PART.MAIN)
        reset_btn = lv.button(reset_row)
        reset_lbl = lv.label(reset_btn)
        reset_lbl.set_text("Reset instellingen")
        reset_btn.add_event_cb(lambda e: self._confirm_reset_settings(), lv.EVENT.CLICKED, None)
        mpos.ui.add_focus_highlight(reset_btn)

        return screen

    def _settings_row(self, parent):
        row = lv.obj(parent)
        row.set_width(lv.pct(100))
        row.set_height(lv.SIZE_CONTENT)
        row.set_style_border_width(0, lv.PART.MAIN)
        row.set_style_pad_top(10, lv.PART.MAIN)
        return row

    def _build_stepper_row(self, parent, label_text, initial_value_text, on_prev, on_next):
        # A -/+ button pair instead of a dropdown: like lv.switch earlier, an
        # lv.dropdown is an "editable" widget on this hardware's joystick
        # focus-group, and simply landing focus on it opens it — a plain
        # button only ever reacts to a real CLICKED event.
        row = lv.obj(parent)
        row.set_width(lv.pct(100))
        row.set_height(lv.SIZE_CONTENT)
        row.set_style_border_width(0, lv.PART.MAIN)
        row.set_style_pad_top(10, lv.PART.MAIN)
        row.set_flex_flow(lv.FLEX_FLOW.ROW)
        row.set_style_flex_cross_place(lv.FLEX_ALIGN.CENTER, lv.PART.MAIN)

        lbl = lv.label(row)
        lbl.set_text(label_text)
        lbl.set_flex_grow(1)

        prev_btn = lv.button(row)
        prev_btn.set_style_pad_all(4, lv.PART.MAIN)
        prev_lbl = lv.label(prev_btn)
        prev_lbl.set_text(lv.SYMBOL.LEFT)
        mpos.ui.add_focus_highlight(prev_btn)

        value_lbl = lv.label(row)
        value_lbl.set_style_pad_hor(8, lv.PART.MAIN)
        value_lbl.set_text(initial_value_text)

        next_btn = lv.button(row)
        next_btn.set_style_pad_all(4, lv.PART.MAIN)
        next_lbl = lv.label(next_btn)
        next_lbl.set_text(lv.SYMBOL.RIGHT)
        mpos.ui.add_focus_highlight(next_btn)

        prev_btn.add_event_cb(lambda e, lbl=value_lbl: on_prev(lbl), lv.EVENT.CLICKED, None)
        next_btn.add_event_cb(lambda e, lbl=value_lbl: on_next(lbl), lv.EVENT.CLICKED, None)

        return row

    def _step_notify_minutes(self, delta, value_lbl):
        new_val = max(5, min(120, self._settings_draft["notify_minutes_before"] + delta))
        self._settings_draft["notify_minutes_before"] = new_val
        value_lbl.set_text(str(new_val))

    def _step_auto_refresh_minutes(self, delta, value_lbl):
        new_val = max(5, min(360, self._settings_draft["auto_refresh_minutes"] + delta))
        self._settings_draft["auto_refresh_minutes"] = new_val
        value_lbl.set_text(str(new_val))

    def _step_shift_day(self, delta, value_lbl):
        if not self.days:
            return
        current = self._settings_draft["shift_date"]
        idx = self.days.index(current) if current in self.days else 0
        new_day = self.days[(idx + delta) % len(self.days)]
        self._settings_draft["shift_date"] = new_day
        value_lbl.set_text(new_day)

    def _step_shift_hour(self, delta, value_lbl):
        h_str, m_str = self._settings_draft["shift_start"].split(":")
        h = (int(h_str) + delta) % 24
        self._settings_draft["shift_start"] = "%02d:%s" % (h, m_str)
        value_lbl.set_text("%02d" % h)

    def _step_shift_minute(self, delta, value_lbl):
        steps = (0, 15, 30, 45)
        h_str, m_str = self._settings_draft["shift_start"].split(":")
        idx = steps.index(int(m_str)) if int(m_str) in steps else 0
        m = steps[(idx + delta) % len(steps)]
        self._settings_draft["shift_start"] = "%s:%02d" % (h_str, m)
        value_lbl.set_text("%02d" % m)

    def _step_screensaver_idle(self, delta, value_lbl):
        new_val = max(5, min(600, self._settings_draft["screensaver_idle_seconds"] + delta))
        self._settings_draft["screensaver_idle_seconds"] = new_val
        value_lbl.set_text(str(new_val))

    def _step_screensaver_mode(self, delta, value_lbl):
        modes = ("tijd", "naam", "tijd_en_naam")
        current = self._settings_draft["screensaver_mode"]
        idx = modes.index(current) if current in modes else 0
        new_mode = modes[(idx + delta) % len(modes)]
        self._settings_draft["screensaver_mode"] = new_mode
        value_lbl.set_text(new_mode.replace("_", " "))

    def _step_screensaver_name_scale(self, delta, value_lbl):
        new_val = max(100, min(800, self._settings_draft["screensaver_name_scale"] + delta))
        self._settings_draft["screensaver_name_scale"] = new_val
        value_lbl.set_text(str(new_val))

    def _step_screensaver_animation(self, delta, value_lbl):
        animations = ("geen", "komeet", "twinkel", "hartjes", "regenboog")
        current = self._settings_draft["screensaver_animation"]
        idx = animations.index(current) if current in animations else 0
        new_anim = animations[(idx + delta) % len(animations)]
        self._settings_draft["screensaver_animation"] = new_anim
        value_lbl.set_text(new_anim)

    def _set_onoff_text(self, lbl, enabled):
        lbl.set_text("Aan" if enabled else "Uit")

    def _toggle_draft(self, key, lbl):
        new_val = not self._settings_draft[key]
        self._settings_draft[key] = new_val
        self._set_onoff_text(lbl, new_val)

    def _focus_highlight(self, widget):
        # Thick, high-contrast border used everywhere in this app (day tabs,
        # top-bar buttons, event rows) — the default 1px theme-color border
        # is too subtle, especially against colored backgrounds (green/red
        # rows, the selected day tab's blue).
        mpos.ui.add_focus_highlight(widget, width=4, color=lv.color_hex(0xffff00))

    # ------------------------------------------------------------------
    # Screensaver
    # ------------------------------------------------------------------

    def _check_auto_refresh(self):
        if not storage.get_auto_refresh_enabled():
            return
        now = models.now_minutes()
        if self._last_sync_minutes is None:
            self._last_sync_minutes = now
            return
        interval = storage.get_auto_refresh_minutes()
        if now - self._last_sync_minutes >= interval:
            self._last_sync_minutes = now
            self.do_sync()

    def _screensaver_tick(self, timer):
        # Piggybacking auto-refresh onto this already-existing 1s timer
        # instead of creating a second one. Runs regardless of foreground
        # state, unlike the screensaver below it — keeping the cache fresh
        # shouldn't depend on this app currently being on-screen.
        self._check_auto_refresh()

        if not self.has_foreground():
            return
        try:
            disp = lv.display_get_default()
            inactive_ms = disp.get_inactive_time() if disp else 0
        except Exception as e:
            logger.error("Screensaver: get_inactive_time failed: %s", e)
            return

        if self.screensaver_screen is not None:
            # A tick interval's worth of near-zero inactivity means real
            # input happened since the last check — dismiss back to whatever
            # screen was showing before.
            if inactive_ms < 1000:
                self._dismiss_screensaver()
            else:
                self._refresh_screensaver_content()
            return

        if not storage.get_screensaver_enabled():
            return
        threshold_ms = storage.get_screensaver_idle_seconds() * 1000
        if inactive_ms >= threshold_ms:
            self._show_screensaver()

    def _show_screensaver(self):
        mpos.ui.save_and_clear_current_focusgroup()
        screen = self._build_screensaver_screen()
        self.screensaver_screen = screen
        self.setContentView(screen)
        self._screensaver_border_phase = 0
        self._screensaver_anim_timer = lv.timer_create(self._screensaver_anim_tick, 150, None)

    def _dismiss_screensaver(self):
        if self._screensaver_anim_timer:
            self._screensaver_anim_timer.delete()
            self._screensaver_anim_timer = None
        self.screensaver_screen = None
        self.screensaver_name_label = None
        self.screensaver_time_label = None
        self.screensaver_border_labels = []
        self.finish()

    def _build_screensaver_screen(self):
        screen = lv.obj()
        screen.set_style_bg_color(lv.color_hex(0x000000), lv.PART.MAIN)
        screen.set_style_border_width(0, lv.PART.MAIN)
        # A border star sitting even 1px past the edge makes LVGL think the
        # screen's content overflows and shows a scrollbar — this is a
        # purely decorative fixed display, so just disable scrolling outright.
        screen.remove_flag(lv.obj.FLAG.SCROLLABLE)
        screen.set_flex_flow(lv.FLEX_FLOW.COLUMN)
        screen.set_style_flex_main_place(lv.FLEX_ALIGN.CENTER, lv.PART.MAIN)
        screen.set_style_flex_cross_place(lv.FLEX_ALIGN.CENTER, lv.PART.MAIN)

        self._build_screensaver_border(screen)

        # 28 is the largest built-in font this firmware ships — there's no
        # dynamic "fit text to screen" scaling available, so that's as big as
        # either label gets without bundling a custom TTF.
        self.screensaver_name_label = lv.label(screen)
        self.screensaver_name_label.set_style_text_color(lv.color_hex(0xffffff), lv.PART.MAIN)
        self.screensaver_name_label.set_long_mode(lv.label.LONG_MODE.WRAP)
        self.screensaver_name_label.set_width(lv.pct(90))
        self.screensaver_name_label.set_style_text_align(lv.TEXT_ALIGN.CENTER, lv.PART.MAIN)
        # Nudge right without disturbing the flex-centered layout box itself.
        self.screensaver_name_label.set_style_translate_x(10, lv.PART.MAIN)

        self.screensaver_time_label = lv.label(screen)
        self.screensaver_time_label.set_style_text_color(lv.color_hex(0xffffff), lv.PART.MAIN)
        # Nudge right, same trick as the name label above.
        self.screensaver_time_label.set_style_translate_x(10, lv.PART.MAIN)
        # Fixed width (not auto/content-sized) so get_width() in
        # _set_screensaver_pivot() returns this exact value immediately,
        # instead of possibly 0 before the auto-size layout pass has run —
        # that 0-width read is what made the pivot land at the left edge
        # instead of the center, so the scaled text only grew rightward.
        self.screensaver_time_label.set_width(lv.pct(90))
        self.screensaver_time_label.set_style_text_align(lv.TEXT_ALIGN.CENTER, lv.PART.MAIN)

        self._refresh_screensaver_content()
        return screen

    def _refresh_screensaver_content(self):
        if self.screensaver_name_label is None:
            return

        upside_down = self._is_upside_down()
        if upside_down:
            # Force clock-only, regardless of the configured mode.
            show_name = False
            show_time = True
        else:
            mode = storage.get_screensaver_mode()
            show_name = mode in ("naam", "tijd_en_naam")
            show_time = mode in ("tijd", "tijd_en_naam")
        both = show_name and show_time

        if show_name:
            name = storage.get_screensaver_name()
            self.screensaver_name_label.set_text(name if name else "(geen naam ingesteld)")
            self.screensaver_name_label.remove_flag(lv.obj.FLAG.HIDDEN)
            self.screensaver_name_label.set_style_text_font(lv.font_montserrat_28, lv.PART.MAIN)
            name_scale_pct = storage.get_screensaver_name_scale()
            self._apply_screensaver_scale(self.screensaver_name_label, name_scale_pct * 256 // 100)
        else:
            self.screensaver_name_label.add_flag(lv.obj.FLAG.HIDDEN)

        if show_time:
            self.screensaver_time_label.set_text(models.local_now_hhmm())
            self.screensaver_time_label.remove_flag(lv.obj.FLAG.HIDDEN)
            # Smaller when paired with the name, full-size when it's the only thing shown.
            font = lv.font_montserrat_20 if both else lv.font_montserrat_28
            self.screensaver_time_label.set_style_text_font(font, lv.PART.MAIN)
            # Pulled well down, away from the name, only when showing both.
            # This has to be a pure visual translate, not pad_top: padding
            # grows the flex item's layout box, which then shifts the whole
            # centered (name+time) block upward as a side effect, dragging
            # the name up with it. translate_y moves it after layout, so the
            # name's own centering is undisturbed.
            self.screensaver_time_label.set_style_translate_y(40 if both else 0, lv.PART.MAIN)
            # Always set explicitly (never skipped) — leaving a previous
            # state's scale in place (e.g. 400% from upside-down) is exactly
            # what caused it to look "stuck big" after flipping back.
            if both:
                scale = 256  # 100% - the smaller font alone is enough here
            else:
                # 400% when upside-down (forced clock-only, needs to read
                # large from across a room); back to the normal 200% otherwise.
                scale = 1024 if upside_down else 512
            self._apply_screensaver_scale(self.screensaver_time_label, scale)
            self._apply_screensaver_rotation(self.screensaver_time_label, 1800 if upside_down else 0)
        else:
            self.screensaver_time_label.add_flag(lv.obj.FLAG.HIDDEN)

    # Calibrated on-device via the REPL: right-side-up reads ax ~ -9.8,
    # upside-down reads ax ~ +9.4 — gravity is on the X axis for this board's
    # IMU mounting, not Y.
    _UPSIDE_DOWN_THRESHOLD = 5.0  # m/s^2

    def _is_upside_down(self):
        try:
            from mpos import SensorManager
            if not SensorManager.is_available():
                return False
            accel = SensorManager.get_default_sensor(SensorManager.TYPE_ACCELEROMETER)
            if accel is None:
                return False
            ax, ay, az = SensorManager.read_sensor_once(accel)
            return ax > self._UPSIDE_DOWN_THRESHOLD
        except Exception as e:
            logger.warning("Screensaver: orientation read failed: %s", e)
            return False

    _BORDER_SPACING = 30
    _BORDER_COMET_LEN = 5
    _BORDER_DIM_COLOR = lv.color_hex(0x333333)
    _BORDER_BRIGHT_COLOR = lv.color_hex(0xffcc00)
    _BORDER_HEART_COLOR = lv.color_hex(0xff3366)
    _BORDER_RAINBOW_COLORS = (
        lv.color_hex(0xff0000),
        lv.color_hex(0xff8800),
        lv.color_hex(0xffee00),
        lv.color_hex(0x00cc44),
        lv.color_hex(0x00bbff),
        lv.color_hex(0x3355ff),
        lv.color_hex(0xaa00ff),
    )

    def _perimeter_positions(self, w, h, margin, mark_size, spacing):
        # Walk the rectangle's perimeter in exactly N equal-length steps
        # (N chosen so the step size stays close to `spacing`), instead of
        # tiling each of the 4 edges independently from its own corner —
        # that left an inconsistent (sometimes double-wide) gap wherever two
        # edges' independent tilings didn't happen to line up at a corner.
        #
        # The right/bottom side of the walked rectangle is inset by an extra
        # mark_size: set_pos() anchors a label's top-LEFT corner, so a point
        # sitting exactly on the true edge would render past it. Baking that
        # inset into the rectangle itself (rather than nudging individual
        # points afterwards, which was tried and broke the uniform spacing
        # right at the corners) keeps every step exactly `spacing` apart.
        x0, y0 = margin, margin
        x1, y1 = w - margin - mark_size, margin
        x2, y2 = w - margin - mark_size, h - margin - mark_size
        x3, y3 = margin, h - margin - mark_size

        top_len = x1 - x0
        right_len = y2 - y1
        bottom_len = x1 - x3
        left_len = y3 - y0
        perimeter = top_len + right_len + bottom_len + left_len
        if perimeter <= 0:
            return []

        n = max(4, int(perimeter // spacing))
        step = perimeter / n

        positions = []
        d = 0.0
        for _ in range(n):
            pos = d % perimeter
            if pos < top_len:
                positions.append((x0 + pos, y0))
            elif pos < top_len + right_len:
                positions.append((x1, y1 + (pos - top_len)))
            elif pos < top_len + right_len + bottom_len:
                positions.append((x1 - (pos - top_len - right_len), y2))
            else:
                positions.append((x0, y2 - (pos - top_len - right_len - bottom_len)))
            d += step
        return [(int(px), int(py)) for (px, py) in positions]

    def _build_screensaver_border(self, screen):
        # A ring of little marks around the screen edge, animated separately
        # from the 1s idle-check timer (see _show_screensaver) so the chase
        # effect below looks smooth rather than ticking once a second like
        # the clock does. "geen" means no border at all, not just a static one.
        if storage.get_screensaver_animation() == "geen":
            self.screensaver_border_labels = []
            return

        disp = lv.display_get_default()
        w = disp.get_horizontal_resolution() if disp else 240
        h = disp.get_vertical_resolution() if disp else 280
        margin = 10

        animation = storage.get_screensaver_animation()
        is_hearts = animation == "hartjes"
        is_dots = animation == "regenboog"

        # Fixed approximate mark footprint, per mark type (not measured via
        # get_width()/get_height() — those can read 0 before the very first
        # layout pass resolves, which bit us earlier on the pivot
        # calculation). A "*" glyph is much narrower than a 24px emoji image,
        # so reusing one size for both over-inset the star border.
        if is_dots:
            mark_size = 14
        elif is_hearts:
            mark_size = 26
        else:
            mark_size = 16
        positions = self._perimeter_positions(w, h, margin, mark_size, self._BORDER_SPACING)

        self.screensaver_border_labels = []

        if is_dots:
            # A plain circular lv.obj instead of a text glyph — no font in
            # this firmware is guaranteed to have a round "bullet" character,
            # whereas a filled lv.obj with radius = size/2 is always a circle.
            for (px, py) in positions:
                dot = lv.obj(screen)
                dot.set_size(mark_size, mark_size)
                dot.set_style_radius(mark_size // 2, lv.PART.MAIN)
                dot.set_style_border_width(0, lv.PART.MAIN)
                dot.set_style_bg_color(self._BORDER_DIM_COLOR, lv.PART.MAIN)
                dot.add_flag(lv.obj.FLAG.IGNORE_LAYOUT)
                dot.set_pos(px, py)
                self.screensaver_border_labels.append(dot)
            return

        # A real bundled emoji glyph (builtin/res/emojis/32x32/2764-FE0F.png),
        # composited via FontManager's emoji-aware font — plain built-in
        # bitmap fonts have no heart glyph at all.
        mark = "❤️" if is_hearts else "*"
        mark_font = FontManager.getFont(size=24, emoji=True) if is_hearts else lv.font_montserrat_24
        for (px, py) in positions:
            lbl = lv.label(screen)
            lbl.set_text(mark)
            lbl.add_flag(lv.obj.FLAG.IGNORE_LAYOUT)
            lbl.set_style_text_font(mark_font, lv.PART.MAIN)
            lbl.set_style_text_color(self._BORDER_DIM_COLOR, lv.PART.MAIN)
            lbl.set_pos(px, py)
            self.screensaver_border_labels.append(lbl)

    def _screensaver_anim_tick(self, timer):
        labels = self.screensaver_border_labels
        n = len(labels)
        if n == 0:
            return

        animation = storage.get_screensaver_animation()

        try:
            if animation == "twinkel":
                for lbl in labels:
                    if random.random() < 0.12:
                        lbl.set_style_text_color(self._BORDER_BRIGHT_COLOR, lv.PART.MAIN)
                        lbl.set_style_text_opa(255, lv.PART.MAIN)
                    else:
                        lbl.set_style_text_color(self._BORDER_DIM_COLOR, lv.PART.MAIN)
                        lbl.set_style_text_opa(255, lv.PART.MAIN)
                return

            if animation == "hartjes":
                # A "thump-thump ... pause" heartbeat rhythm, all hearts
                # pulsing together, instead of something moving around the
                # border like the other two animations.
                self._screensaver_border_phase = (self._screensaver_border_phase + 1) % 8
                bright = self._screensaver_border_phase in (0, 1, 4)
                color = self._BORDER_HEART_COLOR if bright else self._BORDER_DIM_COLOR
                opa = 255 if bright else 120
                for lbl in labels:
                    lbl.set_style_text_color(color, lv.PART.MAIN)
                    lbl.set_style_text_opa(opa, lv.PART.MAIN)
                return

            if animation == "regenboog":
                # A flowing band of colour around the whole border — every
                # dot is always lit (unlike komeet/twinkel), just cycling
                # through the palette, shifting by one dot each tick. These
                # are plain lv.obj circles, not text labels, so bg_color/
                # bg_opa (not text_color/text_opa) is what actually paints them.
                self._screensaver_border_phase = (self._screensaver_border_phase + 1) % n
                palette = self._BORDER_RAINBOW_COLORS
                for i, lbl in enumerate(labels):
                    color = palette[(i - self._screensaver_border_phase) % len(palette)]
                    lbl.set_style_bg_color(color, lv.PART.MAIN)
                    lbl.set_style_bg_opa(255, lv.PART.MAIN)
                return

            # "komeet" (also the fallback for any unrecognized value)
            self._screensaver_border_phase = (self._screensaver_border_phase + 1) % n
            for i, lbl in enumerate(labels):
                dist = (self._screensaver_border_phase - i) % n
                if dist < self._BORDER_COMET_LEN:
                    opa = 255 - (dist * 255 // self._BORDER_COMET_LEN)
                    lbl.set_style_text_color(self._BORDER_BRIGHT_COLOR, lv.PART.MAIN)
                    lbl.set_style_text_opa(max(opa, 40), lv.PART.MAIN)
                else:
                    lbl.set_style_text_color(self._BORDER_DIM_COLOR, lv.PART.MAIN)
                    lbl.set_style_text_opa(255, lv.PART.MAIN)
        except Exception as e:
            logger.warning("Screensaver: border animation failed: %s", e)

    def _set_screensaver_pivot(self, lbl):
        # lv.pct(50) turned out not to resolve to "center" for transform
        # pivots on this firmware (scaling visibly pushed content off to one
        # side) — use the label's actual current pixel size instead, which
        # sidesteps that ambiguity entirely.
        try:
            w = lbl.get_width()
            h = lbl.get_height()
            lbl.set_style_transform_pivot_x(w // 2, lv.PART.MAIN)
            lbl.set_style_transform_pivot_y(h // 2, lv.PART.MAIN)
        except Exception as e:
            logger.warning("Screensaver: pivot calculation failed: %s", e)

    def _apply_screensaver_scale(self, lbl, scale):
        # LVGL transform-scale (256 = 100%), to visually blow up text past the
        # firmware's largest built-in font (28pt).
        try:
            self._set_screensaver_pivot(lbl)
            lbl.set_style_transform_scale_x(scale, lv.PART.MAIN)
            lbl.set_style_transform_scale_y(scale, lv.PART.MAIN)
        except Exception as e:
            logger.warning("Screensaver: transform scale unavailable: %s", e)

    def _apply_screensaver_rotation(self, lbl, angle):
        # LVGL transform-rotation, in 0.1-degree units (1800 = 180.0°).
        try:
            self._set_screensaver_pivot(lbl)
            lbl.set_style_transform_rotation(angle, lv.PART.MAIN)
        except Exception as e:
            logger.warning("Screensaver: transform rotation unavailable: %s", e)

    def _build_event_row(self, parent, event, followed, has_conflict, is_new=False):
        row = lv.obj(parent)
        row.set_width(lv.pct(100))
        row.set_height(lv.SIZE_CONTENT)
        row.set_style_pad_all(6, lv.PART.MAIN)
        row.set_flex_flow(lv.FLEX_FLOW.COLUMN)
        row.add_flag(lv.obj.FLAG.CLICKABLE)
        row.add_event_cb(lambda e, ev=event: self._open_detail(ev), lv.EVENT.CLICKED, None)
        self._focus_highlight(row)

        if has_conflict:
            row.set_style_bg_color(lv.palette_main(lv.PALETTE.RED), lv.PART.MAIN)
        elif followed:
            row.set_style_bg_color(lv.palette_main(lv.PALETTE.GREEN), lv.PART.MAIN)
        elif is_new:
            row.set_style_bg_color(lv.palette_main(lv.PALETTE.LIGHT_BLUE), lv.PART.MAIN)

        meta = lv.label(row)
        day_short = event.day[8:10] + "/" + event.day[5:7]
        meta.set_text("%s %s - %s (%s)" % (day_short, event.start_str, event.room, event.type))
        meta.set_style_text_font(lv.font_montserrat_12, lv.PART.MAIN)
        meta.set_style_text_color(lv.color_hex(0xcc0000 if has_conflict else 0x666666), lv.PART.MAIN)

        title = lv.label(row)
        title.set_text(event.title)
        title.set_long_mode(lv.label.LONG_MODE.WRAP)
        title.set_width(lv.pct(95))

        return row

    # ------------------------------------------------------------------
    # Detail screen
    # ------------------------------------------------------------------

    def _open_detail(self, event):
        self.last_opened_guid = event.guid
        # Needed because we push a second screen from the SAME Activity via a
        # raw setContentView() call instead of ActivityNavigator.startActivity()
        # — the latter calls this automatically, the former does not. Without
        # it, the detail screen's widgets would join the list screen's
        # (still-current) focus group instead of a fresh one of their own,
        # and the joystick can't reach them.
        mpos.ui.save_and_clear_current_focusgroup()
        screen = self._build_detail_screen(event)
        self.setContentView(screen)

    def _build_detail_screen(self, event):
        screen = lv.obj()
        screen.set_flex_flow(lv.FLEX_FLOW.COLUMN)
        screen.set_style_pad_all(8, lv.PART.MAIN)

        top_bar = lv.obj(screen)
        top_bar.set_width(lv.pct(100))
        top_bar.set_height(lv.SIZE_CONTENT)
        top_bar.set_style_border_width(0, lv.PART.MAIN)

        back_btn = lv.button(top_bar)
        back_btn.align(lv.ALIGN.LEFT_MID, 0, 0)
        back_lbl = lv.label(back_btn)
        back_lbl.set_text("< Terug")
        back_btn.add_event_cb(lambda e: self.finish(), lv.EVENT.CLICKED, None)
        mpos.ui.add_focus_highlight(back_btn)

        # A plain button instead of lv.switch: a switch is an "editable"
        # widget in the joystick focus-group, and simply landing focus on it
        # can flip it into edit-mode (which for a switch means toggling it)
        # without an explicit A-press. A button only ever reacts to a real
        # CLICKED event.
        follow_btn = lv.button(top_bar)
        follow_btn.align(lv.ALIGN.RIGHT_MID, 0, 0)
        follow_btn_lbl = lv.label(follow_btn)
        self._set_follow_btn_state(follow_btn, follow_btn_lbl, event.guid in self.followed)
        follow_btn.add_event_cb(
            lambda e, ev=event, btn=follow_btn, lbl=follow_btn_lbl: self._toggle_follow(ev, btn, lbl),
            lv.EVENT.CLICKED, None)
        mpos.ui.add_focus_highlight(follow_btn)

        title = lv.label(screen)
        title.set_text(event.title)
        title.set_style_text_font(lv.font_montserrat_16, lv.PART.MAIN)
        title.set_long_mode(lv.label.LONG_MODE.WRAP)
        title.set_width(lv.pct(95))

        meta = lv.label(screen)
        meta.set_long_mode(lv.label.LONG_MODE.WRAP)
        meta.set_width(lv.pct(95))
        meta.set_text("%s  %s (%s)\n%s  |  %s" % (
            event.day, event.start_str, event.duration_str, event.room, event.type))

        if event.persons:
            persons_lbl = lv.label(screen)
            persons_lbl.set_long_mode(lv.label.LONG_MODE.WRAP)
            persons_lbl.set_width(lv.pct(95))
            persons_lbl.set_text("Door: " + event.persons)

        # Fake bold: this font set ships no bold cut, so a second label drawn
        # 1px to the right of the first thickens the strokes enough to read
        # as bold. Both labels sit in a non-flex container so they overlap
        # instead of stacking.
        conflict_container = lv.obj(screen)
        conflict_container.set_width(lv.pct(95))
        conflict_container.set_height(lv.SIZE_CONTENT)
        conflict_container.set_style_border_width(0, lv.PART.MAIN)
        conflict_container.set_style_pad_all(6, lv.PART.MAIN)

        conflict_lbl = lv.label(conflict_container)
        conflict_lbl.set_long_mode(lv.label.LONG_MODE.WRAP)
        conflict_lbl.set_width(lv.pct(100))
        conflict_lbl.set_height(lv.SIZE_CONTENT)
        conflict_lbl.set_pos(0, 0)

        conflict_lbl_bold = lv.label(conflict_container)
        conflict_lbl_bold.set_long_mode(lv.label.LONG_MODE.WRAP)
        conflict_lbl_bold.set_width(lv.pct(100))
        conflict_lbl_bold.set_height(lv.SIZE_CONTENT)
        conflict_lbl_bold.set_pos(1, 0)

        self.detail_conflict_container = conflict_container
        self.detail_conflict_lbl = conflict_lbl
        self.detail_conflict_lbl_bold = conflict_lbl_bold
        self._update_conflict_label(event)

        abstract_lbl = lv.label(screen)
        abstract_lbl.set_long_mode(lv.label.LONG_MODE.WRAP)
        abstract_lbl.set_width(lv.pct(95))
        abstract_lbl.set_text(event.abstract or "")
        # Plain labels aren't focusable, so without this the joystick has
        # nothing to land on below the "Volgen" button, and the screen never
        # auto-scrolls far enough to reveal text below the fold.
        abstract_lbl.add_flag(lv.obj.FLAG.CLICKABLE)
        mpos.ui.add_focus_highlight(abstract_lbl)

        return screen

    def _set_follow_btn_state(self, btn, lbl, followed):
        if followed:
            lbl.set_text("Volg aan")
            btn.set_style_bg_color(lv.palette_main(lv.PALETTE.GREEN), lv.PART.MAIN)
            lbl.set_style_text_color(lv.color_hex(0xffffff), lv.PART.MAIN)
        else:
            lbl.set_text("Volg")
            btn.set_style_bg_color(lv.color_hex(0xffffff), lv.PART.MAIN)
            # White background needs dark text — the button theme's default
            # label color is white, which would be invisible otherwise.
            lbl.set_style_text_color(lv.color_hex(0x000000), lv.PART.MAIN)

    def _toggle_follow(self, event, follow_btn, follow_btn_lbl):
        now_followed = event.guid not in self.followed
        storage.set_followed(event.guid, now_followed)
        self.followed = storage.get_followed_guids()
        self._set_follow_btn_state(follow_btn, follow_btn_lbl, now_followed)
        self._update_conflict_label(event)

    def _update_conflict_label(self, event):
        others = models.conflicts_for(self._events_with_shift(), self._followed_with_shift(), event)
        if others:
            names = ", ".join("%s (%s)" % (o.title, o.start_str) for o in others)
            text = "Conflicteert met: " + names
            self.detail_conflict_lbl.set_text(text)
            self.detail_conflict_lbl_bold.set_text(text)
            # White text, since red-on-red (the default conflict text color)
            # would be unreadable against the new red background.
            self.detail_conflict_lbl.set_style_text_color(lv.color_hex(0xffffff), lv.PART.MAIN)
            self.detail_conflict_lbl_bold.set_style_text_color(lv.color_hex(0xffffff), lv.PART.MAIN)
            self.detail_conflict_container.set_style_bg_color(lv.palette_main(lv.PALETTE.RED), lv.PART.MAIN)
            self.detail_conflict_container.set_style_bg_opa(lv.OPA.COVER, lv.PART.MAIN)
        else:
            self.detail_conflict_lbl.set_text("")
            self.detail_conflict_lbl_bold.set_text("")
            self.detail_conflict_container.set_style_bg_opa(lv.OPA.TRANSP, lv.PART.MAIN)
