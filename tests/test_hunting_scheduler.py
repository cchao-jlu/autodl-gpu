import tempfile
import unittest
from unittest.mock import patch

import gpuhunter.data_object as data_object
from gpuhunter.data_object import Config


class ConfigScheduleFieldsTests(unittest.TestCase):
    def test_defaults_and_roundtrip(self):
        self.assertFalse(Config().schedule_enabled)
        self.assertEqual(Config().schedule_time, "07:55")
        self.assertEqual(Config().max_hunt_hours, 6)
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(data_object, "DATA_DIR", temp):
                config = Config()
                config.schedule_enabled = True
                config.schedule_time = "09:30"
                config.max_hunt_hours = 12
                config.save()
                reloaded = Config().load()
        self.assertTrue(reloaded.schedule_enabled)
        self.assertEqual(reloaded.schedule_time, "09:30")
        self.assertEqual(reloaded.max_hunt_hours, 12)
