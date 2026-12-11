# -*- coding: utf-8 -*-
"""厨艺助手 · 移动网页版（与电脑端功能对齐）

电脑端有的，这里都有：
  选菜 / 实时采图 / 多帧时序(T-2s|T-1s|NOW) / 帧过滤(ROI差分+模糊) / 心跳兜底
  防抖跳步 / 最少停留时间 / 语音播报 / HUD / 安全预警(分级) / 计时器
  补救问答 / 出锅复盘 / 上一步下一步暂停重播 / 统计 / 遥测日志

手机浏览器打开 http://<电脑IP>:8003
"""

import argparse
import base64
import json
import os
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import cv2  # noqa: E402
import numpy as np  # noqa: E402

import cooking_client as cc  # noqa: E402

CFG = cc.AppConfig.from_env()
CLIENT = cc.AgentArtsClient(CFG, CFG.session or "mobile")
RECIPES = cc.load_local_recipes()

# ==================== 语音：服务端合成 mp3 ====================
# 手机浏览器自带的 speechSynthesis 在 iPhone(静音拨片) 和多数安卓自带浏览器里不可用，
# 改成服务端 edge-tts 生成 mp3，前端只用 <audio> 播放——所有浏览器都支持。
TTS_DIR = os.path.join(BASE, "tts_cache")
TTS_VOICE = os.environ.get("TTS_VOICE", "zh-CN-XiaoxiaoNeural")
try:
    os.makedirs(TTS_DIR, exist_ok=True)
except Exception:
    pass


def tts_mp3(text):
    """返回 (bytes, cache_hit)。失败抛异常，由调用方回退。"""
    import hashlib
    import asyncio
    import edge_tts

    text = (text or "").strip()[:200]
    if not text:
        raise ValueError("empty")
    key = hashlib.md5((TTS_VOICE + "|" + text).encode("utf-8")).hexdigest()
    path = os.path.join(TTS_DIR, key + ".mp3")
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return open(path, "rb").read(), True

    async def _gen():
        c = edge_tts.Communicate(text, TTS_VOICE, rate="+8%")
        await c.save(path)

    asyncio.run(_gen())
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise RuntimeError("tts produced empty file")
    return open(path, "rb").read(), False


LOCK = threading.Lock()
STOP = threading.Event()

STATE = {
    "dish": "番茄炒蛋",
    "idx": 0,
    "step_start": time.time(),
    "status": "",
    "finished": False,
    "paused": False,
    "version": 0,
    "latest": None,
}
FILTER = {"prev_sig": None, "last_api_ts": 0.0}
CONFIRM = {"count": 0, "idx": 0}
TIMER = {"end_ts": 0.0, "total": 0, "announced": False}
LAST = {"frame": None}
# 异步识别任务：POST /analyze 立刻返回，前端轮询 /latest 取结果
# 原因：serveo 等免费隧道会掐断超过 5~7 秒的响应，而识别要 5~30 秒
TASK = {"id": 0, "busy": False, "result": None, "lock": threading.Lock()}
# 逐帧上传缓冲：手机端一帧一个 POST（约 23KB），避开隧道对单请求 6 秒的上限
BUF = {"frames": [], "lock": threading.Lock()}
STATS = {"api": 0, "static": 0, "blur": 0, "heartbeat": 0, "errors": 0, "lat": []}
RECORDER = None


def _rec():
    global RECORDER
    if RECORDER is None:
        RECORDER = cc.SessionRecorder(STATE["dish"], CFG.session or "mobile", enabled=True)
    return RECORDER


# ==================== 基础 ====================
def _steps():
    return RECIPES.get(STATE["dish"], [])


def _cur_step():
    steps = _steps()
    idx = STATE["idx"]
    return (steps[idx] if idx < len(steps) else None), steps


def _elapsed():
    return int(time.time() - STATE["step_start"])


