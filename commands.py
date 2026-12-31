"""Discord slash commands: registration + interaction handling.

Read-only commands built on the same HA data paths the alerting side
already uses (device_class discovery, history API) - no new HA
permissions or entity configuration needed.
"""
import datetime
import logging

import requests

from door_notify import (
    DOOR_DEVICE_CLASSES, KINDS, LEFT_OPEN, OPEN_CLOSE, SETTING_KEY as DOOR_NOTIFY_KEY,
    configure, is_door_sensor, is_enabled,
)
from door_watch import SETTING_KEY as DOOR_OPEN_MINUTES_KEY

logger = logging.getLogger("home-assistant-bot")

API = "https://discord.com/api/v10"

# Discord option types
OPTION_STRING = 3
OPTION_INTEGER = 4

# Discord interaction/response types
TYPE_APPLICATION_COMMAND = 2
TYPE_APPLICATION_COMMAND_AUTOCOMPLETE = 4
CALLBACK_DEFERRED_CHANNEL_MESSAGE = 5
CALLBACK_AUTOCOMPLETE_RESULT = 8
MAX_AUTOCOMPLETE_CHOICES = 25

COLOR_INFO = 0x3498DB
COLOR_WARN = 0xE67E22
COLOR_ERROR = 0xE74C3C

PERMISSION_MANAGE_GUILD = str(1 << 5)

ON_OFF_CHOICES = [{"name": "on", "value": "on"}, {"name": "off", "value": "off"}]

# Groups several raw device_classes under one /status section, in display order.
STATUS_CATEGORIES = [
    ("doors", "🚪 Doors & Windows", {"door", "opening", "window", "garage_door"}),
    ("tamper", "🚨 Tamper", {"tamper"}),
    ("power", "⚡ Power", {"power"}),
    ("temperature", "🌡️ Temperature", {"temperature"}),
    ("humidity", "💧 Humidity", {"humidity"}),
    ("battery", "🔋 Battery", {"battery"}),
]
DEVICE_CLASS_TO_CATEGORY = {dc: key for key, _, classes in STATUS_CATEGORIES for dc in classes}
CATEGORY_LABELS = {key: label for key, label, _ in STATUS_CATEGORIES}
CATEGORY_ORDER = {key: i for i, (key, _, _) in enumerate(STATUS_CATEGORIES)}

COMMANDS = [
    {
        "name": "status",
        "description": "Show the current state of every monitored entity (doors, tamper, power)",
    },
    {
        "name": "entities",
        "description": "List the entities currently auto-discovered for monitoring",
    },
    {
        "name": "battery",
        "description": "List battery levels for battery-powered sensors",
    },
    {
        "name": "history",
        "description": "Show recent history for one entity",
        "options": [
            {
                "name": "entity_id",
                "description": "Entity ID, e.g. binary_sensor.front_door (see /entities)",
                "type": OPTION_STRING,
                "required": True,
            },
            {
                "name": "hours",
                "description": "How many hours back to look (default 24)",
                "type": OPTION_INTEGER,
                "required": False,
            },
        ],
    },
    {
        "name": "door-alert",
        "description": "Show or set how long a door/window can stay open before an alert",
        "default_member_permissions": PERMISSION_MANAGE_GUILD,
        "options": [
            {
                "name": "minutes",
                "description": "Minutes before alerting (0 disables). Omit to show the current value",
                "type": OPTION_INTEGER,
                "required": False,
                "min_value": 0,
                "max_value": 1440,
            },
        ],
    },
    {
        "name": "door-notify",
        "description": "Show or choose which notifications each door/window sensor sends",
        "default_member_permissions": PERMISSION_MANAGE_GUILD,
        "options": [
            {
                "name": "entity",
                "description": "Door/window sensor. Omit to show the settings of every sensor",
                "type": OPTION_STRING,
                "required": False,
                "autocomplete": True,
            },
            {
                "name": OPEN_CLOSE,
                "description": "Notify when it opens (🟠) and closes (🟢)",
                "type": OPTION_STRING,
                "required": False,
                "choices": ON_OFF_CHOICES,
            },
            {
                "name": LEFT_OPEN,
                "description": "Alert when it stays open too long (🔴, delay set with /door-alert)",
                "type": OPTION_STRING,
                "required": False,
                "choices": ON_OFF_CHOICES,
            },
        ],
    },
]


