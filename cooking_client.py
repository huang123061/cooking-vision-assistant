# -*- coding: utf-8 -*-
"""
厨艺视觉助手 · 客户端 v6（参赛级）

核心能力（v6 相比 v5 升级）：
  1. 非阻塞多线程架构：独立采图线程 + 独立推理线程 + 30fps 流畅 HUD，解决接口阻塞与帧积压滞后
  2. 多帧时序拼接（Temporal Filmstrip）：自动采样最近 N 帧拼成时间序列对比图（T-2s | T-1s | NOW）
  3. ROI 自适应帧过滤 + 心跳兜底：聚焦锅具中心区域算变化与清晰度，并在静止超时时强制心跳检测
  4. 优先级语音队列 + 焦距无感播放：安全警告（P0）可打断普通引导，Windows 内置 MCI 静默播报不弹播放器
  5. 非阻塞计时器 + 持续安全看护：焖煮/静置倒计时期间画面与安全监测保持在线
  6. 统一数据源与多模式路由：支持动态规划菜谱（init）、监控（monitor）、翻车补救（qa_rescue）、出锅复盘（review），且向下兼容 v5 协议
  7. 免手控制与遥测日志：支持键盘快捷键与可选离线/在线语音口令，自动落盘 .jsonl / .json 评测数据

用法：
  python cooking_client.py 番茄炒蛋
  python cooking_client.py 宫保鸡丁 --dynamic-recipe
  python cooking_client.py 番茄炒蛋 --source 锅.jpg --once --no-tts
  python cooking_client.py 番茄炒蛋 --source 炒菜.mp4 --frames 3
  python cooking_client.py 番茄炒蛋 --voice-cmd
"""

from __future__ import annotations

import argparse
import base64
from collections import deque
from dataclasses import dataclass, field
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

import cv2
import numpy as np

try:
    from PIL import Image, ImageDraw, ImageFont

    HAS_PIL = True
except Exception:
    HAS_PIL = False

# Windows 控制台中文乱码修复
if sys.platform == "win32":
    os.system("chcp 65001 >nul 2>&1")
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_RECIPES: dict[str, list[dict]] = {
    "番茄炒蛋": [
        {"title": "第1步：备菜（番茄切块，鸡蛋打散加盐）", "criteria": "碗中可见打散的均匀蛋液，盘中或案板可见切好的番茄块", "expected_sec": 60, "is_timer_step": False},
        {"title": "第2步：热锅倒油", "criteria": "锅底铺满食用油，油面微亮出现细纹或微热气", "expected_sec": 25, "is_timer_step": False},
        {"title": "第3步：下蛋液", "criteria": "蛋液已倒入油锅中，底部边缘开始起泡定型", "expected_sec": 15, "is_timer_step": False},
        {"title": "第4步：翻炒鸡蛋", "criteria": "蛋液基本凝固成金黄蓬松块状，无明显生蛋液", "expected_sec": 35, "is_timer_step": False},
        {"title": "第5步：盛出鸡蛋", "criteria": "炒好鸡蛋已盛出，锅底基本清空", "expected_sec": 15, "is_timer_step": False},
        {"title": "第6步：炒番茄", "criteria": "番茄块炒至边缘软塌并出明显红色番茄汁", "expected_sec": 60, "is_timer_step": False},
        {"title": "第7步：混合", "criteria": "鸡蛋已倒回锅中与番茄汁充分翻拌均匀", "expected_sec": 30, "is_timer_step": False},
        {"title": "第8步：调味出锅", "criteria": "完成调味收汁，准备盛盘或已盛盘", "expected_sec": 25, "is_timer_step": False},
    ],
    "青椒肉丝": [
        {"title": "第1步：备菜（肉丝腌制，青椒切丝）", "criteria": "可见腌制好的肉丝与青椒丝", "expected_sec": 60, "is_timer_step": False},
        {"title": "第2步：热锅倒油", "criteria": "锅底倒油烧热出现油纹", "expected_sec": 25, "is_timer_step": False},
        {"title": "第3步：滑炒肉丝", "criteria": "肉丝下锅滑散并全部变色熟透", "expected_sec": 45, "is_timer_step": False},
        {"title": "第4步：盛出肉丝", "criteria": "熟肉丝已盛出，锅内基本清空", "expected_sec": 15, "is_timer_step": False},
        {"title": "第5步：炒青椒", "criteria": "青椒丝炒至表皮微起虎皮纹、略微变软断生", "expected_sec": 45, "is_timer_step": False},
        {"title": "第6步：合炒", "criteria": "肉丝倒回锅中与青椒翻炒融合", "expected_sec": 30, "is_timer_step": False},
        {"title": "第7步：调味出锅", "criteria": "完成调味翻匀入味，准备出锅", "expected_sec": 25, "is_timer_step": False},
    ],
    "蛋炒饭": [
        {"title": "第1步：备菜（打蛋、米饭打散）", "criteria": "蛋液打散且米饭拨散无明显大结块", "expected_sec": 45, "is_timer_step": False},
        {"title": "第2步：热锅倒油", "criteria": "锅内倒油烧热，油面发亮", "expected_sec": 25, "is_timer_step": False},
        {"title": "第3步：炒蛋", "criteria": "蛋液倒入锅中炒至半凝固或金黄碎块", "expected_sec": 30, "is_timer_step": False},
        {"title": "第4步：下饭翻炒", "criteria": "米饭下锅压散翻炒，米粒分明裹上蛋液呈金黄色", "expected_sec": 75, "is_timer_step": False},
        {"title": "第5步：调味", "criteria": "加入盐或酱油翻炒均匀", "expected_sec": 25, "is_timer_step": False},
        {"title": "第6步：撒葱出锅", "criteria": "撒入葱花翻拌出香味即可出锅", "expected_sec": 20, "is_timer_step": False},
    ],
}


# ==================== 配置管理 ====================
def load_env(path: str) -> dict[str, str]:
    env: dict[str, str] = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


@dataclass
class AppConfig:
    api_url: str = ""
    token: str = ""
    session: str = ""
    workflow_protocol: str = "auto"  # auto | v6 | v5
    use_dynamic_recipe: bool = True
    capture_interval: float = 1.0
    max_width: int = 640
    jpeg_quality: int = 80
    temporal_frames: int = 3
    temporal_span_sec: float = 2.0
    frame_diff_threshold: float = 0.015
    roi_ratio: float = 0.65
    blur_threshold: float = 40.0
    max_idle_heartbeat_sec: float = 6.0
    confirm_times: int = 2
    min_step_seconds: int = 4
    timer_safety_check_sec: float = 6.0
    tts_dedup_seconds: float = 6.0
    enable_voice_cmd: bool = False
    camera_index: int = 0

    @classmethod
    def from_env(cls, env_path: str | None = None) -> "AppConfig":
        env = load_env(env_path or os.path.join(BASE_DIR, ".env"))

        def get(key: str, default: str = "") -> str:
            return env.get(key) or os.environ.get(key, default)

        def get_bool(key: str, default: bool) -> bool:
            val = get(key, "")
            if not val:
                return default
            return val.lower() in ("1", "true", "yes", "on")

        def get_float(key: str, default: float) -> float:
            try:
                return float(get(key, str(default)))
            except ValueError:
                return default

        def get_int(key: str, default: int) -> int:
            try:
                return int(float(get(key, str(default))))
            except ValueError:
                return default

        return cls(
            api_url=get("API_URL"),
            token=get("TOKEN"),
            session=get("SESSION"),
            workflow_protocol=get("WORKFLOW_PROTOCOL", "auto").lower(),
            use_dynamic_recipe=get_bool("USE_DYNAMIC_RECIPE", True),
            capture_interval=max(0.3, get_float("CAPTURE_INTERVAL", 1.0)),
            max_width=max(240, get_int("MAX_WIDTH", 640)),
            jpeg_quality=min(95, max(40, get_int("JPEG_QUALITY", 80))),
            temporal_frames=max(1, min(4, get_int("TEMPORAL_FRAMES", 3))),
            temporal_span_sec=max(0.5, get_float("TEMPORAL_SPAN_SEC", 2.0)),
            frame_diff_threshold=max(0.0, get_float("FRAME_DIFF_THRESHOLD", 0.015)),
            roi_ratio=min(1.0, max(0.25, get_float("ROI_RATIO", 0.65))),
            blur_threshold=max(0.0, get_float("BLUR_THRESHOLD", 40.0)),
            max_idle_heartbeat_sec=max(1.5, get_float("MAX_IDLE_HEARTBEAT_SEC", 6.0)),
            confirm_times=max(1, get_int("CONFIRM_TIMES", 2)),
            min_step_seconds=max(0, get_int("MIN_STEP_SECONDS", 4)),
            timer_safety_check_sec=max(2.0, get_float("TIMER_SAFETY_CHECK_SEC", 6.0)),
            tts_dedup_seconds=max(0.0, get_float("TTS_DEDUP_SECONDS", 6.0)),
            enable_voice_cmd=get_bool("ENABLE_VOICE_CMD", False),
            camera_index=max(0, get_int("CAMERA_INDEX", 0)),
        )


