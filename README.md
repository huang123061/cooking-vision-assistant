[# 厨艺视觉助手 · Cooking Vision Assistant

> 摄像头对着锅，AI 告诉你「现在什么状态、下一步做什么、火开多大」。
> A real-time cooking coach that watches your wok and talks you through it.

![Python](https://img.shields.io/badge/Python-3.10%2B-blue)
![OpenCV](https://img.shields.io/badge/OpenCV-4.x-green)
![License](https://img.shields.io/badge/License-MIT-yellow)

---

## 这个项目解决什么问题

菜谱只写「炒至变色」「油热后下锅」，可「变色到什么程度」「油热是什么样」，新手判断不了——
结果不是糊就是夹生，第二次还是不知道错在哪。

本项目把老师傅的「火候经验」拆成**模型可判定的视觉规则**（颜色、形态、出汁、冒烟、粘锅），
用手机摄像头实时看锅，告诉用户下一步该做什么。

## 效果

| 桌面端 HUD | 手机网页版 · 补救问答 |
|---|---|
| ![HUD](docs/hud.png) | ![Mobile](docs/mobile.jpg) |

## 系统架构

![Architecture](docs/architecture.png)

```
手机/摄像头采图
   └→ 帧过滤（模糊判定 + 区域差分 + 心跳兜底）   ← 不合格的帧直接丢，不上传
        └→ 时序拼接（T-2s | T-1s | NOW 三帧条带）
             └→ 云端工作流（知识检索 → 条件分支 → 多模态/补救大模型 → 代码解析 → 变量聚合）
                  └→ 防抖状态机（连续 2 次确认 + 每步最少 4 秒）→ 语音播报 + HUD
```

## 核心特性

- **三线程客户端**：采图 / 推理 / 渲染分离，推理阻塞不卡画面
- **帧过滤**：拉普拉斯方差判模糊（阈值 40）、ROI 差分判静止（阈值 0.015）、6 秒心跳兜底，
  实测**减少约 30% 云端调用**
- **时序条带拼图**：把最近 3 帧（跨度 2 秒）横向拼成一张图送模型，
  单次推理即可体现「正在变焦」「刚凝固」这类过程性变化
- **防抖状态机**：连续 2 次确认 + 每步最少停留 4 秒才推进步骤，抑制镜头抖动导致的误跳
- **敢说「不知道」**：画面无效（锅底倒扣、被遮挡）时输出「无法判断」，不硬编答案
- **手机网页版**：浏览器直接开摄像头，逐帧上传 + 异步识别轮询，端到端 4–9 秒
- **服务端语音合成**：iPhone 与多数安卓自带浏览器不支持 `speechSynthesis`，
  改为服务端 edge-tts 生成 mp3 + 前端 `<audio>` 播放（按文本 MD5 缓存）

## 快速开始

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 配置云端

复制 `.env.example` 为 `.env`，填入你自己的模型服务地址与凭据：

```ini
API_URL=https://<your-endpoint>/invocations
TOKEN=<your-token>
SESSION=<your-session-id>
CAMERA_INDEX=0
```

> 仓库不包含任何凭据。云端为一个可视化工作流（知识检索 → 条件分支 → 多模态模型 → 代码节点 → 变量聚合），
> 按 `docs/architecture.png` 的结构即可复现。

### 3. 运行

```bash
# 桌面端（摄像头）
python cooking_client.py 番茄炒蛋

# 桌面端（视频回放）
python cooking_client.py 番茄炒蛋 --source demo.mp4

# 手机网页版
python mobile_server.py --port 8003 --dish 番茄炒蛋
# 手机与电脑同一 Wi-Fi，浏览器打开 http://<电脑IP>:8003
# 注意：摄像头需要 https 或 localhost，公网测试请用隧道
```

### 4. 测试

```bash
python -m unittest discover -s tests -v
```

## 实测数据

真实厨房视频抽帧 **30 帧**（第 4/7/8 步各 10 帧，逐帧人工标注）：

| 指标 | 结果 |
|---|---|
| 状态描述合理率 | **96%（27/28）** |
| 步骤完成判定准确率 | **86%（24/28）** |
| 无效画面（锅底倒扣、遮挡） | **2/2 正确判为「无法判断」** |
| 单次分析端到端 | **4–9 秒** |
| 帧过滤节省调用 | **约 30%** |

> 误差集中在「食材已盛出 / 已进入下一步」这类边界情形。

## 目录结构

```
cooking_client.py      桌面客户端（采图/推理/HUD 三线程）
mobile_server.py       手机网页版服务（HTTP 服务 + 逐帧上传 + 异步识别）
recipes.json           15 道菜的步骤与验收标准（客户端用）
recipes/*.txt          知识库语料（菜名/食材/步骤/火力与时间/关键要点/常见错误/安全提示）
eval_benchmark.py      评测脚本
tests/                 单元测试
docs/                  架构图与界面截图
```

## 设计取舍

- **步骤会滞后于模型判断**：这是防抖设计的代价——宁可慢一步，也不误跳步
- **依赖网络**：模型在云端，离线不可用
- **不追求 100%**：86% / 96% 是有测试集、有误差分析的数，不是演示出来的数

## License

MIT
](https://github.com/huang123061/cooking-vision-assistant/blob/main/README.md)
