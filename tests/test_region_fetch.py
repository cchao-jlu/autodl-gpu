import tempfile
import unittest
from unittest.mock import Mock, patch

import gpuhunter.data_object as data_object
from gpuhunter.autodl_client import FailedError
from gpuhunter.data_object import RegionList


def region(sign, name="测试区"):
    return {"region_sign": sign, "region_name": name}


def gpu(type_name="RTX 4090", idle=1, total=10):
    return {type_name: {"idle_gpu_num": idle, "total_gpu_num": total}}


class RegionListFetchTests(unittest.TestCase):
    def setUp(self):
        self.patcher = patch("gpuhunter.data_object.logger")
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data_patch = patch.object(data_object, "DATA_DIR", self.directory.name)
        self.data_patch.start()
        self.addCleanup(self.data_patch.stop)
        self.client = Mock()

    def test_fetch_skips_region_without_access_and_keeps_others(self):
        # A region the account cannot access must not fail the whole fetch:
        # the region is skipped (with a logged warning), the rest are kept.
        self.client.get_regions.return_value = [
            region(["beijing-A"], "华北A区"),
            region(["west-X"], "西北X区"),
            region(["foshan-A"], "佛山区"),
        ]

        def side_effect(region_sign_list, **kwargs):
            if "west-X" in region_sign_list:
                raise FailedError("无当前资源访问权限", code="BadRequest")
            return [gpu("RTX 4090")]

        self.client.get_region_gpu_types.side_effect = side_effect

        region_list = RegionList()
        region_list.fetch(client=self.client)

        self.assertEqual(
            [r["region_name"] for r in region_list.list],
            ["华北A区", "佛山区"],
        )
        self.client.get_region_gpu_types.assert_any_call(["west-X"])

    def test_fetch_raises_transient_read_errors(self):
        # TransientReadError (already retried 3x inside the client) still fails the
        # fetch — skipping must be limited to access-denied style rejections.
        from gpuhunter.autodl_client import TransientReadError

        self.client.get_regions.return_value = [region(["west-X"], "西北X区")]
        self.client.get_region_gpu_types.side_effect = TransientReadError(
            "GPU 库存查询暂时失败（已尝试 3 次），请稍后重试。", code="DatabaseError"
        )
        region_list = RegionList()
        with self.assertRaises(TransientReadError):
            region_list.fetch(client=self.client)

    def test_fetch_still_raises_auth_errors(self):
        # AuthorizeFailed must never be swallowed — it means the whole token is bad.
        self.client.get_regions.return_value = [region(["west-X"], "西北X区")]
        self.client.get_region_gpu_types.side_effect = FailedError(
            "凭据无效", code="AuthorizeFailed"
        )
        region_list = RegionList()
        with self.assertRaises(FailedError):
            region_list.fetch(client=self.client)


if __name__ == "__main__":
    unittest.main()