@dataclass
class RecipeStep:
    title: str
    criteria: str = ""
    expected_sec: int = 30
    is_timer_step: bool = False

    @classmethod
    def from_any(cls, item: dict | str, index: int = 1) -> "RecipeStep":
        if isinstance(item, str):
            return cls(title=item)
        return cls(
            title=str(item.get("title") or f"第{index}步"),
            criteria=str(item.get("criteria") or ""),
            expected_sec=int(item.get("expected_sec") or 30),
            is_timer_step=bool(item.get("is_timer_step", False)),
        )


def load_local_recipes(path: str | None = None) -> dict[str, list[RecipeStep]]:
    recipe_file = path or os.path.join(BASE_DIR, "recipes.json")
    raw = DEFAULT_RECIPES
    if os.path.exists(recipe_file):
        try:
            with open(recipe_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict) and loaded:
                    raw = loaded
        except Exception as e:
            print(f"⚠️ 读取 recipes.json 失败，使用内置菜谱：{e}")
    return {
        dish: [RecipeStep.from_any(s, i + 1) for i, s in enumerate(steps)]
        for dish, steps in raw.items()
        if isinstance(steps, list) and steps
    }


# ==================== 视觉处理与时序拼接 ====================
def crop_center_roi(gray: np.ndarray, roi_ratio: float = 0.65) -> np.ndarray:
    """聚焦中心锅具 ROI，避免周围静态墙面/台面稀释变化幅度。"""
    if roi_ratio >= 0.99:
        return gray
    h, w = gray.shape[:2]
    ch = max(1, int(h * roi_ratio))
    cw = max(1, int(w * roi_ratio))
    y0 = (h - ch) // 2
    x0 = (w - cw) // 2
    return gray[y0 : y0 + ch, x0 : x0 + cw]


def gray_resize(frame: np.ndarray, size: int) -> np.ndarray:
    return cv2.cvtColor(cv2.resize(frame, (size, size)), cv2.COLOR_BGR2GRAY)


def compute_roi_diff(prev_gray: np.ndarray, curr_gray: np.ndarray, roi_ratio: float = 0.65) -> float:
    a = crop_center_roi(prev_gray, roi_ratio)
    b = crop_center_roi(curr_gray, roi_ratio)
    return float(cv2.absdiff(a, b).mean()) / 255.0


def compute_blur_score(gray: np.ndarray, roi_ratio: float = 0.65) -> float:
    roi = crop_center_roi(gray, roi_ratio)
    return float(cv2.Laplacian(roi, cv2.CV_64F).var())


def select_temporal_samples(
    samples: list[tuple[float, np.ndarray]],
    num_frames: int = 3,
    span_sec: float = 2.0,
) -> list[tuple[float, np.ndarray]]:
    """从缓冲帧中按时间窗口等距挑选最近 N 帧（从旧到新）。"""
    if not samples:
        return []
    if num_frames <= 1 or len(samples) == 1:
        return [samples[-1]]

    latest_ts = samples[-1][0]
    targets = [
        latest_ts - span_sec * (num_frames - 1 - i) / (num_frames - 1)
        for i in range(num_frames)
    ]
    chosen: list[tuple[float, np.ndarray]] = []
    used_indices: set[int] = set()
    for t in targets:
        best_idx = min(range(len(samples)), key=lambda idx: abs(samples[idx][0] - t))
        if best_idx not in used_indices:
            used_indices.add(best_idx)
            chosen.append(samples[best_idx])
    chosen.sort(key=lambda item: item[0])
    return chosen