def _stats_text():
    lat = STATS["lat"]
    p50 = sorted(lat)[len(lat) // 2] if lat else 0
    total = STATS["api"] + STATS["static"] + STATS["blur"]
    saved = (STATS["static"] + STATS["blur"]) / total * 100 if total else 0.0
    return "API:%d 省流:%.0f%% P50:%dms" % (STATS["api"], saved, p50)


def _publish(payload):
    with LOCK:
        STATE["latest"] = payload
        STATE["version"] += 1


def _snapshot():
    step, steps = _cur_step()
    with LOCK:
        d = dict(STATE["latest"] or {"kind": "wait"})
        d.update({
            "version": STATE["version"],
            "dish": STATE["dish"],
            "dishes": list(RECIPES.keys()),
            "step_index": STATE["idx"],
            "total": len(steps),
            "step_title": step.title if step else "已完成",
            "criteria": step.criteria if step else "",
            "finished": STATE["finished"],
            "paused": STATE["paused"],
            "stats": _stats_text(),
            "task_id": TASK["id"],
            "task_busy": TASK["busy"],
        })
        if TIMER["end_ts"] > time.time():
            d["timer_deadline"] = int(TIMER["end_ts"])
            d["timer_total"] = TIMER["total"]
        else:
            d["timer_deadline"] = 0
    return d


# ==================== 核心：一帧/多帧分析 ====================
def _run_task(images_b64):
    """后台线程：跑一次识别，把结果放进 TASK，供前端轮询取走。"""
    try:
        res = analyze(images_b64)
    except Exception as e:  # 兜底，绝不让线程带着 busy=True 死掉
        STATS["errors"] += 1
        res = {"kind": "error", "status": "识别出错：%s" % e, "next_step": "",
               "warning": "", "voice": "", "safety_level": "none",
               "timer_seconds": 0, "step_done": False}
    res.pop("_snap", None)
    with TASK["lock"]:
        TASK["result"] = res
        TASK["id"] += 1
        TASK["busy"] = False


def analyze(images_b64):
    """images_b64: 由旧到新的 JPEG base64 列表（1~3 张）。"""
    # 暂停期间直接返回，不调模型、不耗额度（前端也会停发请求，这里是第二道闸）
    if STATE["paused"]:
        return {"kind": "skip", "skip": True, "status": "已暂停（识别已停，不消耗额度）",
                "next_step": "", "warning": "", "voice": "", "safety_level": "none",
                "timer_seconds": 0, "step_done": False, "_snap": _snapshot()}

    step, steps = _cur_step()
    if step is None:
        return {"kind": "done", "skip": False, "status": "全部步骤已完成",
                "next_step": "点「复盘」看总结", "warning": "", "voice": "全部步骤完成，可以出锅了",
                "safety_level": "none", "timer_seconds": 0, "step_done": True,
                "_snap": _snapshot()}

    frames = []
    for b64 in images_b64[-3:]:
        try:
            raw = base64.b64decode(b64.split(",", 1)[-1])
            arr = np.frombuffer(raw, dtype=np.uint8)
            frm = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if frm is not None:
                frames.append(frm)
        except Exception:
            continue
    if not frames:
        return {"kind": "error", "skip": False, "status": "图片解码失败",
                "next_step": "重新点一下开始", "warning": "", "voice": "", "safety_level": "none",
                "timer_seconds": 0, "step_done": False, "_snap": _snapshot()}

    now = time.time()
    latest = frames[-1]
    LAST["frame"] = latest

    # ---- 帧过滤（模糊 + ROI 差分 + 心跳兜底）----
    last_check = FILTER["last_api_ts"] or STATE["step_start"]
    force_heartbeat = (now - last_check) >= CFG.max_idle_heartbeat_sec
    gray = cc.gray_resize(latest, 64)
    bscore = cc.compute_blur_score(cc.gray_resize(latest, 200), CFG.roi_ratio)
    if bscore < CFG.blur_threshold and not force_heartbeat:
        STATS["blur"] += 1
        try:
            _rec().skipped_blur += 1
            _rec().log_event({"event": "skip_blur", "blur_score": round(bscore, 1)})
        except Exception:
            pass
        return {"kind": "skip", "skip": True, "status": "画面模糊，调整一下角度",
                "next_step": "", "warning": "", "voice": "", "safety_level": "none",
                "timer_seconds": 0, "step_done": False, "_snap": _snapshot()}
    if FILTER["prev_sig"] is not None and not force_heartbeat:
        diff = cc.compute_roi_diff(FILTER["prev_sig"], gray, CFG.roi_ratio)
        if diff < CFG.frame_diff_threshold:
            STATS["static"] += 1
            try:
                _rec().skipped_static += 1
                _rec().log_event({"event": "skip_static", "roi_diff": round(diff, 4)})
            except Exception:
                pass
            return {"kind": "skip", "skip": True, "status": "画面无变化（省流中）",
                    "next_step": "", "warning": "", "voice": "", "safety_level": "none",
                    "timer_seconds": 0, "step_done": False, "_snap": _snapshot()}
    if force_heartbeat:
        STATS["heartbeat"] += 1
    FILTER["prev_sig"] = gray

    # ---- 时序拼接 ----
    if len(frames) > 1:
        samples = [(now - (len(frames) - 1 - i) * CFG.temporal_span_sec, f) for i, f in enumerate(frames)]
        send_img = cc.compose_filmstrip(samples, max_total_width=960)
        used = len(samples)
    else:
        send_img = latest
        used = 1

    elapsed = _elapsed()
    prev_status = STATE["status"]
    step_text = "%s（本步已持续 %d 秒）" % (step.title, elapsed)

    t0 = time.time()
    try:
        b64 = cc.encode_frame(send_img, max_width=960 if used > 1 else CFG.max_width,
                              jpeg_quality=CFG.jpeg_quality)
        res = CLIENT.invoke(
            mode="monitor", query=STATE["dish"], dish=STATE["dish"], step=step_text,
            images=["data:image/jpeg;base64," + b64], step_id=STATE["idx"] + 1,
            step_criteria=step.criteria, elapsed_sec=elapsed, need_rag=True,
            prev_status=prev_status, temporal_frames=used, timeout=120,
        )
        lat = int((time.time() - t0) * 1000)
        STATS["api"] += 1
        STATS["lat"].append(lat)
        FILTER["last_api_ts"] = time.time()
        try:
            _rec().frames_seen += 1
            _rec().api_calls += 1
            _rec().latencies_ms.append(lat)
            _rec().log_event({"event": "api_ok", "latency_ms": lat, "frames": used,
                              "status": (res.get("status") or "")[:60]})
        except Exception:
            pass
    except Exception as e:
        STATS["errors"] += 1
        FILTER["last_api_ts"] = time.time()
        try:
            _rec().api_errors += 1
            _rec().log_event({"event": "api_error", "msg": str(e)[:80]})
        except Exception:
            pass
        return {"kind": "error", "skip": False, "status": "接口异常",
                "next_step": str(e)[:120], "warning": "", "voice": "",
                "safety_level": "none", "timer_seconds": 0, "step_done": False, "_snap": _snapshot()}

    if not res or not (res.get("status") or res.get("next_step") or res.get("voice")):
        return {"kind": "error", "skip": False, "status": "接口没有返回结果",
                "next_step": "可能是账户欠费（81006）或 Token 过期", "warning": "", "voice": "",
                "safety_level": "none", "timer_seconds": 0, "step_done": False, "_snap": _snapshot()}

    STATE["status"] = res.get("status", "")

    # ---- 防抖跳步 + 最少停留 ----
    done = str(res.get("step_done", "")).lower() in ("true", "1", "yes")
    advanced = False
    reason = ""
    if done and elapsed >= CFG.min_step_seconds:
        if CONFIRM["idx"] != STATE["idx"]:
            CONFIRM["idx"] = STATE["idx"]
            CONFIRM["count"] = 0
        CONFIRM["count"] += 1
        if CONFIRM["count"] >= CFG.confirm_times:
            CONFIRM["count"] = 0
            if STATE["idx"] < len(steps) - 1:
                STATE["idx"] += 1
                STATE["step_start"] = time.time()
                advanced = True
                reason = "AI连续确认完成"
                TIMER["end_ts"] = 0.0
            else:
                STATE["finished"] = True
                advanced = True
                reason = "全部步骤完成"
    else:
        CONFIRM["count"] = 0

    # ---- 计时器 ----
    tsec = cc.extract_timer_seconds(res, step)
    if tsec > 0 and TIMER["end_ts"] <= time.time():
        TIMER["end_ts"] = time.time() + tsec
        TIMER["total"] = tsec
        TIMER["announced"] = False

    out = {
        "kind": "analyze", "skip": False,
        "status": res.get("status", ""),
        "next_step": res.get("next_step", ""),
        "warning": res.get("warning", ""),
        "voice": res.get("voice", ""),
        "safety_level": res.get("safety_level") or "none",
        "timer_seconds": tsec,
        "step_done": done,
        "advanced": advanced,
        "advance_reason": reason,
        "frames_used": used,
        "latency_ms": lat,
    }
    out["_snap"] = _snapshot()
    return out


def rescue(question):
    step, _ = _cur_step()
    images = []
    if LAST["frame"] is not None:
        images = ["data:image/jpeg;base64," + cc.encode_frame(LAST["frame"], max_width=CFG.max_width,
                                                              jpeg_quality=CFG.jpeg_quality)]
    try:
        res = CLIENT.invoke(
            mode="qa_rescue", query=question, dish=STATE["dish"],
            step=step.title if step else "已完成", images=images,
            step_id=STATE["idx"] + 1, step_criteria=(step.criteria if step else ""),
            elapsed_sec=_elapsed(), need_rag=True, question=question, timeout=120,
        )
    except Exception as e:
        res = {"voice": "", "answer": "接口异常：%s" % str(e)[:100]}
    return {
        "kind": "rescue", "question": question,
        "voice": res.get("voice") or "",
        "answer": res.get("answer") or res.get("next_step") or res.get("voice") or "没听清，再问一次",
        "warning": res.get("warning") or "",
        "safety_level": res.get("safety_level") or "none",
        "_snap": _snapshot(),
    }


def review():
    lat = STATS["lat"]
    p50 = sorted(lat)[len(lat) // 2] if lat else 0
    metrics = json.dumps({
        "total_sec": int(time.time() - (STATE["step_start"] - _elapsed())),
        "steps_done": STATE["idx"] + 1,
        "total_steps": len(_steps()),
        "api_calls": STATS["api"],
        "skipped_static": STATS["static"],
        "skipped_blur": STATS["blur"],
        "p50_latency_ms": p50,
    }, ensure_ascii=False)
    try:
        res = CLIENT.invoke(
            mode="review", query="生成%s的出锅复盘" % STATE["dish"], dish=STATE["dish"],
            step="已完成", images=[], step_id=len(_steps()), need_rag=False,
            metrics_summary=metrics, timeout=120,
        )
    except Exception as e:
        res = {"voice": "", "review": "接口异常：%s" % str(e)[:100]}
    try:
        _rec().log_event({"event": "review", "voice": (res.get("voice") or "")[:60]})
        _rec().save_summary(res)
    except Exception:
        pass
    return {
        "kind": "review",
        "voice": res.get("voice") or res.get("voice_summary") or "",
        "review": res.get("review") or res.get("answer") or res.get("voice") or "复盘生成中遇到问题",
        "metrics": metrics,
        "_snap": _snapshot(),
    }


# ==================== 页面 ====================
PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>厨艺助手</title>
<style>
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  body{margin:0;background:#0f1210;color:#f2efe6;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;padding-bottom:24px}
  #top{position:sticky;top:0;z-index:2;background:#0f1210;padding:10px 14px 8px;border-bottom:1px solid #232823}
  #bar{height:6px;background:#2a302a;border-radius:3px;overflow:hidden;margin-bottom:8px}
  #barIn{height:100%;width:0;background:#3f8f5f;transition:width .3s}
  #line1{display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:13px;color:#9aa08f}
  select{background:#1c211c;color:#f2efe6;border:1px solid #2f352f;border-radius:8px;padding:4px 6px;font-size:13px}
  #step{font-size:18px;font-weight:700;margin-top:6px;line-height:1.3}
  #crit{font-size:12px;color:#7d8474;margin-top:4px}
  #stage{position:relative;background:#000}
  #video{width:100%;max-height:44vh;object-fit:cover;display:none}
  #stage.on #video{display:block}
  #timer{display:none;margin:8px 14px 0;padding:8px 12px;background:#1d2a1f;border:1px solid #3f8f5f;border-radius:10px;font-size:15px;color:#9fe3b8}
  #body{padding:10px 14px 0}
  .label{font-size:12px;color:#7d8474;margin:10px 0 4px}
  #status{font-size:16px;line-height:1.5}
  #guide{font-size:19px;font-weight:700;line-height:1.45;color:#f6c86b}
  #warn{display:none;font-size:15px;color:#ff9d7d;margin-top:8px;line-height:1.45;background:#2a1512;border-left:4px solid #ff5a3c;padding:8px 10px;border-radius:6px}
  #stage.warnbox{box-shadow:inset 0 0 0 6px #ff3c3c}
  .row{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
  button{background:#1c211c;color:#cfd6c8;border:0;border-radius:10px;padding:10px 12px;font-size:14px}
  button.primary{background:#c0492c;color:#fff;font-weight:700}
  button.chip{background:#20261f;font-size:13px;padding:8px 10px}
  #q{flex:1;background:#141814;border:1px solid #2f352f;border-radius:10px;padding:10px;color:#f2efe6;font-size:14px;min-width:0}
  #meta{margin-top:12px;font-size:12px;color:#5f6558}
  #gate{position:fixed;inset:0;background:#0f1210;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:18px;z-index:9;padding:30px;text-align:center}
  #gate button{padding:18px 42px;font-size:20px;background:#c0492c;color:#fff;font-weight:700;border-radius:999px}
  #gateTip{font-size:13px;color:#7d8474;line-height:1.7;max-width:340px}
</style>
</head>
<body>
<div id="top">
  <div id="bar"><div id="barIn"></div></div>
  <div id="line1">
    <span>菜名 <select id="dish"></select></span>
    <span id="stepno"></span>
  </div>
  <div id="step">准备中…</div>
  <div id="crit"></div>
</div>
<div id="stage"><video id="video" autoplay playsinline muted></video></div>
<audio id="spk" preload="auto" playsinline></audio>
<div id="timer"></div>
<div id="body">
  <div class="label">锅里情况</div>
  <div id="status">点下面开始</div>
  <div class="label">下一步</div>
  <div id="guide">--</div>
  <div id="warn"></div>

  <div class="row">
    <button id="next">下一步</button>
    <button id="prev">上一步</button>
    <button id="pause">暂停</button>
    <button id="replay">重播</button>
    <button id="tone">🔊 试听</button>
    <button id="skipTimer">跳过计时</button>
  </div>

  <div class="row">
    <input id="q" placeholder="问一句：盐放多了怎么办？">
    <button id="ask" class="primary">问</button>
  </div>
  <div class="row">
    <button class="chip" data-q="盐放多了怎么办">盐放多了</button>
    <button class="chip" data-q="糊了还能救吗">糊了</button>
    <button class="chip" data-q="没有生抽用什么代替">没生抽</button>
    <button class="chip" data-q="番茄还没出汁怎么办">没出汁</button>
  </div>

  <div class="row">
    <button id="review">出锅复盘</button>
    <button id="reset">重新开始</button>
  </div>

  <div id="meta"></div>
</div>
<div id="gate">
  <button id="startBtn">点我开始</button>
  <div id="gateTip">点一下会请求摄像头权限，并开启语音<br>建议用 Chrome / Safari / Edge 打开（别用微信）</div>
</div>
<script>
(function(){
  var lastVoice="", capturing=false, timerDeadline=0, timerTicked=0, paused=false, lastTask=0;
  var el = function(id){ return document.getElementById(id); };
  var video=el('video'), stage=el('stage'), barIn=el('barIn');

  var spk=el('spk');
  function synth(t){
    try{ if(!('speechSynthesis' in window)) return;
      window.speechSynthesis.cancel();
      var u=new SpeechSynthesisUtterance(t); u.lang='zh-CN'; u.rate=1.05;
      window.speechSynthesis.speak(u);
    }catch(e){}
  }
  // 优先用服务端生成的 mp3（所有浏览器都能播），失败再退回系统语音合成
  function speak(t){
    if(!t) return;
    var s=(t+'').slice(0,180);
    try{
      spk.src='/tts?text='+encodeURIComponent(s);
      var p=spk.play();
      if(p && p.catch) p.catch(function(){ synth(s); });
      return;
    }catch(e){}
    synth(s);
  }

  function render(d){
    if(!d) return;
    if(d.dishes){
      var sel=el('dish');
      if(sel.options.length!==d.dishes.length){
        sel.innerHTML='';
        d.dishes.forEach(function(n){ var o=document.createElement('option'); o.value=n; o.textContent=n; sel.appendChild(o); });
      }
      sel.value=d.dish;
    }
    if(d.total){ el('stepno').textContent='第 '+(d.step_index+1)+' / '+d.total+' 步'; }
    if(d.step_title) el('step').textContent=d.step_title;
    if(d.criteria) el('crit').textContent='验收：'+d.criteria;
    if(d.total){ barIn.style.width=((d.step_index+1)/d.total*100)+'%'; }

    if(d.kind==='analyze'||d.kind==='skip'||d.kind==='error'||d.kind==='done'){
      if(d.status) el('status').textContent=d.status;
      if(d.next_step) el('guide').textContent=d.next_step;
      var w=d.warning||'';
      if(w && w!=='无'){ el('warn').style.display='block'; el('warn').textContent='⚠ '+w; }
      else { el('warn').style.display='none'; }
      var lvl=d.safety_level||'none';
      stage.classList.toggle('warnbox', lvl==='danger');
    }
    if(d.kind==='rescue'){
      el('status').textContent='你问：'+(d.question||'');
      el('guide').textContent=d.answer||d.voice||'';
      if(d.warning && d.warning!=='无'){ el('warn').style.display='block'; el('warn').textContent='⚠ '+d.warning; }
    }
    if(d.kind==='review'){
      el('status').textContent='出锅复盘';
      el('guide').textContent=(d.review||d.voice||'').slice(0,300);
    }
    if(d.stats) el('meta').textContent=d.stats + (d.frames_used?(' · '+d.frames_used+'帧'):'');
    if('paused' in d){ paused=!!d.paused; el('pause').textContent = paused ? '继续' : '暂停'; }
    if(d.timer_deadline){ timerDeadline=d.timer_deadline; el('timer').style.display='block'; }
    else if(d.kind==='analyze'){ /* 保持 */ }
    if(d.voice) lastVoice=d.voice;
    if(d.voice && d.kind!=='skip') speak(d.voice);
  }

  function grab(){
    if(!video.videoWidth) return null;
    var c=document.createElement('canvas'); c.width=480; c.height=360;
    c.getContext('2d').drawImage(video,0,0,480,360);
    // 尺寸压到 480x360/0.55：三帧合计约 60KB，保证免费隧道 6 秒上限内能传完
    return c.toDataURL('image/jpeg',0.55);
  }

  // 轮询识别结果：隧道会对长响应掐线，所以识别放到后台线程，这里只取结果
  function pollTask(tries){
    if(paused){ capturing=false; return; }
    fetch('/latest?since='+lastTask).then(function(r){return r.json();}).then(function(d){
      if(d.result){ lastTask=d.task_id; render(d.result); capturing=false; return; }
      if(tries<=0){ el('status').textContent='识别超时，稍后自动重试'; capturing=false; return; }
      setTimeout(function(){ pollTask(tries-1); }, 1200);
    }).catch(function(){
      if(tries<=0){ el('status').textContent='网络异常，重试中'; capturing=false; return; }
      setTimeout(function(){ pollTask(tries-1); }, 1500);
    });
  }

  function analyze(){
    if(capturing || paused) return;
    capturing=true;
    var shots=[grab()];
    if(!shots[0]){ capturing=false; return; }
    // 连拍 3 帧，模拟 T-2s / T-1s / NOW
    setTimeout(function(){ var a=grab(); if(a) shots.push(a);
      setTimeout(function(){ var b=grab(); if(b) shots.push(b);
        el('status').textContent='识别中…';
        // 逐帧上传：每帧约 23KB，单请求 1~2 秒，避开隧道 6 秒掐线
        var chain=Promise.resolve();
        shots.forEach(function(s){
          chain = chain.then(function(){
            return fetch('/frame',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({data:s})});
          });
        });
        chain.then(function(){
          return fetch('/analyze',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
        })
          .then(function(r){return r.json();})
          .then(function(d){
            if(d.result){ lastTask=d.task_id; render(d.result); capturing=false; return; }
            if(d.kind==='pending'){ render(d); pollTask(45); return; }
            render(d); capturing=false;
          })
          .catch(function(){ el('status').textContent='网络异常，重试中'; capturing=false; });
      }, 700);
    }, 700);
  }

  function post(url, body){
    return fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})})
      .then(function(r){return r.json();}).then(function(d){ render(d); }).catch(function(){});
  }

  function tickTimer(){
    if(!timerDeadline){ el('timer').style.display='none'; return; }
    var left=Math.round(timerDeadline-Date.now()/1000);
    if(left>0){
      var m=Math.floor(left/60), s=left%60;
      el('timer').textContent='⏱ 计时中 '+m+':'+(s<10?'0':'')+s;
    } else {
      el('timer').textContent='⏱ 时间到';
      if(timerTicked!==timerDeadline){ timerTicked=timerDeadline; speak('计时时间到，看看锅里情况'); }
    }
  }

  function start(){
    el('gate').style.display='none';
    speak('开始啦，把手机架在锅的斜上方');
    if(!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia)){
      el('step').textContent='浏览器不支持摄像头，请换 Chrome/Safari';
      return;
    }
    navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'},width:{ideal:1280}}})
      .then(function(stream){
        video.srcObject=stream; stage.classList.add('on');
        el('step').textContent='摄像头已开启';
        setInterval(analyze, 6000);
        setTimeout(analyze, 800);
      })
      .catch(function(err){
        var n=(err&&err.name)||'Unknown';
        var tip = n==='NotAllowedError' ? '权限被拒：设置里允许摄像头，或刷新重试'
              : n==='NotFoundError'    ? '这台设备没找到摄像头'
              : n==='NotReadableError' ? '摄像头被别的App占用了（先关掉相机/视频通话）'
              : n==='SecurityError'    ? '当前不是 https，浏览器不许调摄像头'
              : n==='OverconstrainedError' ? '摄像头不支持该参数'
              : ((err&&err.message)||'未知原因');
        el('step').textContent='摄像头打不开：'+n+' · '+tip;
      });
  }

  el('startBtn').onclick=start;
  el('next').onclick=function(){ post('/next'); };
  el('prev').onclick=function(){ post('/prev'); };
  el('pause').onclick=function(){ post('/pause'); };
  el('reset').onclick=function(){ post('/reset'); };
  el('review').onclick=function(){ el('status').textContent='正在生成复盘…'; post('/review'); };
  el('skipTimer').onclick=function(){ timerDeadline=0; el('timer').style.display='none'; post('/skip_timer'); };
  el('replay').onclick=function(){ speak(lastVoice); };
  el('tone').onclick=function(){
    el('status').textContent='正在试音…';
    speak('语音测试，听到这句话说明声音正常');
    setTimeout(function(){ el('status').textContent='试音已播放（没听到请调大音量、关静音）'; }, 1500);
  };
  el('ask').onclick=function(){
    var q=el('q').value.trim(); if(!q) return;
    el('status').textContent='正在问…';
    fetch('/rescue',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({question:q})})
      .then(function(r){return r.json();}).then(function(d){ render(d); }).catch(function(){});
  };
  Array.prototype.forEach.call(document.querySelectorAll('.chip'), function(b){
    b.onclick=function(){
      var q=b.getAttribute('data-q'); el('q').value=q;
      el('status').textContent='正在问…';
      fetch('/rescue',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({question:q})})
        .then(function(r){return r.json();}).then(function(d){ render(d); }).catch(function(){});
    };
  });
  el('dish').onchange=function(){ post('/dish',{dish:this.value}); };

  setInterval(tickTimer, 1000);
  fetch('/latest').then(function(r){return r.json();}).then(render).catch(function(){});
})();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, body, ctype="application/json; charset=utf-8", code=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(PAGE, "text/html; charset=utf-8")
        elif self.path.split("?")[0] == "/tts":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                data, _hit = tts_mp3((qs.get("text") or [""])[0])
            except Exception as e:
                self._send(json.dumps({"error": "tts failed: %s" % e}), code=500)
                return
            self._send(data, "audio/mpeg")
        elif self.path.split("?")[0] == "/latest":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                since = int((qs.get("since") or ["0"])[0])
            except Exception:
                since = 0
            snap = _snapshot()
            if TASK["result"] is not None and TASK["id"] > since and not TASK["busy"]:
                snap["result"] = TASK["result"]
            self._send(json.dumps(snap, ensure_ascii=False))
        else:
            self._send(json.dumps({"error": "not found"}), code=404)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(n).decode("utf-8") if n else "{}"
            data = json.loads(body or "{}")
        except Exception:
            data = {}

        path = self.path
        if path == "/analyze":
            imgs = data.get("images") or []
            with BUF["lock"]:
                if BUF["frames"]:
                    imgs = list(BUF["frames"])
                    BUF["frames"] = []
            blank = {"next_step": "", "warning": "", "voice": "", "safety_level": "none",
                     "timer_seconds": 0, "step_done": False}
            if STATE["paused"]:
                out = dict(blank, kind="skip", skip=True, status="已暂停（识别已停，不消耗额度）")
            elif TASK["busy"]:
                out = dict(blank, kind="pending", status="识别中…")
            else:
                with TASK["lock"]:
                    TASK["busy"] = True
                threading.Thread(target=_run_task, args=(imgs,), daemon=True).start()
                out = dict(blank, kind="pending", status="识别中…")
        elif path == "/rescue":
            out = rescue((data.get("question") or "").strip() or "怎么办")
        elif path == "/review":
            out = review()
        elif path == "/next":
            with LOCK:
                if STATE["idx"] < len(_steps()) - 1:
                    STATE["idx"] += 1
                    STATE["step_start"] = time.time()
                else:
                    STATE["finished"] = True
            out = {"kind": "analyze", "status": "已切到下一步", "next_step": "", "warning": "",
                   "voice": "", "safety_level": "none", "timer_seconds": 0, "step_done": False}
        elif path == "/prev":
            with LOCK:
                if STATE["idx"] > 0:
                    STATE["idx"] -= 1
                    STATE["step_start"] = time.time()
            out = {"kind": "analyze", "status": "已回到上一步", "next_step": "", "warning": "",
                   "voice": "", "safety_level": "none", "timer_seconds": 0, "step_done": False}
        elif path == "/pause":
            with LOCK:
                STATE["paused"] = not STATE["paused"]
            out = {"kind": "analyze", "status": ("已暂停" if STATE["paused"] else "继续"),
                   "next_step": "", "warning": "", "voice": "", "safety_level": "none",
                   "timer_seconds": 0, "step_done": False}
        elif path == "/skip_timer":
            TIMER["end_ts"] = 0.0
            out = {"kind": "analyze", "status": "已跳过计时", "next_step": "", "warning": "",
                   "voice": "", "safety_level": "none", "timer_seconds": 0, "step_done": False}
        elif path == "/frame":
            with BUF["lock"]:
                BUF["frames"].append(data.get("data") or "")
                n = len(BUF["frames"])
            out = {"kind": "ack", "next_step": "", "warning": "", "voice": "",
                   "safety_level": "none", "timer_seconds": 0, "step_done": False,
                   "status": "已收到第 %d 帧" % n}
        elif path == "/reset":
            with BUF["lock"]:
                BUF["frames"] = []
            with LOCK:
                STATE["idx"] = 0
                STATE["step_start"] = time.time()
                STATE["status"] = ""
                STATE["finished"] = False
                STATE["paused"] = False
            TIMER["end_ts"] = 0.0
            CONFIRM["count"] = 0
            CONFIRM["idx"] = 0
            FILTER["prev_sig"] = None
            out = {"kind": "analyze", "status": "已重新开始", "next_step": "", "warning": "",
                   "voice": "", "safety_level": "none", "timer_seconds": 0, "step_done": False}
        elif path == "/dish":
            name = data.get("dish") or ""
            if name in RECIPES:
                with LOCK:
                    STATE["dish"] = name
                    STATE["idx"] = 0
                    STATE["step_start"] = time.time()
                    STATE["finished"] = False
                TIMER["end_ts"] = 0.0
                CONFIRM["count"] = 0
                CONFIRM["idx"] = 0
                FILTER["prev_sig"] = None
                out = {"kind": "analyze", "status": "已切换到 " + name, "next_step": "", "warning": "",
                       "voice": "", "safety_level": "none", "timer_seconds": 0, "step_done": False}
            else:
                out = {"kind": "error", "status": "没有这道菜", "next_step": "", "warning": "",
                       "voice": "", "safety_level": "none", "timer_seconds": 0, "step_done": False}
        else:
            self._send(json.dumps({"error": "not found"}), code=404)
            return

        out.pop("_snap", None)
        resp = _snapshot()
        resp.update(out)
        self._send(json.dumps(resp, ensure_ascii=False))


def lan_ip(target_host=None):
    if target_host:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((target_host, 80))
            return s.getsockname()[0]
        except Exception:
            pass
        finally:
            s.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip.startswith("198.18.") or ip.startswith("198.19.") or ip.startswith("127."):
                continue
            if ip.startswith("192.168.") or ip.startswith("10."):
                return ip
    except Exception:
        pass
    return "127.0.0.1"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8003)
    ap.add_argument("--dish", default="番茄炒蛋")
    args = ap.parse_args()
    if args.dish in RECIPES:
        STATE["dish"] = args.dish

    print("=" * 60)
    print(" 厨艺助手 · 移动网页版（功能与电脑端对齐）")
    print(" 菜品：", "、".join(RECIPES.keys()))
    print("")
    print(" 手机浏览器打开： http://%s:%d" % (lan_ip(), args.port))
    print("=" * 60)

    srv = ThreadingHTTPServer(("", args.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        STOP.set()
        print("\n已退出")


if __name__ == "__main__":
    main()
