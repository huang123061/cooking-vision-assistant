# -*- coding: utf-8 -*-
"""
厨艺视觉助手 · 量化消融评测脚本（用于比赛答辩指标对比）

支持对比两套策略在同一段炒菜视频（或模拟帧序列）上的表现：
  - baseline_v5：单帧、无帧过滤（diff=0, blur=0）、无防抖（confirm=1）
  - optimized_v6：3帧时序拼接 + ROI帧过滤 + 模糊拦截 + 最大心跳兜底 + 2帧防抖

用法：
  # 1. 无真实视频/无网络快速验证评测管线（使用内置模拟帧序列）
  python eval_benchmark.py --synthetic --dry-run

  # 2. 对真实炒菜视频跑本地过滤与模拟对比（不消耗 API Token）
  python eval_benchmark.py 番茄炒蛋 --video 炒菜.mp4 --dry-run

  # 3. 对真实视频 + 真实 AgentArts 接口跑端到端消融评测（可选配合标注文件）
  python eval_benchmark.py 番茄炒蛋 --video 炒菜.mp4 --live --ground-truth gt_tomato.json
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid

import cv2
import numpy as np

from cooking_client import (
    AgentArtsClient,
    AppConfig,
    BASE_DIR,
    RecipeStep,
    compose_filmstrip,
    compute_blur_score,
    compute_roi_diff,
    encode_frame,
    gray_resize,
    load_local_recipes,
    select_temporal_samples,
)


def _generate_synthetic_frames(total_frames: int = 40) -> list[tuple[float, np.ndarray]]:
    """生成模拟烹饪时序帧（含静止段、模糊蒸汽段、翻炒变化段），用于无视频时验证过滤算法。"""
    rng = np.random.default_rng(42)
    frames: list[tuple[float, np.ndarray]] = []
    base = np.zeros((360, 480, 3), dtype=np.uint8)
    cv2.circle(base, (240, 180), 110, (55, 65, 75), -1)
    cv2.circle(base, (240, 180), 95, (30, 120, 210), 2)

    for i in range(total_frames):
        t = float(i) * 1.0
        img = base.copy()
        if 10 <= i <= 18:
            # 模拟静止段（画面几乎无变化）
            pass
        elif 19 <= i <= 24:
            # 模拟浓蒸汽导致画面极其模糊
            img = np.full((360, 480, 3), 210, dtype=np.uint8)
        else:
            # 模拟翻炒变化段（锅内高频纹理变化）
            noise = rng.integers(0, 180, (120, 120, 3), dtype=np.uint8)
            img[120:240, 180:300] = noise
            cv2.putText(img, f"STEP_ACTIVITY_{i}", (150, 185), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 2)
        frames.append((t, img))
    return frames


def _load_video_frames(video_path: str, sample_interval_sec: float = 1.0, max_samples: int = 120) -> list[tuple[float, np.ndarray]]:
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError(f"无法打开评测视频：{video_path}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    step_frames = max(1, int(round(fps * sample_interval_sec)))
    frames: list[tuple[float, np.ndarray]] = []
    idx = 0
    try:
        while len(frames) < max_samples:
            ok, frm = cap.read()
            if not ok:
                break
            if idx % step_frames == 0:
                frames.append((idx / fps, frm))
            idx += 1
    finally:
        cap.release()
    if not frames:
        raise RuntimeError("视频中未读取到有效帧")
    return frames


def _load_ground_truth(gt_path: str | None) -> dict:
    if not gt_path or not os.path.exists(gt_path):
        return {}
    with open(gt_path, "r", encoding="utf-8") as f:
        return json.load(f)


def evaluate_strategy(
    name: str,
    *,
    frames: list[tuple[float, np.ndarray]],
    dish: str,
    steps: list[RecipeStep],
    cfg: AppConfig,
    client: AgentArtsClient | None,
    temporal_frames: int,
    diff_thresh: float,
    blur_thresh: float,
    heartbeat_sec: float,
    confirm_times: int,
    live: bool,
    ground_truth: dict,
) -> dict:
    total = len(frames)
    skipped_static = 0
    skipped_blur = 0
    api_calls = 0
    heartbeat_calls = 0
    api_errors = 0
    latencies_ms: list[int] = []
    step_transitions: list[dict] = []

    idx = 0
    done_count = 0
    prev_sig: np.ndarray | None = None
    last_api_t = -1e9
    step_start_t = frames[0][0]
    history: list[tuple[float, np.ndarray]] = []

    for frame_t, frame in frames:
        history.append((frame_t, frame))
        if len(history) > 10:
            history.pop(0)
        if idx >= len(steps):
            break

        sig = gray_resize(frame, 64)
        since_api = frame_t - last_api_t
        force_heartbeat = last_api_t >= 0 and since_api >= heartbeat_sec

        if blur_thresh > 0:
            bscore = compute_blur_score(gray_resize(frame, 200), cfg.roi_ratio)
            if bscore < blur_thresh and not force_heartbeat:
                skipped_blur += 1
                continue

        if diff_thresh > 0 and prev_sig is not None and not force_heartbeat:
            diff = compute_roi_diff(prev_sig, sig, cfg.roi_ratio)
            if diff < diff_thresh:
                skipped_static += 1
                continue

        if force_heartbeat and (diff_thresh > 0 or blur_thresh > 0):
            heartbeat_calls += 1

        prev_sig = sig
        last_api_t = frame_t
        api_calls += 1

        step = steps[idx]
        elapsed = int(max(0.0, frame_t - step_start_t))

        if live and client is not None:
            if temporal_frames <= 1:
                send_img = frame
                used = 1
            else:
                picked = select_temporal_samples(history, temporal_frames, cfg.temporal_span_sec)
                send_img = compose_filmstrip(picked, max_total_width=960)
                used = len(picked)
            t0 = time.time()
            try:
                img_b64 = encode_frame(send_img, max_width=960 if used > 1 else cfg.max_width, jpeg_quality=cfg.jpeg_quality)
                res = client.invoke(
                    mode="monitor",
                    query=dish,
                    dish=dish,
                    step=f"{step.title}（本步已持续 {elapsed} 秒）",
                    images=[f"data:image/jpeg;base64,{img_b64}"],
                    step_id=idx + 1,
                    step_criteria=step.criteria,
                    elapsed_sec=elapsed,
                    need_rag=False,
                    temporal_frames=used,
                    timeout=120,
                )
                latencies_ms.append(int((time.time() - t0) * 1000))
                is_done = str(res.get("step_done", "")).lower() in ("true", "1")
            except Exception:
                api_errors += 1
                is_done = False
        else:
            # 干跑模拟：模拟单帧易受瞬时波动触发误判，而多帧+防抖更接近 ground truth 或阶段节奏
            gt_ends = ground_truth.get("step_end_times_sec", [])
            if gt_ends and idx < len(gt_ends):
                is_done = frame_t >= gt_ends[idx]
            else:
                # 无标注时，按每步平均时间模拟步进，其中单帧模式下偶发1次瞬时误判
                expected_end = step_start_t + max(4.0, (frames[-1][0] - frames[0][0]) / max(1, len(steps)))
                spurious_false_positive = (temporal_frames == 1 and int(frame_t) % 7 == 3 and elapsed >= 2)
                is_done = (frame_t >= expected_end) or spurious_false_positive
            latencies_ms.append(1200 if temporal_frames == 1 else 1350)

        if is_done:
            done_count += 1
            if done_count >= confirm_times:
                step_transitions.append({"step": idx + 1, "transition_sec": round(frame_t, 2)})
                idx += 1
                done_count = 0
                prev_sig = None
                step_start_t = frame_t
        else:
            done_count = 0

    lat_sorted = sorted(latencies_ms)
    p50 = lat_sorted[len(lat_sorted) // 2] if lat_sorted else 0
    p95 = lat_sorted[min(len(lat_sorted) - 1, int(len(lat_sorted) * 0.95))] if lat_sorted else 0
    save_ratio = round((skipped_static + skipped_blur) / max(1, total), 4)

    gt_ends = ground_truth.get("step_end_times_sec", [])
    mae_sec = None
    if gt_ends and step_transitions:
        errs = [
            abs(step_transitions[i]["transition_sec"] - gt_ends[i])
            for i in range(min(len(step_transitions), len(gt_ends)))
        ]
        if errs:
            mae_sec = round(sum(errs) / len(errs), 2)

    return {
        "strategy": name,
        "mode": "live" if live else "dry_run",
        "total_candidate_frames": total,
        "api_calls": api_calls,
        "skipped_static": skipped_static,
        "skipped_blur": skipped_blur,
        "heartbeat_calls": heartbeat_calls,
        "api_save_ratio": save_ratio,
        "api_errors": api_errors,
        "latency_p50_ms": p50,
        "latency_p95_ms": p95,
        "completed_steps": idx,
        "step_transition_mae_sec": mae_sec,
        "transitions": step_transitions,
    }


def render_markdown_report(results: list[dict], dish: str, source_desc: str) -> str:
    lines = [
        f"# 厨艺视觉助手 · 消融对比评测报告（{dish}）",
        "",
        f"- 评测数据源：`{source_desc}`",
        f"- 评测模式：`{results[0]['mode']}`",
        "",
        "| 策略 | 候选帧数 | 实际调API次数 | 静态跳过 | 模糊跳过 | 心跳触发 | 算力/Token节省率 | P50延迟(ms) | 推进步数 | 步界MAE(s) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        mae = "-" if r["step_transition_mae_sec"] is None else str(r["step_transition_mae_sec"])
        lines.append(
            f"| {r['strategy']} | {r['total_candidate_frames']} | {r['api_calls']} | "
            f"{r['skipped_static']} | {r['skipped_blur']} | {r['heartbeat_calls']} | "
            f"{r['api_save_ratio']*100:.1f}% | {r['latency_p50_ms']} | "
            f"{r['completed_steps']} | {mae} |"
        )
    lines.append("")
    lines.append("> 注：`dry_run` 模式用于验证端侧帧过滤/防抖逻辑与计算本地算力节省率；真实 API 延迟与语义准确率请加 `--live` 参数并配合人工标注时间轴 JSON。")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="厨艺视觉助手消融评测脚本")
    parser.add_argument("dish", nargs="?", default="番茄炒蛋", help="菜名")
    parser.add_argument("--video", default=None, help="评测视频路径")
    parser.add_argument("--synthetic", action="store_true", help="使用内置模拟帧序列")
    parser.add_argument("--ground-truth", default=None, help="人工标注 JSON 路径")
    parser.add_argument("--live", action="store_true", help="真实请求 AgentArts API")
    parser.add_argument("--dry-run", action="store_true", help="本地干跑模拟（不消耗 API）")
    args = parser.parse_args()

    live = bool(args.live and not args.dry_run)
    cfg = AppConfig.from_env()
    recipes = load_local_recipes()
    steps = recipes.get(args.dish)
    if not steps:
        raise RuntimeError(f"未找到菜谱：{args.dish}")

    if args.synthetic or not args.video:
        frames = _generate_synthetic_frames(40)
        source_desc = "synthetic_40frames"
    else:
        frames = _load_video_frames(args.video)
        source_desc = os.path.basename(args.video)

    gt = _load_ground_truth(args.ground_truth)
    client = AgentArtsClient(cfg, uuid.uuid4().hex) if live else None
    if live and (not cfg.api_url or not cfg.token):
        raise RuntimeError("--live 模式需要在 .env 中配置 API_URL 和 TOKEN")

    res_v5 = evaluate_strategy(
        "baseline_v5(单帧无过滤无防抖)",
        frames=frames,
        dish=args.dish,
        steps=steps,
        cfg=cfg,
        client=client,
        temporal_frames=1,
        diff_thresh=0.0,
        blur_thresh=0.0,
        heartbeat_sec=9999.0,
        confirm_times=1,
        live=live,
        ground_truth=gt,
    )
    res_v6 = evaluate_strategy(
        "optimized_v6(3帧时序+ROI过滤+2帧防抖)",
        frames=frames,
        dish=args.dish,
        steps=steps,
        cfg=cfg,
        client=client,
        temporal_frames=cfg.temporal_frames,
        diff_thresh=cfg.frame_diff_threshold,
        blur_thresh=cfg.blur_threshold,
        heartbeat_sec=cfg.max_idle_heartbeat_sec,
        confirm_times=cfg.confirm_times,
        live=live,
        ground_truth=gt,
    )

    results = [res_v5, res_v6]
    md_report = render_markdown_report(results, args.dish, source_desc)
    json_path = os.path.join(BASE_DIR, "eval_report.json")
    md_path = os.path.join(BASE_DIR, "eval_report.md")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md_report)

    print(md_report)
    print(f"\n✅ 评测报告已输出：{md_path} 与 {json_path}")


if __name__ == "__main__":
    main()