def compose_filmstrip(
    samples: list[tuple[float, np.ndarray]],
    max_total_width: int = 960,
    panel_label_height: int = 24,
) -> np.ndarray:
    """将多帧拼成一张横向时序条带图，标注 T-Xs / NOW 供多模态模型感知动态动作。"""
    if not samples:
        raise ValueError("samples 不能为空")
    if len(samples) == 1:
        return samples[0][1]

    latest_ts = samples[-1][0]
    n = len(samples)
    divider_w = 4
    panel_w = max(160, (max_total_width - divider_w * (n - 1)) // n)

    base_h, base_w = samples[-1][1].shape[:2]
    panel_h = max(90, int(base_h * (panel_w / max(1, base_w))))

    panels: list[np.ndarray] = []
    for idx, (ts, frm) in enumerate(samples):
        resized = cv2.resize(frm, (panel_w, panel_h))
        bar = np.full((panel_label_height, panel_w, 3), 24, dtype=np.uint8)
        dt = max(0.0, latest_ts - ts)
        label = "NOW" if idx == n - 1 or dt < 0.15 else f"T-{dt:.1f}s"
        cv2.putText(
            bar,
            label,
            (8, panel_label_height - 7),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (120, 255, 160) if label == "NOW" else (220, 220, 220),
            1,
            cv2.LINE_AA,
        )
        panels.append(np.vstack([resized, bar]))
        if idx < n - 1:
            divider = np.full((panel_h + panel_label_height, divider_w, 3), 45, dtype=np.uint8)
            panels.append(divider)

    return np.hstack(panels)


def encode_frame(frame: np.ndarray, max_width: int = 640, jpeg_quality: int = 80) -> str:
    h, w = frame.shape[:2]
    if w > max_width:
        scale = max_width / w
        frame = cv2.resize(frame, (max_width, max(1, int(h * scale))))
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
    if not ok:
        raise RuntimeError("图片编码失败")
    return base64.b64encode(buf.tobytes()).decode("ascii")


def imread_unicode(path: str):
    """支持中文路径的图片读取（cv2.imread 在 Windows 下读不了中文路径）。"""
    try:
        data = np.fromfile(path, dtype=np.uint8)
        if data.size == 0:
            return None
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:
        return None


# ==================== SSE & JSON 鲁棒解析 ====================
def _extract_json_from_text(text: str) -> dict | None:
    if not isinstance(text, str):
        return None
    s = text.strip()
    if not s:
        return None
    if "```" in s:
        parts = s.split("```")
        for part in parts:
            cand = part.strip()
            if cand.startswith("json"):
                cand = cand[4:].strip()
            if cand.startswith("{") and cand.endswith("}"):
                try:
                    obj = json.loads(cand)
                    if isinstance(obj, dict):
                        return obj
                except Exception:
                    pass
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    match = re.search(r"\{[\s\S]*\}", s)
    if match:
        try:
            obj = json.loads(match.group(0))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _coerce_dict(val) -> dict | None:
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        return _extract_json_from_text(val)
    return None


def parse_sse_response(raw_text: str) -> dict:
    """兼容流式 SSE 与普通 JSON 响应，提取最后一个有效的结构化 JSON 字典。"""
    last_valid: dict = {}
    lines = raw_text.splitlines()
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s.startswith("data:"):
            s = s[5:].strip()
        if s in ("[DONE]", "DONE"):
            continue
        try:
            obj = json.loads(s)
        except Exception:
            maybe = _extract_json_from_text(s)
            if maybe:
                last_valid = maybe
            continue

        if not isinstance(obj, dict):
            continue

        data_node = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        for candidate in (
            data_node.get("summary"),
            data_node.get("outputs"),
            data_node.get("result"),
            obj.get("outputs"),
            obj.get("result"),
            obj,
        ):
            parsed = _coerce_dict(candidate)
            if parsed and any(
                k in parsed for k in ("status", "step_done", "next_step", "steps", "score", "answer", "voice")
            ):
                last_valid = parsed
                break

    if not last_valid:
        parsed = _extract_json_from_text(raw_text)
        if parsed:
            return parsed
    return last_valid


# ==================== AgentArts 客户端 ====================
class AgentArtsClient:
    """封装与华为云 AgentArts 工作流的通信，支持 v6 多模式与 v5 自动降级。"""

    def __init__(self, cfg: AppConfig, session_id: str):
        self.cfg = cfg
        self.session_id = session_id
        self.protocol = cfg.workflow_protocol  # "auto" | "v6" | "v5"
        self._lock = threading.Lock()

    def _post_raw(self, payload: dict, timeout: int = 120) -> dict:
        req = urllib.request.Request(
            self.cfg.api_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.cfg.token}",
                "x-hw-agentarts-session-id": self.session_id,
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="ignore")
        return parse_sse_response(text)

    def _build_v5_payload(self, query: str, dish: str, step: str, images: list[str]) -> dict:
        return {
            "query": query,
            "inputs": {
                "dish": dish,
                "step": step,
                "image": images,
            },
        }

    def _build_v6_payload(
        self,
        *,
        mode: str,
        query: str,
        dish: str,
        step: str,
        images: list[str],
        step_id: int = 0,
        step_criteria: str = "",
        elapsed_sec: int = 0,
        need_rag: bool = False,
        prev_status: str = "",
        temporal_frames: int = 1,
        question: str = "",
        metrics_summary: str = "",
    ) -> dict:
        return {
            "query": query,
            "inputs": {
                "mode": mode,
                "dish": dish,
                "step": step,
                "step_id": step_id,
                "step_criteria": step_criteria,
                "elapsed_sec": elapsed_sec,
                "need_rag": need_rag,
                "prev_status": prev_status,
                "temporal_frames": temporal_frames,
                "question": question,
                "metrics_summary": metrics_summary,
                "image": images,
            },
        }

    def invoke(
        self,
        *,
        mode: str,
        query: str,
        dish: str,
        step: str,
        images: list[str],
        step_id: int = 0,
        step_criteria: str = "",
        elapsed_sec: int = 0,
        need_rag: bool = False,
        prev_status: str = "",
        temporal_frames: int = 1,
        question: str = "",
        metrics_summary: str = "",
        timeout: int = 120,
    ) -> dict:
        with self._lock:
            proto = self.protocol

        if proto == "v5":
            payload = self._build_v5_payload(query, dish, step, images)
            return self._post_raw(payload, timeout=timeout)

        payload_v6 = self._build_v6_payload(
            mode=mode,
            query=query,
            dish=dish,
            step=step,
            images=images,
            step_id=step_id,
            step_criteria=step_criteria,
            elapsed_sec=elapsed_sec,
            need_rag=need_rag,
            prev_status=prev_status,
            temporal_frames=temporal_frames,
            question=question,
            metrics_summary=metrics_summary,
        )
        try:
            return self._post_raw(payload_v6, timeout=timeout)
        except urllib.error.HTTPError as e:
            if proto == "auto" and e.code in (400, 422):
                e.close()
                print("⚠️ 检测到云端工作流暂未开启 v6 扩展入参，自动切换兼容模式 v5")
                with self._lock:
                    self.protocol = "v5"
                return self._post_raw(self._build_v5_payload(query, dish, step, images), timeout=timeout)
            raise

    def init_recipe(self, dish: str) -> list[RecipeStep] | None:
        if self.protocol == "v5":
            return None
        try:
            res = self.invoke(
                mode="init",
                query=f"规划菜谱：{dish}",
                dish=dish,
                step="__INIT__",
                images=[],
                need_rag=True,
                timeout=60,
            )
        except Exception as e:
            print(f"⚠️ 动态菜谱规划失败，将回退本地菜谱：{e}")
            return None

        steps_raw = res.get("steps")
        if isinstance(steps_raw, list) and steps_raw:
            return [RecipeStep.from_any(s, i + 1) for i, s in enumerate(steps_raw)]
        return None