def fetch_application_id(bot_token):
    resp = requests.get(f"{API}/oauth2/applications/@me", headers={"Authorization": f"Bot {bot_token}"}, timeout=15)
    resp.raise_for_status()
    return resp.json()["id"]


def register_guild_commands(bot_token, application_id, guild_id):
    """Guild-scoped registration: updates instantly (global commands can take
    up to an hour to propagate), which matters while iterating/testing."""
    url = f"{API}/applications/{application_id}/guilds/{guild_id}/commands"
    resp = requests.put(url, headers={"Authorization": f"Bot {bot_token}"}, json=COMMANDS, timeout=15)
    if resp.status_code >= 300:
        logger.error("Failed to register slash commands: %s %s", resp.status_code, resp.text)
    else:
        logger.info("Registered %d slash command(s) for guild %s", len(COMMANDS), guild_id)


def _friendly_name(state):
    return state.get("attributes", {}).get("friendly_name", state.get("entity_id"))


class InteractionHandler:
    def __init__(self, application_id, bot_token, ha_client, device_classes, settings):
        self.application_id = application_id
        self.bot_token = bot_token
        self.ha_client = ha_client
        self.device_classes = device_classes
        self.settings = settings

    def handle(self, interaction):
        """Entry point for a Gateway INTERACTION_CREATE dispatch. Meant to be
        run in its own thread - deferring/responding does blocking HTTP."""
        if interaction.get("type") == TYPE_APPLICATION_COMMAND_AUTOCOMPLETE:
            self._autocomplete(interaction)
            return
        if interaction.get("type") != TYPE_APPLICATION_COMMAND:
            return
        interaction_id = interaction["id"]
        token = interaction["token"]
        name = interaction["data"]["name"]
        options = {opt["name"]: opt["value"] for opt in interaction["data"].get("options", [])}
        logger.info("Slash command received: /%s %s", name, options)

        self._defer(interaction_id, token)
        try:
            embed = self._dispatch(name, options)
        except Exception:
            logger.exception("Error handling /%s", name)
            embed = {"title": "⚠️ Error", "description": "Something went wrong handling that command.", "color": COLOR_ERROR}
        self._respond(token, embed)

    def _defer(self, interaction_id, token):
        url = f"{API}/interactions/{interaction_id}/{token}/callback"
        resp = requests.post(url, json={"type": CALLBACK_DEFERRED_CHANNEL_MESSAGE}, timeout=10)
        if resp.status_code >= 300:
            logger.error("Failed to defer interaction: %s %s", resp.status_code, resp.text)

    def _autocomplete(self, interaction):
        """Only /door-notify's `entity` option autocompletes."""
        options = interaction["data"].get("options", [])
        typed = next((str(opt["value"]) for opt in options if opt.get("focused")), "").lower()
        try:
            doors = self._door_sensors()
        except Exception:
            logger.exception("Could not list door sensors for autocomplete")
            doors = []
        choices = [
            {"name": f"{_friendly_name(s)} ({s['entity_id']})"[:100], "value": s["entity_id"]}
            for s in doors
            if typed in s["entity_id"].lower() or typed in _friendly_name(s).lower()
        ][:MAX_AUTOCOMPLETE_CHOICES]
        url = f"{API}/interactions/{interaction['id']}/{interaction['token']}/callback"
        resp = requests.post(url, json={"type": CALLBACK_AUTOCOMPLETE_RESULT, "data": {"choices": choices}}, timeout=10)
        if resp.status_code >= 300:
            logger.error("Failed to send autocomplete choices: %s %s", resp.status_code, resp.text)

    def _respond(self, token, embed):
        url = f"{API}/webhooks/{self.application_id}/{token}/messages/@original"
        resp = requests.patch(url, json={"embeds": [embed]}, timeout=10)
        if resp.status_code >= 300:
            logger.error("Failed to send interaction response: %s %s", resp.status_code, resp.text)

    def _dispatch(self, name, options):
        if name == "status":
            return self._cmd_status()
        if name == "entities":
            return self._cmd_entities()
        if name == "battery":
            return self._cmd_battery()
        if name == "history":
            return self._cmd_history(options.get("entity_id"), options.get("hours", 24))
        if name == "door-alert":
            return self._cmd_door_alert(options.get("minutes"))
        if name == "door-notify":
            changes = {kind: options[kind] == "on" for kind in KINDS if kind in options}
            return self._cmd_door_notify(options.get("entity"), changes)
        return {"title": "Unknown command", "color": COLOR_WARN}

    def _cmd_status(self):
        states = self.ha_client.fetch_states_by_device_class(self.device_classes)
        if not states:
            return {"title": "Status", "description": "No monitored entities found.", "color": COLOR_WARN}

        buckets = {}
        uncategorized = []
        for s in states:
            category = DEVICE_CLASS_TO_CATEGORY.get(s["attributes"].get("device_class"))
            if category:
                buckets.setdefault(category, []).append(s)
            else:
                uncategorized.append(s)

        fields = []
        for category in sorted(buckets, key=lambda c: CATEGORY_ORDER.get(c, 99)):
            lines = [
                f"**{_friendly_name(s)}**: {_format_status_value(s, category)}"
                for s in sorted(buckets[category], key=_friendly_name)
            ]
            fields.append({"name": CATEGORY_LABELS[category], "value": "\n".join(lines)[:1024], "inline": False})
        if uncategorized:
            lines = [f"**{_friendly_name(s)}**: {_format_status_value(s, None)}" for s in sorted(uncategorized, key=_friendly_name)]
            fields.append({"name": "Other", "value": "\n".join(lines)[:1024], "inline": False})

        return {
            "title": "Current status",
            "color": COLOR_INFO,
            "fields": fields,
            "footer": {"text": f"{len(states)} entities"},
        }

    def _cmd_entities(self):
        states = self.ha_client.fetch_states_by_device_class(self.device_classes)
        if not states:
            return {"title": "Entities", "description": "No entities discovered yet.", "color": COLOR_WARN}
        by_class = {}
        for s in states:
            dc = s["attributes"].get("device_class", "?")
            by_class.setdefault(dc, []).append(f"`{s['entity_id']}`")
        fields = [{"name": dc, "value": "\n".join(ids), "inline": False} for dc, ids in sorted(by_class.items())]
        return {"title": "Monitored entities", "color": COLOR_INFO, "fields": fields}

    def _cmd_battery(self):
        states = self.ha_client.fetch_states_by_device_class({"battery"})
        if not states:
            return {"title": "Battery levels", "description": "No battery sensors found.", "color": COLOR_WARN}
        fields = []
        for s in sorted(states, key=lambda s: _safe_float(s["state"])):
            try:
                pct = float(s["state"])
                label = f"{pct:.0f}%"
            except (TypeError, ValueError):
                label = s["state"]
            fields.append({"name": _friendly_name(s), "value": label, "inline": True})
        low = [f for f in fields if f["value"].endswith("%") and float(f["value"][:-1]) < 20]
        description = f"⚠️ {len(low)} sensor(s) below 20%" if low else "All sensors above 20%."
        return {"title": "Battery levels", "description": description, "color": COLOR_WARN if low else COLOR_INFO, "fields": fields[:25]}

    def _cmd_history(self, entity_id, hours):
        if not entity_id:
            return {"title": "History", "description": "Missing entity_id.", "color": COLOR_ERROR}
        hours = hours or 24
        end = datetime.datetime.now(datetime.timezone.utc)
        start = end - datetime.timedelta(hours=hours)
        entries = self.ha_client.fetch_history([entity_id], start.isoformat(), end.isoformat())
        if not entries:
            return {
                "title": f"History: {entity_id}",
                "description": f"No history found in the last {hours}h (check the entity ID with /entities).",
                "color": COLOR_WARN,
            }
        lines = [f"`{s['last_changed'][:19]}` → **{s['state']}**" for _, s in entries[-20:]]
        return {
            "title": f"History: {_friendly_name(entries[-1][1])}",
            "description": "\n".join(lines),
            "color": COLOR_INFO,
            "footer": {"text": f"Last {hours}h, most recent {min(len(entries), 20)} of {len(entries)} change(s)"},
        }


    def _cmd_door_alert(self, minutes):
        if minutes is None:
            title = "Door-open alert"
            minutes = self.settings.get(DOOR_OPEN_MINUTES_KEY)
        else:
            title = "Door-open alert updated"
            self.settings.set(DOOR_OPEN_MINUTES_KEY, minutes)
        if minutes <= 0:
            description = "Disabled: no alert for doors/windows left open."
        else:
            description = f"Alerting when a door/window stays open for more than **{minutes} min**."
        return {"title": title, "description": description, "color": COLOR_INFO}

    def _door_sensors(self):
        states = self.ha_client.fetch_states_by_device_class(DOOR_DEVICE_CLASSES)
        doors = [s for s in states if is_door_sensor(s["entity_id"], s["attributes"].get("device_class"))]
        return sorted(doors, key=_friendly_name)

    def _cmd_door_notify(self, entity_id, changes):
        doors = {s["entity_id"]: s for s in self._door_sensors()}
        footer = {"text": self._left_open_delay_text()}
        if entity_id is None:
            if changes:
                return {
                    "title": "Door notifications",
                    "description": "Pick a sensor with `entity` to change its notifications.",
                    "color": COLOR_ERROR,
                }
            saved = self.settings.get(DOOR_NOTIFY_KEY)
            lines = [self._door_notify_lines(e, s) for e, s in doors.items()]
            lines += [self._door_notify_lines(e, None) for e in sorted(saved) if e not in doors]
            description = "\n".join(lines)[:4096] if lines else "No door/window sensors found."
            return {"title": "Door notifications", "description": description, "color": COLOR_INFO, "footer": footer}

        if entity_id not in doors and entity_id not in self.settings.get(DOOR_NOTIFY_KEY):
            return {
                "title": "Door notifications",
                "description": f"`{entity_id}` is not a door/window sensor. Pick one from the list.",
                "color": COLOR_ERROR,
            }
        title = "Door notifications"
        if changes:
            configure(self.settings, entity_id, changes)
            title = "Door notifications updated"
        description = self._door_notify_lines(entity_id, doors.get(entity_id))
        return {"title": title, "description": description, "color": COLOR_INFO, "footer": footer}

    def _door_notify_lines(self, entity_id, state):
        name = _friendly_name(state) if state else "Not found in Home Assistant"
        open_close = _on_off(is_enabled(self.settings, entity_id, OPEN_CLOSE))
        left_open = _on_off(is_enabled(self.settings, entity_id, LEFT_OPEN))
        return f"**{name}** (`{entity_id}`)\nopen/close: {open_close} · left open: {left_open}"

    def _left_open_delay_text(self):
        minutes = self.settings.get(DOOR_OPEN_MINUTES_KEY)
        if minutes <= 0:
            return "Left-open alert disabled for every sensor (/door-alert)"
        return f"Left-open alert after {minutes} min (/door-alert)"


def _on_off(enabled):
    return "🔔 on" if enabled else "🔕 off"


def _safe_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("inf")


def _format_status_value(state, category):
    if category == "doors":
        return "🔓 Open" if state["state"] == "on" else "🔒 Closed"
    if category == "tamper":
        return "⚠️ Triggered" if state["state"] == "on" else "✅ Clear"
    unit = state.get("attributes", {}).get("unit_of_measurement", "")
    return f"{state['state']} {unit}".strip()
