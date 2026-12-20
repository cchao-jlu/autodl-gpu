import tempfile
import unittest
from unittest.mock import Mock, patch

import gpuhunter.data_object as data_object
from gpuhunter.commands.wait import after_finished, try_to_create_instances


class AfterFinishedShutdownTests(unittest.TestCase):
    def test_after_finished_respects_allow_host_shutdown(self):
        config = Mock(mail_notify=False, shutdown_hunter_after_finished=True)
        with patch("gpuhunter.commands.wait.os.system") as shutdown:
            after_finished(config, allow_host_shutdown=False)
        shutdown.assert_not_called()
        with patch("gpuhunter.commands.wait.os.system") as shutdown:
            after_finished(config, allow_host_shutdown=True)
        shutdown.assert_called_once_with("shutdown -h")

    def test_try_to_create_instances_forwards_allow_host_shutdown(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(data_object, "DATA_DIR", temp), \
                patch("gpuhunter.data_object.RegionList.update"), \
                patch("gpuhunter.autodl_client.resolve_image_info",
                      return_value={"image": "", "base_image_uuid": "", "private_image_uuid": "",
                                    "reproduction_uuid": "", "reproduction_id": 0}), \
                patch("gpuhunter.autodl_client.get_running_instances", return_value=[{"uuid": "x"}]), \
                patch("gpuhunter.commands.wait.after_finished") as finished:
            try_to_create_instances(allow_host_shutdown=False)
        self.assertFalse(finished.call_args.kwargs["allow_host_shutdown"])