# ==================== 优先级非阻塞语音系统 ====================
class PriorityTTSPlayer:
    """支持安全警告打断（P0）与去重（P1）的非阻塞语音播放器。"""

    def __init__(self, enabled: bool = True, dedup_seconds: float = 6.0):
        self.enabled = enabled
        self.dedup_seconds = dedup_seconds
        self._queue: queue.PriorityQueue[tuple[int, int, str]] = queue.PriorityQueue()
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._interrupt_event = threading.Event()
        self._last_spoken: dict[int, tuple[str, float]] = {}
        self._last_any_text: str = ""
        self._speaking = False
        self._mci_alias: str | None = None
        self._mci_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self):
        if not self.enabled or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def stop(self, wait_drain: bool = False, wait_timeout: float = 15.0):
        if wait_drain and self.enabled:
            deadline = time.time() + wait_timeout
            while time.time() < deadline and not self._stop_event.is_set():
                if self._queue.empty() and not self._speaking:
                    break
                time.sleep(0.15)
        self._stop_event.set()
        self._interrupt_event.set()
        self._stop_mci()
        self._queue.put((99, 0, ""))
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def enqueue(self, text: str, priority: int = 1, force: bool = False):
        if not self.enabled or not text:
            return
        text = text.strip()
        if not text or text == "无":
            return

        now = time.time()
        dedup_win = 3.5 if priority == 0 else self.dedup_seconds
        last = self._last_spoken.get(priority)
        if not force and last and last[0] == text and (now - last[1]) < dedup_win:
            return
        self._last_spoken[priority] = (text, now)
        if priority >= 1:
            self._last_any_text = text

        if priority == 0:
            self._interrupt_event.set()
            self._stop_mci()
            self._drain_normal_items()

        with self._seq_lock:
            self._seq += 1
            seq = self._seq
        self._queue.put((priority, seq, text))

    def replay_last(self):
        if self._last_any_text:
            self.enqueue(self._last_any_text, priority=1, force=True)

    def _drain_normal_items(self):
        kept: list[tuple[int, int, str]] = []
        while True:
            try:
                item = self._queue.get_nowait()
                if item[0] == 0:
                    kept.append(item)
            except queue.Empty:
                break
        for item in kept:
            self._queue.put(item)

    def _worker(self):
        while not self._stop_event.is_set():
            try:
                priority, _, text = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if self._stop_event.is_set() or not text:
                continue
            self._interrupt_event.clear()
            self._speaking = True
            try:
                self._speak_blocking(text, interruptible=(priority > 0))
            finally:
                self._speaking = False

    def _speak_blocking(self, text: str, interruptible: bool = True):
        if self._play_edge_tts(text, interruptible=interruptible):
            return
        self._play_offline_sapi(text)

    def _play_edge_tts(self, text: str, interruptible: bool = True) -> bool:
        mp3_path = ""
        try:
            import asyncio

            import edge_tts

            fd, mp3_path = tempfile.mkstemp(suffix=".mp3", prefix="cook_tts_")
            os.close(fd)

            async def _gen():
                comm = edge_tts.Communicate(text, "zh-CN-XiaoxiaoNeural")
                await asyncio.wait_for(comm.save(mp3_path), timeout=15)

            asyncio.run(_gen())
            if not os.path.exists(mp3_path) or os.path.getsize(mp3_path) == 0:
                return False

            if sys.platform == "win32":
                return self._play_mp3_winmm(mp3_path, interruptible=interruptible)
            return False
        except Exception:
            return False
        finally:
            if mp3_path and os.path.exists(mp3_path):
                try:
                    os.remove(mp3_path)
                except OSError:
                    pass

    def _play_mp3_winmm(self, path: str, interruptible: bool = True) -> bool:
        try:
            import ctypes

            winmm = ctypes.windll.winmm
            alias = f"cook_tts_{int(time.time() * 1000) % 1000000}"

            def mci(cmd: str) -> tuple[int, str]:
                buf = ctypes.create_unicode_buffer(256)
                err = winmm.mciSendStringW(cmd, buf, 255, 0)
                return err, buf.value

            err, _ = mci(f'open "{path}" type mpegvideo alias {alias}')
            if err != 0:
                return False
            with self._mci_lock:
                self._mci_alias = alias
            try:
                err, _ = mci(f"play {alias}")
                if err != 0:
                    return False
                while not self._stop_event.is_set():
                    if interruptible and self._interrupt_event.is_set():
                        break
                    err, mode = mci(f"status {alias} mode")
                    if err != 0 or mode.lower() != "playing":
                        break
                    time.sleep(0.08)
                return True
            finally:
                mci(f"stop {alias}")
                mci(f"close {alias}")
                with self._mci_lock:
                    if self._mci_alias == alias:
                        self._mci_alias = None
        except Exception:
            return False

    def _stop_mci(self):
        if sys.platform != "win32":
            return
        with self._mci_lock:
            alias = self._mci_alias
        if alias:
            try:
                import ctypes

                ctypes.windll.winmm.mciSendStringW(f"stop {alias}", None, 0, 0)
            except Exception:
                pass

    @staticmethod
    def _play_offline_sapi(text: str):
        fd, p = tempfile.mkstemp(suffix=".txt", prefix="cook_sapi_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            safe_path = p.replace("'", "''")
            ps = (
                "Add-Type -AssemblyName System.Speech; "
                f"$t = Get-Content -Raw -Encoding UTF8 '{safe_path}'; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                "$s.Speak($t)"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        except Exception:
            pass
        finally:
            try:
                os.remove(p)
            except OSError:
                pass


# ==================== 计时器识别（规避主动翻炒误触发） ====================
PASSIVE_WAIT_RE = re.compile(r"(焖|炖|煮|蒸|腌|静置|泡|醒|熬|煲|晾|浸泡)")


def extract_timer_seconds(result: dict, step: RecipeStep) -> int:
    raw_explicit = result.get("timer_seconds")
    if raw_explicit not in (None, "", 0, "0", "无", False):
        try:
            explicit = int(float(raw_explicit))
            if explicit > 0:
                return min(3600, explicit)
        except (TypeError, ValueError):
            m_exp = re.search(r"(\d+(?:\.\d+)?)", str(raw_explicit))
            if m_exp:
                val = int(float(m_exp.group(1)))
                if "分" in str(raw_explicit):
                    val *= 60
                if val > 0:
                    return min(3600, val)
    next_step = str(result.get("next_step") or "")
    if not next_step:
        return 0
    if not step.is_timer_step and not PASSIVE_WAIT_RE.search(next_step):
        return 0
    m = re.search(r"(\d+(?:\.\d+)?)\s*分钟", next_step)
    if m:
        return min(3600, max(1, int(float(m.group(1)) * 60)))
    m = re.search(r"(\d+(?:\.\d+)?)\s*秒", next_step)
    if m:
        return min(3600, max(1, int(float(m.group(1)))))
    return 0


# ==================== HUD 渲染（字体按字号缓存） ====================
_FONT_CACHE: dict[int, object] = {}


def get_font(size: int = 24):
    if size in _FONT_CACHE:
        return _FONT_CACHE[size]
    if not HAS_PIL:
        return None
    for p in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf", "C:/Windows/Fonts/simsun.ttc"):
        try:
            font = ImageFont.truetype(p, size)
            _FONT_CACHE[size] = font
            return font
        except Exception:
            continue
    return None


def draw_hud(
    frame: np.ndarray,
    *,
    dish: str,
    step_idx: int,
    total_steps: int,
    step_title: str,
    elapsed_sec: int,
    status: str,
    next_step: str,
    warning: str,
    ai_state: str,
    timer_remain: int,
    stats_text: str,
    paused: bool,
    qa_banner: str = "",
) -> np.ndarray:
    if not HAS_PIL:
        return frame
    font_lg = get_font(26)
    font_md = get_font(20)
    font_sm = get_font(16)
    if font_lg is None or font_md is None or font_sm is None:
        return frame

    img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).convert("RGBA")
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)

    top_h = 178 if not qa_banner else 212
    od.rectangle([0, 0, img.width, top_h], fill=(12, 16, 24, 175))
    od.rectangle([0, img.height - 34, img.width, img.height], fill=(12, 16, 24, 185))
    img = Image.alpha_composite(img, overlay).convert("RGB")
    d = ImageDraw.Draw(img)

    # 进度条
    ratio = min(1.0, max(0.0, (step_idx + 1) / max(1, total_steps)))
    bar_w = img.width - 32
    d.rectangle([16, 12, 16 + bar_w, 20], fill=(60, 65, 80))
    d.rectangle([16, 12, 16 + int(bar_w * ratio), 20], fill=(64, 200, 120))

    header = f"{dish}  [{step_idx + 1}/{total_steps}]  已用 {elapsed_sec}s"
    if paused:
        header += "  [已暂停]"
    elif timer_remain > 0:
        mins, secs = divmod(timer_remain, 60)
        header += f"  倒计时 {mins:02d}:{secs:02d}"
    d.text((16, 28), header, font=font_lg, fill=(255, 255, 255))

    d.text((16, 64), f"当前：{step_title}", font=font_md, fill=(130, 235, 170))
    _st_txt = f"状态：{status or '观察中...'}"
    _s_size = 20
    _s_font = get_font(_s_size)
    while _s_size > 12 and _s_font.getlength(_st_txt) > img.width - 40:
        _s_size -= 1
        _s_font = get_font(_s_size)
    d.text((16, 94), _st_txt, font=_s_font, fill=(235, 235, 235))
    _guide_txt = f"指导：{next_step or '等待工作流反馈...'}"
    _g_size = 20
    _g_font = get_font(_g_size)
    while _g_size > 12 and _g_font.getlength(_guide_txt) > img.width - 40:
        _g_size -= 1
        _g_font = get_font(_g_size)
    d.text((16, 124), _guide_txt, font=_g_font, fill=(255, 225, 130))
    d.text((16, 152), f"{ai_state}   |   {stats_text}", font=font_sm, fill=(175, 190, 210))
    if qa_banner:
        d.text((16, 180), f"💬 补救：{qa_banner}", font=font_md, fill=(120, 210, 255))

    if warning and warning != "无":
        d.rectangle([0, 0, img.width - 1, img.height - 1], outline=(255, 45, 45), width=8)
        d.rectangle([12, img.height - 84, img.width - 12, img.height - 40], fill=(170, 20, 20))
        _wn_txt = f"注意：{warning}"
        _w_size = 20
        _w_font = get_font(_w_size)
        while _w_size > 12 and _w_font.getlength(_wn_txt) > img.width - 60:
            _w_size -= 1
            _w_font = get_font(_w_size)
        d.text((22, img.height - 76), _wn_txt, font=_w_font, fill=(255, 255, 255))

    hotkeys = "[N]下一步  [P]上一步  [Space]暂停  [R]重播  [T]跳计时  [A]问补救  [Q]退出"
    d.text((14, img.height - 27), hotkeys, font=font_sm, fill=(200, 210, 220))
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


