# -*- coding: utf-8 -*-
"""单元测试：覆盖 cooking_client.py v6 核心算法、协议兼容降级与 eval_benchmark.py。"""

import io
import json
import os
import sys
import tempfile
import types
import unittest
import urllib.error
from unittest import mock

import numpy as np
from PIL import Image

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)


def _ensure_cv2():
    try:
        import cv2  # noqa: F401
        return False
    except ModuleNotFoundError:
        cv2_stub = types.ModuleType("cv2")
        cv2_stub.COLOR_BGR2GRAY = 6
        cv2_stub.COLOR_BGR2RGB = 4
        cv2_stub.COLOR_RGB2BGR = 4
        cv2_stub.CV_64F = 6
        cv2_stub.IMWRITE_JPEG_QUALITY = 1
        cv2_stub.FONT_HERSHEY_SIMPLEX = 0
        cv2_stub.LINE_AA = 16
        cv2_stub.CAP_PROP_FPS = 5
        cv2_stub.CAP_PROP_POS_FRAMES = 1

        def resize(img, size):
            w, h = size
            mode = "RGB" if img.ndim == 3 else "L"
            pil = Image.fromarray(img.astype(np.uint8), mode=mode).resize((w, h))
            return np.array(pil)

        def cvtColor(img, code):
            if code == cv2_stub.COLOR_BGR2GRAY and img.ndim == 3:
                return np.mean(img, axis=2).astype(np.uint8)
            if img.ndim == 3 and img.shape[2] == 3:
                return img[:, :, ::-1].copy()
            return img

        def absdiff(a, b):
            return np.abs(a.astype(np.int16) - b.astype(np.int16)).astype(np.uint8)

        class _LapRes:
            def __init__(self, arr):
                self._arr = arr

            def var(self):
                return float(np.var(self._arr))

        def Laplacian(gray, dtype):
            g = gray.astype(np.float64)
            if g.shape[0] < 3 or g.shape[1] < 3:
                return _LapRes(np.zeros_like(g))
            lap = (
                -4 * g[1:-1, 1:-1]
                + g[:-2, 1:-1]
                + g[2:, 1:-1]
                + g[1:-1, :-2]
                + g[1:-1, 2:]
            )
            return _LapRes(lap)

        def imencode(ext, frame, params=None):
            buf = io.BytesIO()
            Image.fromarray(frame.astype(np.uint8)).save(buf, format="JPEG")
            return True, np.frombuffer(buf.getvalue(), dtype=np.uint8)

        def putText(img, text, org, fontFace, fontScale, color, thickness=1, lineType=0):
            return img

        def circle(img, center, radius, color, thickness=-1):
            return img

        cv2_stub.resize = resize
        cv2_stub.cvtColor = cvtColor
        cv2_stub.absdiff = absdiff
        cv2_stub.Laplacian = Laplacian
        cv2_stub.imencode = imencode
        cv2_stub.putText = putText
        cv2_stub.circle = circle
        cv2_stub.imshow = lambda *a, **kw: None
        cv2_stub.waitKey = lambda *a, **kw: 255
        cv2_stub.destroyAllWindows = lambda: None
        sys.modules["cv2"] = cv2_stub
        return True


USING_CV2_MOCK = _ensure_cv2()

import cooking_client as cc  # noqa: E402
import eval_benchmark as eb  # noqa: E402


