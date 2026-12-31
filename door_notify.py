"""Per-door switches for the open/close embeds and the left-open alert, set
with /door-notify. Only muted switches are saved: a sensor with no entry
gets every notification, so a newly discovered door is never silent unless
someone muted it."""
DOOR_DEVICE_CLASSES = {"door", "opening", "window", "garage_door"}

SETTING_KEY = "door_notifications"
OPEN_CLOSE = "open_close"
LEFT_OPEN = "left_open"
KINDS = (OPEN_CLOSE, LEFT_OPEN)


def is_door_sensor(entity_id, device_class):
    return entity_id.startswith("binary_sensor.") and device_class in DOOR_DEVICE_CLASSES


def is_enabled(settings, entity_id, kind):
    return settings.get(SETTING_KEY).get(entity_id, {}).get(kind, True)


def configure(settings, entity_id, changes):
    def apply(doors):
        door = {**doors.get(entity_id, {}), **changes}
        muted = {kind: False for kind in KINDS if door.get(kind) is False}
        others = {k: v for k, v in doors.items() if k != entity_id}
        return {**others, entity_id: muted} if muted else others
    settings.update(SETTING_KEY, apply)