# ==================== 遥测日志记录 ====================
class SessionRecorder:
    """自动落盘每轮调用与过滤统计，便于复盘与比赛评估。"""

    def __init__(self, dish: str, session_id: str, enabled: bool = True):
        self.dish = dish
        self.session_id = session_id
        self.enabled = enabled
        self.start_ts = time.time()
        self.frames_seen = 0
        self.skipped_static = 0
        self.skipped_blur = 0
        self.api_calls = 0
        self.heartbeat_calls = 0
        self.api_errors = 0
        self.warnings: list[dict] = []
        self.latencies_ms: list[int] = []
        self.step_durations: dict[str, int] = {}

        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe_dish = re.sub(r'[\\/:*?"<>|]+', "_", dish)
        self.log_path = os.path.join(BASE_DIR, "logs", f"{stamp}_{safe_dish}_{session_id[:8]}.jsonl")
        self.report_path = os.path.join(BASE_DIR, "reports", f"{stamp}_{safe_dish}_{session_id[:8]}.json")
        if self.enabled:
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
            os.makedirs(os.path.dirname(self.report_path), exist_ok=True)

    def log_event(self, event: dict):
        if not self.enabled:
            return
        payload = {"ts": round(time.time(), 3), **event}
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def build_summary(self, review_result: dict | None = None) -> dict:
        lat_sorted = sorted(self.latencies_ms)
        p50 = lat_sorted[len(lat_sorted) // 2] if lat_sorted else 0
        p95 = lat_sorted[min(len(lat_sorted) - 1, int(len(lat_sorted) * 0.95))] if lat_sorted else 0
        skipped_total = self.skipped_static + self.skipped_blur
        denom = max(1, skipped_total + self.api_calls)
        return {
            "dish": self.dish,
            "session_id": self.session_id,
            "total_duration_sec": int(time.time() - self.start_ts),
            "frames_seen": self.frames_seen,
            "skipped_static": self.skipped_static,
            "skipped_blur": self.skipped_blur,
            "api_calls": self.api_calls,
            "heartbeat_calls": self.heartbeat_calls,
            "api_errors": self.api_errors,
            "api_save_ratio": round(skipped_total / denom, 4),
            "latency_p50_ms": p50,
            "latency_p95_ms": p95,
            "warnings_count": len(self.warnings),
            "step_durations_sec": self.step_durations,
            "review": review_result or {},
        }

    def save_summary(self, review_result: dict | None = None) -> dict:
        summary = self.build_summary(review_result)
        if self.enabled:
            try:
                with open(self.report_path, "w", encoding="utf-8") as f:
                    json.dump(summary, f, ensure_ascii=False, indent=2)
            except OSError:
                pass
        return summary


# ==================== 独立采图线程（避免积压滞后） ====================
class FrameGrabber:
    def __init__(self, source: str | None, camera_index: int = 0, buffer_size: int = 60):
        self.source = source
        self.camera_index = camera_index
        self.buffer: deque[tuple[float, np.ndarray]] = deque(maxlen=buffer_size)
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.paused = False
        self.kind = "camera"
        self.holder = None
        self.fps = 20.0
        self.read_failures = 0
        self.ended = False
        self._thread: threading.Thread | None = None

    def open(self):
        if self.source:
            ext = os.path.splitext(self.source)[1].lower()
            if ext in (".jpg", ".jpeg", ".png", ".bmp", ".webp"):
                img = imread_unicode(self.source)
                if img is None:
                    raise RuntimeError("无法打开图片：" + self.source)
                self.kind = "image"
                self.holder = img
                with self.lock:
                    self.buffer.append((time.time(), img.copy()))
                return
            cap = cv2.VideoCapture(self.source)
            if cap.isOpened():
                self.kind = "video"
                self.holder = cap
                fps = cap.get(cv2.CAP_PROP_FPS) or 20.0
                self.fps = fps if 1.0 <= fps <= 60.0 else 20.0
                return
            cap.release()
            img = imread_unicode(self.source)
            if img is not None:
                self.kind = "image"
                self.holder = img
                with self.lock:
                    self.buffer.append((time.time(), img.copy()))
                return
            raise RuntimeError("无法打开文件：" + self.source)

        cap = cv2.VideoCapture(self.camera_index)
        if not cap.isOpened():
            raise RuntimeError("打不开摄像头（可用 --source 指定图片或视频）")
        self.kind = "camera"
        self.holder = cap
        self.fps = 25.0

    def start(self):
        self.open()
        if self.kind == "image":
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        interval = 1.0 / max(1.0, self.fps)
        while not self.stop_event.is_set():
            if self.paused and self.kind == "video":
                time.sleep(0.1)
                continue
            ok, frame = self.holder.read()
            if not ok:
                if self.kind == "video":
                    self.holder.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    continue
                self.read_failures += 1
                if self.read_failures > 15:
                    self.ended = True
                    break
                time.sleep(0.1)
                continue
            self.read_failures = 0
            with self.lock:
                self.buffer.append((time.time(), frame))
            time.sleep(interval)

    def get_latest(self) -> np.ndarray | None:
        with self.lock:
            if not self.buffer:
                return None
            return self.buffer[-1][1].copy()

    def get_samples(self) -> list[tuple[float, np.ndarray]]:
        with self.lock:
            return [(ts, frm.copy()) for ts, frm in self.buffer]

    def close(self):
        self.stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
        if self.kind != "image" and self.holder is not None:
            try:
                self.holder.release()
            except Exception:
                pass


# ==================== 可选免手语音指令监听 ====================
class VoiceCommandListener:
    """可选语音指令监听（依赖 SpeechRecognition；无库/无麦克风时自动静默降级）。"""

    def __init__(self, cmd_queue: queue.Queue[tuple[str, str]], enabled: bool = False):
        self.cmd_queue = cmd_queue
        self.enabled = enabled
        self.stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self):
        if not self.enabled:
            return
        try:
            import speech_recognition as sr  # noqa: F401
        except Exception:
            print("⚠️ 未安装 SpeechRecognition/pyaudio，跳过免手语音监听（仍可用键盘快捷键控制）")
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self.stop_event.set()

    @staticmethod
    def parse_spoken_command(text: str) -> tuple[str, str] | None:
        t = text.strip()
        if not t:
            return None
        if any(k in t for k in ("下一步", "完成", "跳过这步")):
            return ("next", "")
        if any(k in t for k in ("上一步", "返回", "退回")):
            return ("prev", "")
        if any(k in t for k in ("再说一遍", "重播", "重复")):
            return ("replay", "")
        if "暂停" in t:
            return ("pause_on", "")
        if any(k in t for k in ("继续", "恢复")):
            return ("pause_off", "")
        if any(k in t for k in ("跳过计时", "结束计时")):
            return ("skip_timer", "")
        if any(k in t for k in ("怎么办", "糊了", "咸了", "淡了", "太干", "代替", "补救")):
            return ("qa", t)
        return None

    def _loop(self):
        import speech_recognition as sr

        rec = sr.Recognizer()
        try:
            mic = sr.Microphone()
        except Exception as e:
            print(f"⚠️ 未检测到可用麦克风，语音指令已停用：{e}")
            return
        print("🎙 免手语音口令已启用（支持：下一步 / 上一步 / 暂停 / 继续 / 再说一遍 / 翻车提问）")
        with mic as source:
            rec.adjust_for_ambient_noise(source, duration=0.8)
            while not self.stop_event.is_set():
                try:
                    audio = rec.listen(source, timeout=2, phrase_time_limit=4)
                    text = rec.recognize_google(audio, language="zh-CN")
                    cmd = self.parse_spoken_command(text)
                    if cmd:
                        print(f"🎙 识别口令：{text} -> {cmd[0]}")
                        self.cmd_queue.put(cmd)
                except Exception:
                    continue


