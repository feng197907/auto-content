"""目录重构后的冒烟自检。

运行：py -3 -m unittest discover -s tests -v
不联网、不写队列，只验证包可导入、路径基准正确、审核页能渲染。
"""

from __future__ import annotations

import unittest

from core import paths


class StructureSmokeTest(unittest.TestCase):
    def test_root_paths_point_to_project(self) -> None:
        self.assertEqual(paths.ROOT.name, "auto-content")
        self.assertTrue(paths.DATA_DIR.is_dir())
        self.assertTrue(paths.TEMPLATES_DIR.is_dir())

    def test_all_layers_importable(self) -> None:
        from core import analytics  # noqa: F401,E402
        import app  # noqa: F401,E402
        from core import pipeline  # noqa: F401,E402
        from core import publish_plan  # noqa: F401,E402
        from publishers import wechat  # noqa: F401,E402

        self.assertTrue(callable(pipeline.load_queue))
        self.assertTrue(callable(publish_plan.today_plan))
        self.assertTrue(callable(wechat.to_wechat_html))
        self.assertTrue(callable(analytics.summarize))

    def test_review_page_renders(self) -> None:
        import app as web

        with web.app.test_client() as client:
            with client.session_transaction() as sess:
                sess["authed"] = True
            resp = client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertGreater(len(resp.get_data()), 1000)


if __name__ == "__main__":
    unittest.main()