class TestCookingClientV6(unittest.TestCase):
    def test_parse_sse_response_variants(self):
        sse = (
            'data: {"event": "thinking"}\n'
            'data: {"data": {"summary": "```json\\n{\\"status\\": \\"起泡\\", \\"step_done\\": false, \\"next_step\\": \\"继续\\"}\\n```"}}\n'
            'data: [DONE]\n'
        )
        parsed = cc.parse_sse_response(sse)
        self.assertEqual(parsed["status"], "起泡")
        self.assertFalse(parsed["step_done"])

        noisy = '说明文字如下：\n{"status": "出汁", "step_done": true, "next_step": "下蛋", "warning": "无", "voice": "可以下蛋"}\n谢谢'
        parsed2 = cc.parse_sse_response(noisy)
        self.assertTrue(parsed2["step_done"])
        self.assertEqual(parsed2["voice"], "可以下蛋")

    def test_protocol_auto_fallback_v6_to_v5(self):
        cfg = cc.AppConfig(api_url="https://example.invalid/invocations", token="tok", workflow_protocol="auto")
        client = cc.AgentArtsClient(cfg, "sess1234")
        seen_payloads = []

        class _FakeResp:
            def __init__(self, body: bytes):
                self._body = body

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=120):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            if "mode" in payload["inputs"]:
                raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b""))
            out = json.dumps({"data": {"summary": json.dumps({"status": "ok", "step_done": False, "next_step": "go"})}})
            return _FakeResp(f"data: {out}\n".encode("utf-8"))

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = client.invoke(
                mode="monitor",
                query="番茄炒蛋",
                dish="番茄炒蛋",
                step="第2步：热锅倒油",
                images=["data:image/jpeg;base64,abc"],
            )

        self.assertEqual(client.protocol, "v5")
        self.assertEqual(len(seen_payloads), 2)
        self.assertIn("mode", seen_payloads[0]["inputs"])
        self.assertEqual(set(seen_payloads[1]["inputs"].keys()), {"dish", "step", "image"})
        self.assertEqual(res["status"], "ok")

    def test_temporal_filmstrip_composition(self):
        f1 = np.zeros((120, 160, 3), dtype=np.uint8)
        f2 = np.full((120, 160, 3), 100, dtype=np.uint8)
        f3 = np.full((120, 160, 3), 200, dtype=np.uint8)
        samples = [(10.0, f1), (10.5, f1), (11.0, f2), (11.5, f2), (12.0, f3)]
        picked = cc.select_temporal_samples(samples, num_frames=3, span_sec=2.0)
        self.assertEqual(len(picked), 3)
        self.assertLess(picked[0][0], picked[1][0])
        self.assertLess(picked[1][0], picked[2][0])

        strip = cc.compose_filmstrip(picked, max_total_width=960, panel_label_height=24)
        self.assertEqual(strip.ndim, 3)
        self.assertGreater(strip.shape[1], 500)

    def test_roi_diff_ignores_outer_wall(self):
        a = np.zeros((100, 100), dtype=np.uint8)
        b = a.copy()
        # 只修改最外圈边缘（锅外台面），中心锅区完全不变
        b[:10, :] = 255
        diff_roi = cc.compute_roi_diff(a, b, roi_ratio=0.6)
        self.assertAlmostEqual(diff_roi, 0.0, places=5)

        # 修改中心锅区
        c = a.copy()
        c[35:65, 35:65] = 200
        diff_center = cc.compute_roi_diff(a, c, roi_ratio=0.6)
        self.assertGreater(diff_center, 0.1)

    def test_extract_timer_seconds_distinguishes_active_vs_passive(self):
        active_step = cc.RecipeStep(title="第4步：翻炒鸡蛋", is_timer_step=False)
        self.assertEqual(cc.extract_timer_seconds({"next_step": "快速翻炒30秒"}, active_step), 0)

        passive_res = {"next_step": "盖上锅盖小火焖2分钟"}
        self.assertEqual(cc.extract_timer_seconds(passive_res, active_step), 120)

        explicit_res = {"timer_seconds": "45秒", "next_step": "翻炒一下"}
        self.assertEqual(cc.extract_timer_seconds(explicit_res, active_step), 45)

        invalid_res = {"timer_seconds": "无", "next_step": "继续观察"}
        self.assertEqual(cc.extract_timer_seconds(invalid_res, active_step), 0)

    def test_voice_command_parsing(self):
        self.assertEqual(cc.VoiceCommandListener.parse_spoken_command("请进入下一步"), ("next", ""))
        self.assertEqual(cc.VoiceCommandListener.parse_spoken_command("暂停一下"), ("pause_on", ""))
        self.assertEqual(cc.VoiceCommandListener.parse_spoken_command("盐放多了怎么办")[0], "qa")
        self.assertIsNone(cc.VoiceCommandListener.parse_spoken_command("今天天气真好"))

    def test_priority_tts_queue_preempts_normal_items(self):
        tts = cc.PriorityTTSPlayer(enabled=True, dedup_seconds=6.0)
        # 不启动后台线程，直接测试优先级队列抢占与去重
        tts.enqueue("第1步：备菜", priority=1)
        tts.enqueue("第1步：备菜", priority=1)  # 应被去重
        self.assertEqual(tts._queue.qsize(), 1)
        tts.enqueue("注意安全！锅内冒黑烟", priority=0)
        # P0 入队后应清空普通 P1 项，仅剩 P0 项
        self.assertEqual(tts._queue.qsize(), 1)
        prio, _, msg = tts._queue.get_nowait()
        self.assertEqual(prio, 0)
        self.assertIn("冒黑烟", msg)

    def test_assistant_debounce_and_session_summary(self):
        cfg = cc.AppConfig(
            api_url="https://example.invalid",
            token="tok",
            capture_interval=0.01,
            confirm_times=2,
            min_step_seconds=0,
            frame_diff_threshold=0.0,
            blur_threshold=0.0,
            temporal_frames=1,
        )
        steps = [cc.RecipeStep(title="第1步：备菜"), cc.RecipeStep(title="第2步：热锅倒油")]

        class _FakeGrabber:
            kind = "image"
            ended = False
            paused = False

            def __init__(self):
                self._frm = np.full((120, 160, 3), 128, dtype=np.uint8)

            def get_samples(self):
                return [(1.0, self._frm)]

            def get_latest(self):
                return self._frm

        class _FakeClient:
            protocol = "v6"

            def __init__(self):
                self.calls = 0

            def invoke(self, **kwargs):
                self.calls += 1
                if kwargs.get("mode") == "review":
                    return {"score": 95, "voice_summary": "表现很棒"}
                return {
                    "status": "完成",
                    "step_done": True,
                    "next_step": "继续",
                    "warning": "无",
                    "voice": "好的",
                }

        tts = cc.PriorityTTSPlayer(enabled=False)
        recorder = cc.SessionRecorder("番茄炒蛋", "abcdef123456", enabled=False)
        assistant = cc.CookingAssistant(
            cfg=cfg,
            dish="番茄炒蛋",
            steps=steps,
            client=_FakeClient(),
            grabber=_FakeGrabber(),
            tts=tts,
            recorder=recorder,
            once=False,
            no_hud=True,
        )
        assistant.run()
        self.assertTrue(assistant.finished)
        # 2 步 × 每步 2 次确认 = 4 次监控调用
        self.assertEqual(recorder.api_calls, 4)

    def test_eval_benchmark_synthetic_dry_run(self):
        frames = eb._generate_synthetic_frames(30)
        cfg = cc.AppConfig()
        steps = cc.load_local_recipes()["番茄炒蛋"]
        r_v5 = eb.evaluate_strategy(
            "v5",
            frames=frames,
            dish="番茄炒蛋",
            steps=steps,
            cfg=cfg,
            client=None,
            temporal_frames=1,
            diff_thresh=0.0,
            blur_thresh=0.0,
            heartbeat_sec=9999.0,
            confirm_times=1,
            live=False,
            ground_truth={},
        )
        r_v6 = eb.evaluate_strategy(
            "v6",
            frames=frames,
            dish="番茄炒蛋",
            steps=steps,
            cfg=cfg,
            client=None,
            temporal_frames=3,
            diff_thresh=0.015,
            blur_thresh=40.0,
            heartbeat_sec=6.0,
            confirm_times=2,
            live=False,
            ground_truth={},
        )
        self.assertLess(r_v6["api_calls"], r_v5["api_calls"])
        self.assertGreater(r_v6["api_save_ratio"], 0.15)
        md = eb.render_markdown_report([r_v5, r_v6], "番茄炒蛋", "synthetic")
        self.assertIn("| v5 |", md)
        self.assertIn("| v6 |", md)


if __name__ == "__main__":
    print(f"Running unit tests (cv2_mock={USING_CV2_MOCK})")
    unittest.main(verbosity=2)