# ==================== 烹饪主控状态机 ====================
class CookingAssistant:
    def __init__(
        self,
        cfg: AppConfig,
        dish: str,
        steps: list[RecipeStep],
        client: AgentArtsClient,
        grabber: FrameGrabber,
        tts: PriorityTTSPlayer,
        recorder: SessionRecorder,
        *,
        once: bool = False,
        no_hud: bool = False,
    ):
        self.cfg = cfg
        self.dish = dish
        self.steps = steps
        self.client = client
        self.grabber = grabber
        self.tts = tts
        self.recorder = recorder
        self.once = once
        self.no_hud = no_hud

        self.cmd_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self.state_lock = threading.Lock()
        self.stop_event = threading.Event()

        self.idx = 0
        self.done_count = 0
        self.step_start = time.time()
        self.paused = False
        self.timer_end_ts = 0.0
        self.timer_announced_done = False

        self.cur_status = "准备就绪"
        self.cur_next_step = steps[0].title if steps else ""
        self.cur_warning = "无"
        self.ai_state = "待命中"
        self.qa_banner = ""
        self.qa_expire_ts = 0.0
        self.finished = False
        self.aborted = False
        self.token_expired = False

        self.prev_sig: np.ndarray | None = None
        self.last_api_ts = 0.0
        self.last_blur_warn = 0.0
        self.step_rag_fetched_idx = -1

    def _advance_step(self, reason: str):
        with self.state_lock:
            step = self.steps[self.idx]
            dur = int(time.time() - self.step_start)
            self.recorder.step_durations[step.title] = self.recorder.step_durations.get(step.title, 0) + dur
            self.idx += 1
            self.done_count = 0
            self.step_start = time.time()
            self.prev_sig = None
            self.timer_end_ts = 0.0
            self.timer_announced_done = False
            if self.idx >= len(self.steps):
                self.finished = True
                self.ai_state = "全部步骤完成"
            else:
                self.cur_next_step = self.steps[self.idx].title
                self.ai_state = f"已进入第 {self.idx + 1} 步"
        if self.finished:
            print(f"  ✅ [{reason}] -> 全部 {len(self.steps)} 步完成！")
        else:
            print(f"  ✅ [{reason}] -> 进入第 {self.idx + 1} 步")
            self.tts.enqueue(f"进入{self.steps[self.idx].title}", priority=1)

    def _prev_step(self):
        with self.state_lock:
            if self.idx > 0:
                self.idx -= 1
            self.done_count = 0
            self.step_start = time.time()
            self.prev_sig = None
            self.timer_end_ts = 0.0
            self.step_rag_fetched_idx = -1
            self.cur_next_step = self.steps[self.idx].title
            self.ai_state = f"已回退到第 {self.idx + 1} 步"
        print(f"  ↩ 回退到：{self.steps[self.idx].title}")
        self.tts.enqueue(f"回到{self.steps[self.idx].title}", priority=1, force=True)

    def _handle_command(self, action: str, arg: str):
        if action == "quit":
            self.aborted = True
            self.stop_event.set()
        elif action == "next":
            self._advance_step("手动/语音推进")
        elif action == "prev":
            self._prev_step()
        elif action == "pause_toggle":
            self.paused = not self.paused
            self.grabber.paused = self.paused
            self.tts.enqueue("已暂停" if self.paused else "继续指导", priority=1, force=True)
        elif action == "pause_on":
            self.paused = True
            self.grabber.paused = True
            self.tts.enqueue("已暂停", priority=1, force=True)
        elif action == "pause_off":
            self.paused = False
            self.grabber.paused = False
            self.tts.enqueue("继续指导", priority=1, force=True)
        elif action == "replay":
            self.tts.replay_last()
        elif action == "skip_timer":
            self.timer_end_ts = 0.0
            self.tts.enqueue("已跳过计时", priority=1, force=True)
        elif action == "qa" and arg:
            threading.Thread(target=self._run_rescue_qa, args=(arg,), daemon=True).start()

    def _run_rescue_qa(self, question: str):
        with self.state_lock:
            step_idx = min(self.idx, len(self.steps) - 1)
            step = self.steps[step_idx]
            elapsed = int(time.time() - self.step_start)
        frame = self.grabber.get_latest()
        imgs = [f"data:image/jpeg;base64,{encode_frame(frame, self.cfg.max_width, self.cfg.jpeg_quality)}"] if frame is not None else []
        print(f"\n💬 发起补救提问：{question}")
        self.ai_state = "正在查询补救方案..."
        try:
            res = self.client.invoke(
                mode="qa_rescue",
                query=question,
                dish=self.dish,
                step=f"{step.title}（已持续 {elapsed} 秒）",
                images=imgs,
                step_id=step_idx + 1,
                step_criteria=step.criteria,
                elapsed_sec=elapsed,
                need_rag=True,
                question=question,
                timeout=60,
            )
            ans = res.get("voice") or res.get("answer") or res.get("next_step") or "建议先关小火观察锅内情况"
            self.qa_banner = ans[:60]
            self.qa_expire_ts = time.time() + 12.0
            print(f"💡 补救建议：{ans}")
            self.tts.enqueue(ans, priority=0, force=True)
        except Exception as e:
            print(f"⚠️ 补救查询失败：{e}")
        finally:
            self.ai_state = "监控中"

    def _worker_loop(self):
        while not self.stop_event.is_set() and not self.finished:
            if self.paused:
                time.sleep(0.2)
                continue
            if self.grabber.ended:
                print("❌ 摄像头连续读取失败，停止监控")
                self.aborted = True
                self.stop_event.set()
                break

            now = time.time()
            # 非阻塞计时器状态检查
            if self.timer_end_ts > 0:
                if now >= self.timer_end_ts:
                    self.timer_end_ts = 0.0
                    if not self.timer_announced_done:
                        self.timer_announced_done = True
                        self.tts.enqueue("计时时间到，请查看锅内情况继续下一步", priority=0, force=True)
                        print("\n⏰ 计时时间到，恢复常规监测！")
                elif (now - self.last_api_ts) < self.cfg.timer_safety_check_sec:
                    time.sleep(0.2)
                    continue

            samples = self.grabber.get_samples()
            if not samples:
                time.sleep(0.1)
                continue

            latest_frame = samples[-1][1]
            self.recorder.frames_seen += 1

            # 帧过滤（仅摄像头/视频，且受最大心跳间隔约束防止静置死锁）
            is_heartbeat = False
            if self.grabber.kind != "image":
                sig = gray_resize(latest_frame, 64)
                last_check_ts = self.last_api_ts if self.last_api_ts > 0 else self.step_start
                force_heartbeat = (now - last_check_ts) >= self.cfg.max_idle_heartbeat_sec

                bscore = compute_blur_score(gray_resize(latest_frame, 200), self.cfg.roi_ratio)
                if bscore < self.cfg.blur_threshold and not force_heartbeat:
                    self.recorder.skipped_blur += 1
                    self.recorder.log_event({"event": "skip_blur", "blur_score": round(bscore, 1)})
                    if now - self.last_blur_warn > 8.0:
                        self.tts.enqueue("画面有点模糊，请调整一下角度", priority=1)
                        self.last_blur_warn = now
                    self.ai_state = f"跳过模糊帧({bscore:.0f})"
                    time.sleep(self.cfg.capture_interval)
                    continue

                if self.prev_sig is not None and not force_heartbeat:
                    diff = compute_roi_diff(self.prev_sig, sig, self.cfg.roi_ratio)
                    if diff < self.cfg.frame_diff_threshold:
                        self.recorder.skipped_static += 1
                        self.recorder.log_event({"event": "skip_static", "roi_diff": round(diff, 4)})
                        self.ai_state = "画面无变化(省流中)"
                        time.sleep(self.cfg.capture_interval)
                        continue
                if force_heartbeat:
                    is_heartbeat = True
                    self.recorder.heartbeat_calls += 1
                self.prev_sig = sig

            # 构造时序拼接图（静态单图传单帧；视频/摄像头传多帧条带）
            if self.grabber.kind == "image" or self.cfg.temporal_frames <= 1:
                send_img = latest_frame
                used_frames = 1
            else:
                picked = select_temporal_samples(samples, self.cfg.temporal_frames, self.cfg.temporal_span_sec)
                send_img = compose_filmstrip(picked, max_total_width=960)
                used_frames = len(picked)

            with self.state_lock:
                if self.idx >= len(self.steps):
                    break
                cur_idx = self.idx
                step = self.steps[cur_idx]
                elapsed = int(now - self.step_start)
                need_rag = cur_idx != self.step_rag_fetched_idx
                prev_status = self.cur_status
                in_timer_watch = self.timer_end_ts > now

            step_text = f"{step.title}（本步已持续 {elapsed} 秒）"
            self.ai_state = "安全看护分析中..." if in_timer_watch else f"AI分析中({used_frames}帧)..."
            print(f"\n▶ [{step.title}] {'[安全看护]' if in_timer_watch else '[分析中]'} elapsed={elapsed}s frames={used_frames}")

            t0 = time.time()
            try:
                img_b64 = encode_frame(
                    send_img,
                    max_width=960 if used_frames > 1 else self.cfg.max_width,
                    jpeg_quality=self.cfg.jpeg_quality,
                )
                result = self.client.invoke(
                    mode="monitor",
                    query=self.dish,
                    dish=self.dish,
                    step=step_text,
                    images=[f"data:image/jpeg;base64,{img_b64}"],
                    step_id=cur_idx + 1,
                    step_criteria=step.criteria,
                    elapsed_sec=elapsed,
                    need_rag=need_rag,
                    prev_status=prev_status,
                    temporal_frames=used_frames,
                    timeout=120,
                )
                latency_ms = int((time.time() - t0) * 1000)
                self.last_api_ts = time.time()
                self.recorder.api_calls += 1
                self.recorder.latencies_ms.append(latency_ms)
                if need_rag and result:
                    self.step_rag_fetched_idx = cur_idx
            except urllib.error.HTTPError as e:
                self.last_api_ts = time.time()
                self.recorder.api_errors += 1
                self.recorder.log_event({"event": "http_error", "code": e.code})
                print(f"  ⚠️ 接口返回 HTTP {e.code}")
                if e.code in (401, 403):
                    print("❌ Token 失效或无权限，请去 AgentArts「渠道管理 → API」重新复制 TOKEN，填到 .env")
                    self.token_expired = True
                    self.aborted = True
                    self.stop_event.set()
                    break
                self.ai_state = f"接口异常 {e.code}"
                time.sleep(self.cfg.capture_interval)
                continue
            except Exception as e:
                self.last_api_ts = time.time()
                self.recorder.api_errors += 1
                self.recorder.log_event({"event": "request_error", "error": str(e)})
                print(f"  ⚠️ 请求异常：{e}")
                self.ai_state = "网络异常重试中"
                time.sleep(self.cfg.capture_interval)
                continue

            if not result:
                self.recorder.log_event({"event": "empty_result"})
                print("  ⚠️ 未解析到有效 JSON（内容审核/模型输出异常），跳过本帧")
                self.ai_state = "画面未识别(重试)"
                time.sleep(self.cfg.capture_interval)
                continue

            status = str(result.get("status") or "")
            next_step = str(result.get("next_step") or "")
            warning = str(result.get("warning") or "无")
            voice = str(result.get("voice") or next_step)
            safety_level = str(result.get("safety_level") or ("danger" if warning and warning != "无" else "none")).lower()
            is_done = str(result.get("step_done", "")).lower() in ("true", "1")

            self.recorder.log_event(
                {
                    "event": "api_ok",
                    "step_id": cur_idx + 1,
                    "latency_ms": latency_ms,
                    "heartbeat": is_heartbeat,
                    "status": status,
                    "step_done": is_done,
                    "warning": warning,
                }
            )

            print(f"  耗时：{latency_ms}ms | 状态：{status}")
            print(f"  下一步：{next_step}")
            print(f"  警告：{warning}")

            with self.state_lock:
                self.cur_status = status
                self.cur_next_step = next_step or self.cur_next_step
                self.cur_warning = warning
                self.ai_state = f"监控正常({latency_ms}ms)"

            # 紧急安全告警（P0 优先打断）
            if warning and warning != "无":
                self.recorder.warnings.append({"step_id": cur_idx + 1, "warning": warning, "ts": time.time()})
                if safety_level == "danger" or any(k in warning for k in ("黑烟", "起火", "冒烟", "糊", "焦", "溢出")):
                    self.tts.enqueue(f"注意安全！{warning}", priority=0)
                else:
                    self.tts.enqueue(warning, priority=0)
            elif not in_timer_watch and voice:
                self.tts.enqueue(voice, priority=1)

            # 倒计时触发（非阻塞，安全看护继续在线）
            if self.timer_end_ts <= 0:
                timer_sec = extract_timer_seconds(result, step)
                if timer_sec > 0:
                    self.timer_end_ts = time.time() + timer_sec
                    self.timer_announced_done = False
                    print(f"  ⏲ 开启非阻塞计时 {timer_sec}s（期间安全看护持续在线）")

            # 防抖跳步（满足最小停留时长 + 连续确认次数）
            if not in_timer_watch and is_done:
                if elapsed < self.cfg.min_step_seconds:
                    print(f"  ⏳ 本步仅进行 {elapsed}s < {self.cfg.min_step_seconds}s，暂缓跳步")
                else:
                    self.done_count += 1
                    print(f"  ⏳ 本步完成确认 {self.done_count}/{self.cfg.confirm_times}")
                    if self.done_count >= self.cfg.confirm_times:
                        self._advance_step("AI连续确认完成")
            else:
                self.done_count = 0

            if self.once:
                print("\n(--once 只跑一轮，退出)")
                self.stop_event.set()
                break

            time.sleep(self.cfg.capture_interval)

    def _run_final_review(self) -> dict:
        summary = self.recorder.build_summary()
        if self.aborted or self.token_expired or self.once or self.client.protocol == "v5":
            return {}
        frame = self.grabber.get_latest()
        imgs = [f"data:image/jpeg;base64,{encode_frame(frame, self.cfg.max_width, self.cfg.jpeg_quality)}"] if frame is not None else []
        try:
            print("\n📊 正在生成出锅复盘报告...")
            res = self.client.invoke(
                mode="review",
                query=f"生成{self.dish}烹饪复盘评分",
                dish=self.dish,
                step="__REVIEW__",
                images=imgs,
                need_rag=False,
                metrics_summary=json.dumps(summary, ensure_ascii=False),
                timeout=60,
            )
            if res:
                summary_voice = res.get("voice_summary") or res.get("voice") or res.get("summary") or ""
                if summary_voice:
                    print(f"🏆 出锅复盘：{summary_voice}")
                    self.tts.enqueue(summary_voice, priority=1, force=True)
                    time.sleep(0.5)
            return res
        except Exception:
            return {}

    def run(self):
        self.tts.start()
        if self.steps:
            self.tts.enqueue(f"开始制作{self.dish}，{self.steps[0].title}", priority=1)

        worker = threading.Thread(target=self._worker_loop, daemon=True)
        worker.start()

        try:
            while not self.stop_event.is_set() and not self.finished:
                # 处理语音/控制台队列指令
                while not self.cmd_queue.empty():
                    action, arg = self.cmd_queue.get_nowait()
                    self._handle_command(action, arg)

                if not self.no_hud:
                    frame = self.grabber.get_latest()
                    if frame is not None:
                        with self.state_lock:
                            step_idx = min(self.idx, len(self.steps) - 1)
                            step = self.steps[step_idx]
                            elapsed = int(time.time() - self.step_start)
                            timer_remain = max(0, int(self.timer_end_ts - time.time())) if self.timer_end_ts > 0 else 0
                            qa_banner = self.qa_banner if time.time() < self.qa_expire_ts else ""
                            skipped = self.recorder.skipped_static + self.recorder.skipped_blur
                            stats_text = f"API:{self.recorder.api_calls} 过滤省流:{skipped}"
                            disp = draw_hud(
                                frame,
                                dish=self.dish,
                                step_idx=step_idx,
                                total_steps=len(self.steps),
                                step_title=step.title,
                                elapsed_sec=elapsed,
                                status=self.cur_status,
                                next_step=self.cur_next_step,
                                warning=self.cur_warning,
                                ai_state=self.ai_state,
                                timer_remain=timer_remain,
                                stats_text=stats_text,
                                paused=self.paused,
                                qa_banner=qa_banner,
                            )
                        try:
                            cv2.imshow("厨艺视觉助手 v6", disp)
                            key = cv2.waitKey(30) & 0xFF
                            if key in (ord("q"), 27):
                                self._handle_command("quit", "")
                            elif key == ord("n"):
                                self._handle_command("next", "")
                            elif key == ord("p"):
                                self._handle_command("prev", "")
                            elif key == ord(" "):
                                self._handle_command("pause_toggle", "")
                            elif key == ord("r"):
                                self._handle_command("replay", "")
                            elif key == ord("t"):
                                self._handle_command("skip_timer", "")
                            elif key == ord("a"):
                                threading.Thread(target=self._prompt_console_qa, daemon=True).start()
                        except Exception:
                            time.sleep(0.05)
                    else:
                        time.sleep(0.03)
                else:
                    time.sleep(0.1)
        except KeyboardInterrupt:
            self.aborted = True
            self.stop_event.set()
            print("\n已手动中断")
        finally:
            self.stop_event.set()
            worker.join(timeout=2.0)
            review_res = self._run_final_review() if self.finished else {}
            summary = self.recorder.save_summary(review_res)
            print(
                f"\n📈 本次会话统计：总耗时 {summary['total_duration_sec']}s | "
                f"API调用 {summary['api_calls']} 次 | 帧过滤省流 {summary['api_save_ratio']*100:.1f}% | "
                f"P50延迟 {summary['latency_p50_ms']}ms"
            )
            print(f"📄 报告已保存：{self.recorder.report_path}")
            if not self.no_hud:
                try:
                    cv2.destroyAllWindows()
                except Exception:
                    pass
            self.tts.stop(wait_drain=self.finished and not self.aborted, wait_timeout=15.0)

    def _prompt_console_qa(self):
        try:
            q = input("\n❓ 请输入厨房翻车/替换提问（回车发送）：").strip()
            if q:
                self.cmd_queue.put(("qa", q))
        except Exception:
            pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="厨艺视觉助手客户端 v6")
    parser.add_argument("dish", nargs="?", default="番茄炒蛋", help="菜名（默认：番茄炒蛋）")
    parser.add_argument("--source", default=None, help="指定图片或视频路径（不传则打开摄像头）")
    parser.add_argument("--once", action="store_true", help="仅分析一轮即退出")
    parser.add_argument("--no-tts", action="store_true", help="关闭语音播报")
    parser.add_argument("--no-hud", action="store_true", help="关闭 OpenCV 窗口显示")
    parser.add_argument("--frames", type=int, default=None, help="多帧时序拼接帧数（1=单帧，默认取 .env）")
    parser.add_argument("--protocol", choices=["auto", "v5", "v6"], default=None, help="覆盖工作流协议模式")
    parser.add_argument("--dynamic-recipe", action="store_true", help="优先调用工作流动态规划菜谱")
    parser.add_argument("--voice-cmd", action="store_true", help="启用免手语音口令控制")
    return parser.parse_args(argv)


