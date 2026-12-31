import json
import tempfile
import unittest
from pathlib import Path

from settings import Settings


class SettingsTest(unittest.TestCase):
    def test_non_object_json_uses_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text("[]")

            settings = Settings(path, {"door_alert_minutes": 1})

            self.assertEqual(settings.get("door_alert_minutes"), 1)

    def test_object_json_overrides_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"door_alert_minutes": 5}))

            settings = Settings(path, {"door_alert_minutes": 1})

            self.assertEqual(settings.get("door_alert_minutes"), 5)


if __name__ == "__main__":
    unittest.main()
