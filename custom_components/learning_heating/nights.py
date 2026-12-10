"""Asking people each morning how the night was in their bedroom.

Each person listed gets a notification on their phone with three answers: too cold,
fine, too warm. The answer is learnt from (see HeatingController.async_night_feedback)
and remembered against the room they said they slept in. Once someone has had enough
good nights in a row, they are not asked again until something is reported wrong in
their room. Questions left unanswered are asked less and less often, down to once a
week, but never stop. The same answers can be
given at any time with each bedroom's buttons.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, SIGNAL_UPDATE

if TYPE_CHECKING:
    from .controller import HeatingController

_LOGGER = logging.getLogger(__name__)

ACTION = "LEARNING_HEATING_NIGHT"
DIGEST_ACTION = "LEARNING_HEATING_DIGEST"
UNDO_ACTION = "LEARNING_HEATING_UNDO"
UNDO_BUTTONS = 3      # Android shows at most three buttons on a notification
DIGEST_LINES = 12
GOOD_NIGHTS = 4       # nights in a row reported fine before the question stops
# Left unanswered, the question is asked daily this many times, then after 2, 4, ... days,
# up to once a week.
DAILY_IGNORED = 3
MAX_GAP_DAYS = 7
ANSWERS = {"too_cold": "Too cold", "fine": "Fine", "too_hot": "Too warm"}
# Android fixes a channel's importance when it is first used, so a channel that began
# quiet stays quiet: the question has a channel of its own that pops up. Moving to a new
# channel forgives the questions that went unseen on the old one.
CHANNEL = "Heating questions"
ASK_UNTIL_HOUR = 13   # someone out when the question is due is asked on getting home, until then


class Sleeper:
    """Someone who is asked about their nights."""

    def __init__(self, person: str, notify: str, room: str | None) -> None:
        self.person = person
        self.notify = notify
        self.room = room
        self.good = 0
        self.ignored = 0
        self.settled = False
        self.asked: str | None = None
        self.answered: str | None = None
        self.last_answer: str | None = None
        self.channel: str | None = None
        self.waiting: str | None = None   # the day they were out when the question was due

    def as_dict(self) -> dict[str, Any]:
        return {
            "room": self.room, "good": self.good, "ignored": self.ignored,
            "settled": self.settled, "asked": self.asked, "answered": self.answered,
            "last_answer": self.last_answer, "channel": self.channel,
        }

    def load(self, data: dict[str, Any], bedrooms: list[str]) -> None:
        if data.get("room") in bedrooms:
            self.room = data["room"]
        self.good = int(data.get("good", 0))
        self.ignored = int(data.get("ignored", 0))
        self.settled = bool(data.get("settled", False))
        self.asked = data.get("asked")
        self.answered = data.get("answered")
        self.last_answer = data.get("last_answer")
        self.channel = data.get("channel")
        if self.channel != CHANNEL:
            # Asked where it could not be seen: none of that counts as ignored.
            self.ignored = 0
        if self.good < GOOD_NIGHTS:
            self.settled = False   # stopped for going unanswered, as it once did: ask again

    def unsettle(self) -> None:
        self.settled = False
        self.good = 0
        self.ignored = 0


class NightCheck:
    def __init__(self, hass: HomeAssistant, controller: HeatingController, conf: dict) -> None:
        self.hass = hass
        self.controller = controller
        self.at = conf["at"]
        self.open: str | None = conf.get("open")
        self.bedrooms = [slug for slug, room in controller.rooms.items() if room.bedroom]
        self.sleepers: dict[str, Sleeper] = {}
        for person, settings in conf["people"].items():
            room = settings.get("room")
            if room not in self.bedrooms:
                room = self.bedrooms[0] if self.bedrooms else None
            self.sleepers[person] = Sleeper(person, settings["notify"], room)
        self._store: Store = Store(hass, 1, f"{DOMAIN}.nights")
        self.last_digest: str | None = None
        self.disputed: list[str] = []   # summaries someone said were not right
        self.digest: dict[str, Any] | None = None   # the last summary's lessons, by number

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.last_digest = data.get("last_digest")
        self.disputed = list(data.get("disputed", []))[-20:]
        self.digest = data.get("digest")
        for person, saved in data.get("people", {}).items():
            if person in self.sleepers:
                self.sleepers[person].load(saved, self.bedrooms)

    @callback
    def async_start(self) -> None:
        async_track_time_change(
            self.hass, self._async_ask, hour=self.at.hour, minute=self.at.minute, second=0
        )
        self.hass.bus.async_listen("mobile_app_notification_action", self._on_action)
        async_track_state_change_event(self.hass, list(self.sleepers), self._on_person)

    @callback
    def _on_person(self, event: Event) -> None:
        """Someone who was out when the question was due has come home: ask now."""
        new = event.data.get("new_state")
        sleeper = self.sleepers.get(event.data.get("entity_id"))
        if sleeper is None or new is None or new.state != "home":
            return
        if sleeper.waiting != self._today() or dt_util.as_local(dt_util.now()).hour >= ASK_UNTIL_HOUR:
            return
        sleeper.waiting = None
        self.hass.async_create_task(self._async_ask_one(sleeper, self._today()))

    def name(self, person: str) -> str:
        state = self.hass.states.get(person)
        if state is not None and state.attributes.get("friendly_name"):
            return str(state.attributes["friendly_name"])
        return person.split(".", 1)[-1].replace("_", " ").title()

    def _today(self) -> str:
        return dt_util.as_local(dt_util.now()).date().isoformat()

    async def _async_ask(self, _now: datetime | None = None) -> None:
        today = self._today()
        for sleeper in self.sleepers.values():
            state = self.hass.states.get(sleeper.person)
            if state is not None and state.state == "not_home":
                sleeper.waiting = today
                continue
            await self._async_ask_one(sleeper, today, save=False)
        await self._async_digest()
        self._save()

    async def _async_digest(self) -> None:
        """Once a day, tell the household's own people what the heating has learnt."""
        now = dt_util.now()
        since = dt_util.parse_datetime(self.last_digest or "") or now - timedelta(days=1)
        self.last_digest = now.isoformat(timespec="minutes")
        lessons = self.controller.lessons_since(since)
        if not lessons:
            return
        shown = lessons[:DIGEST_LINES]
        stamp = dt_util.as_local(now).date().isoformat()
        self.digest = {
            "stamp": stamp, "ids": [self.controller.lesson_id(room, item) for _, room, item in shown],
        }
        text = "\n".join(
            f"{number}. {room.name}: {item.get('text') or item.get('action')}"
            for number, (_, room, item) in enumerate(shown, 1)
        )
        more = len(lessons) - len(shown)
        if more > 0:
            text += f"\n… and {more} more on the heating page"
        if len(shown) > UNDO_BUTTONS:
            text += "\nTo undo others, tap Undo others and type their numbers."
        for sleeper in self.sleepers.values():
            if sleeper.person not in self.controller.people:
                continue
            domain, _, service = sleeper.notify.partition(".")
            if not service:
                domain, service = "notify", domain
            data: dict[str, Any] = {
                "tag": f"{DOMAIN}_digest", "channel": CHANNEL, "importance": "default",
                "actions": self._undo_buttons(stamp, len(shown)),
            }
            if self.open:
                data["clickAction"] = data["url"] = self.open
            try:
                await self.hass.services.async_call(
                    domain, service,
                    {"title": "Heating: what I learnt", "message": text, "data": data},
                    blocking=True,
                )
            except HomeAssistantError as err:
                _LOGGER.warning("Could not send the heating summary: %s", err)

    @staticmethod
    def _undo_buttons(stamp: str, count: int) -> list[dict[str, str]]:
        if count == 1:
            return [{"action": f"{UNDO_ACTION}|{stamp}|1", "title": "Undo"}]
        if count <= UNDO_BUTTONS:
            return [
                {"action": f"{UNDO_ACTION}|{stamp}|{i}", "title": f"Undo {i}"}
                for i in range(1, count + 1)
            ]
        return [
            {"action": f"{UNDO_ACTION}|{stamp}|1", "title": "Undo 1"},
            {"action": f"{UNDO_ACTION}|{stamp}|2", "title": "Undo 2"},
            {
                # Android answers with the typed text under the action REPLY; iOS uses
                # textInput behaviour on the button.
                "action": "REPLY", "title": "Undo others", "behavior": "textInput",
                "textInputButtonTitle": "Undo", "textInputPlaceholder": "Numbers, e.g. 3 5",
            },
        ]

    async def _async_undo(self, stamp: str | None, numbers: list[int] | None, user_id: str | None) -> None:
        """Undo lessons from the morning summary, by their numbers in it (None: all)."""
        digest = self.digest or {}
        ids = list(digest.get("ids") or [])
        if stamp is not None and digest.get("stamp") != stamp:
            message = "That summary is out of date: undo from the latest one instead"
        else:
            chosen = ids if numbers is None else [ids[i - 1] for i in numbers if 0 < i <= len(ids)]
            done = await self.controller.async_undo(chosen)
            message = (
                "Undone:\n" + "\n".join(f"• {line}" for line in done) if done
                else "Nothing to undo there"
            )
        _LOGGER.info("Heating summary undo: %s", message)
        person = self.person_for_user(user_id)
        targets = [self.sleepers[person]] if person in self.sleepers else [
            s for s in self.sleepers.values() if s.person in self.controller.people
        ]
        for sleeper in targets:
            domain, _, service = sleeper.notify.partition(".")
            if not service:
                domain, service = "notify", domain
            try:
                await self.hass.services.async_call(
                    domain, service,
                    {"title": "Heating", "message": message,
                     "data": {"tag": f"{DOMAIN}_undo", "channel": CHANNEL, "importance": "default"}},
                    blocking=True,
                )
            except HomeAssistantError as err:
                _LOGGER.warning("Could not confirm the undo: %s", err)
        self._save()

    async def _async_ask_one(self, sleeper: Sleeper, today: str, save: bool = True) -> None:
        if sleeper.settled or sleeper.room is None or today in (sleeper.asked, sleeper.answered):
            return
        if sleeper.asked is not None and sleeper.answered != sleeper.asked:
            # Unanswered: wait longer each time before asking again.
            gap = min(MAX_GAP_DAYS, 2 ** max(0, sleeper.ignored + 1 - DAILY_IGNORED))
            if (date.fromisoformat(today) - date.fromisoformat(sleeper.asked)).days < gap:
                return
            sleeper.ignored += 1
        room = self.controller.rooms[sleeper.room]
        await self._async_send(sleeper, f"How was last night in {room.name}?", ask=True)
        sleeper.asked = today
        sleeper.channel = CHANNEL
        if save:
            self._save()

    async def _async_send(self, sleeper: Sleeper, message: str, ask: bool) -> None:
        domain, _, service = sleeper.notify.partition(".")
        if not service:
            domain, service = "notify", domain
        data: dict[str, Any] = {
            "tag": f"{DOMAIN}_night_{sleeper.person.replace('.', '_')}",
            "channel": CHANNEL, "importance": "high", "priority": "high", "ttl": 0,
        }
        if ask:
            data["actions"] = [
                {"action": f"{ACTION}|{sleeper.person}|{sleeper.room}|{answer}", "title": title}
                for answer, title in ANSWERS.items()
            ]
        if self.open:
            data["clickAction"] = data["url"] = self.open
        try:
            await self.hass.services.async_call(
                domain, service, {"title": "Heating", "message": message, "data": data},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Could not ask %s about last night: %s", sleeper.person, err)

    @callback
    def _on_action(self, event: Event) -> None:
        parts = str(event.data.get("action", "")).split("|")
        if len(parts) == 3 and parts[0] == UNDO_ACTION and parts[2].isdigit():
            self.hass.async_create_task(
                self._async_undo(parts[1], [int(parts[2])], event.context.user_id)
            )
            return
        if parts[0] == "REPLY" and event.data.get("tag") in (None, f"{DOMAIN}_digest"):
            typed = str(event.data.get("reply_text") or event.data.get("textInput") or "").lower()
            if re.fullmatch(r"[\d\s,.&and]+|all", typed.strip()) and self.digest:
                numbers = None if typed.strip() == "all" else [int(d) for d in re.findall(r"\d+", typed)]
                self.hass.async_create_task(self._async_undo(None, numbers, event.context.user_id))
            return
        if len(parts) == 2 and parts[0] == DIGEST_ACTION:
            self.disputed = (self.disputed + [parts[1]])[-20:]
            _LOGGER.warning("The heating summary of %s was marked not right", parts[1])
            self._save()
            return
        if len(parts) != 4 or parts[0] != ACTION or parts[3] not in ANSWERS:
            return
        _, person, room, answer = parts
        if room in self.controller.rooms:
            self.hass.async_create_task(self.async_answer(room, answer, person=person, reply=True))

    def person_for_user(self, user_id: str | None) -> str | None:
        if user_id is None:
            return None
        for person in self.sleepers:
            state = self.hass.states.get(person)
            if state is not None and state.attributes.get("user_id") == user_id:
                return person
        return None

    async def async_answer(
        self, slug: str, answer: str, person: str | None = None, reply: bool = False
    ) -> dict[str, Any]:
        """Learn from an answer about last night in a room, from a notification or a button."""
        entry = await self.controller.async_night_feedback(self.controller.rooms[slug], answer)
        message = entry["reply"]
        sleeper = self.sleepers.get(person) if person else None
        if answer != "fine":
            for other in self.sleepers.values():
                if other.room == slug:
                    other.unsettle()
        if sleeper is not None:
            if sleeper.room != slug:
                sleeper.room = slug
                sleeper.unsettle()
            counted = sleeper.answered == self._today() and sleeper.last_answer == "fine"
            sleeper.answered = self._today()
            sleeper.last_answer = answer
            sleeper.ignored = 0
            if answer != "fine" and counted:
                sleeper.good = max(0, sleeper.good - 1)
            if answer == "fine" and not counted:
                sleeper.good += 1
                if sleeper.good >= GOOD_NIGHTS and not sleeper.settled:
                    sleeper.settled = True
                    message += (
                        f". That's {GOOD_NIGHTS} good nights in a row, so I'll stop asking; "
                        "you can still say how a night was at any time"
                    )
            if reply:
                await self._async_send(sleeper, message, ask=False)
        self._save()
        return {**entry, "reply": message}

    def set_room(self, person: str, slug: str) -> None:
        sleeper = self.sleepers[person]
        if slug in self.bedrooms and slug != sleeper.room:
            sleeper.room = slug
            sleeper.unsettle()
            self._save()

    def _save(self) -> None:
        self._store.async_delay_save(
            lambda: {
                "people": {p: s.as_dict() for p, s in self.sleepers.items()},
                "last_digest": self.last_digest, "disputed": self.disputed,
                "digest": self.digest,
            },
            10,
        )
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)