def main():
    args = parse_args()
    cfg = AppConfig.from_env()
    if args.frames is not None:
        cfg.temporal_frames = max(1, min(4, args.frames))
    if args.protocol is not None:
        cfg.workflow_protocol = args.protocol
    if args.dynamic_recipe:
        cfg.use_dynamic_recipe = True
    if args.voice_cmd:
        cfg.enable_voice_cmd = True

    if not cfg.api_url or not cfg.token:
        print("❌ 缺少配置：请在 .env 中配置 API_URL 和 TOKEN（可参考 .env.example）")
        return

    session_id = cfg.session if cfg.session else uuid.uuid4().hex
    client = AgentArtsClient(cfg, session_id)
    local_recipes = load_local_recipes()

    steps: list[RecipeStep] | None = None
    if args.dynamic_recipe or args.dish not in local_recipes:
        if cfg.use_dynamic_recipe:
            print(f"🔎 正在向 AgentArts 工作流请求「{args.dish}」标准步骤...")
            steps = client.init_recipe(args.dish)
    if not steps:
        steps = local_recipes.get(args.dish)
    if not steps:
        print("❌ 未获取到该菜谱步骤。本地可选菜名：", " / ".join(local_recipes))
        return

    print(f"🍳 厨艺视觉助手 v6 启动：{args.dish}（会话 {session_id[:8]} | 协议 {client.protocol} | 时序 {cfg.temporal_frames}帧）")
    for s in steps:
        print("   ", s.title)

    grabber = FrameGrabber(args.source, camera_index=cfg.camera_index)
    try:
        grabber.start()
    except Exception as e:
        print("❌", e)
        return

    tts = PriorityTTSPlayer(enabled=not args.no_tts, dedup_seconds=cfg.tts_dedup_seconds)
    recorder = SessionRecorder(args.dish, session_id, enabled=True)
    assistant = CookingAssistant(
        cfg=cfg,
        dish=args.dish,
        steps=steps,
        client=client,
        grabber=grabber,
        tts=tts,
        recorder=recorder,
        once=args.once,
        no_hud=args.no_hud,
    )
    voice_listener = VoiceCommandListener(assistant.cmd_queue, enabled=cfg.enable_voice_cmd)
    voice_listener.start()

    try:
        assistant.run()
    finally:
        voice_listener.stop()
        grabber.close()
        print("🎉 结束！")


if __name__ == "__main__":
    main()
