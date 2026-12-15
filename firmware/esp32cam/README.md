# ESP32-S3-CAM 视觉节点（A5-01）

> **状态：2026-12-06 真机验证通过（COM14，N16R8 + OV3660）。**
> 已完成：编译、烧录、出图（640×480 JPEG）、MJPEG 流 4.8~5.0fps、
> PSRAM 启用、WiFi 连 Windows 移动热点、snapshot/status 端点。
> 仍待现场复验：连续 10 分钟不断流、断电自恢复、遮挡报障、工位插座断电对照。
> 本板 `board_config.h` 的 Freenove 兼容引脚已实测可用（CameraWebServer 同款引脚表）。

## 为什么需要这一层

#16（视觉违规处置）与 #3（明火离人）都建立在「服务端能持续拿到帧」上。
拿不到帧时，系统唯一正确的结论是「这条防线瞎了」——不是「工位没人」。
所以固件要保证三件事：**帧不断、断了自己能回来、回来之后能被上层发现**。

## 编译与烧录（真机实测配方）

```bash
CLI="/d/liulan1/tools/arduino-cli/arduino-cli"
CFG="D:/liulan1/tools/arduino-cli/config/arduino-cli.yaml"
export TMP="D:\\liulan1\\tools\\arduino-cli\\config\\tmp"
export TEMP="$TMP"

# 必须显式开八线 PSRAM：默认 Disabled 时帧缓冲 malloc 失败，
# 表现为 `cam_hal: frame buffer malloc failed` + 0xffffffff + 3 秒重启循环
FQBN="esp32:esp32:esp32s3:FlashSize=16M,PSRAM=opi,PartitionScheme=app3M_fat9M_16MB"

"$CLI" --config-file "$CFG" compile --fqbn "$FQBN" \
  --build-path "D:/liulan1/毕设/.local/cam_build/build" .
"$CLI" --config-file "$CFG" upload --fqbn "$FQBN" -p COM14 \
  --build-path "D:/liulan1/毕设/.local/cam_build/build" .
```

- 板载 CH340K USB 转串口，`arduino-cli upload` 自动处理 RTS/DTR，
  **不需要手动短接 GPIO0**。板子枚举为 COM14（节点 B 是 COM8，别混）。
- `secrets.h` 从 `secrets.h.example` 复制并填热点凭据（`secrets.h` 已在 .gitignore）。
- 烧录用 USB 供电；**烧完必须拔 USB，换独立 5V/2A**，两路不能同时接。

## 三条接线硬约束

| 约束 | 为什么 | 做错的后果 |
|---|---|---|
| **独立 5V/2A 供电，绝不接工位插座** | `power_cut` 切的就是工位插座 | 切电后摄像头黑掉 → 拍不到整改画面 → 双通道复核变成凭嘴说；断电电涌还会让 CAM 反复重启，看起来像 WiFi 问题 |
| **USB-C 与外部 5V 不同时接** | 两路电源倒灌 | 花屏（轻）／烧稳压（重） |
| **不要占用 GPIO 33–37** | N16R8 的八线 PSRAM 内部连接这些脚 | 外接外设会与 PSRAM 打架，表现为随机死机或起不来 |

**2026-12-06 实测补充**：USB 供电时 ping 尖峰 506ms、流只有 0.5~1.6fps；
换独立 5V 后 ping 8~15ms、RSSI -15dBm、流恢复 4.8fps。供电是帧间隔抖动的
第一嫌疑，验收必须按上表执行。路由器 / 中继同样不能接工位插座。

## 帧率与分辨率

| 项 | 值 | 依据 |
|---|---|---|
| 分辨率 | 640×480（VGA） | 416 训练尺寸下再缩，人与帽子仍可分辨；再大则单帧 >100KB，2.4G 下延迟堆到秒级 |
| 帧率 | 5 fps | `ViolationPolicy` 默认按 5fps 折算（3 帧 ≈ 1.5 秒）。**改帧率必须同步改策略** |
| jpeg_quality | 12 | 单帧约 30~50KB（亮光）；暗光平坦画面 8~9KB 属正常 |
| fb_count | **1**（定版） | 见下方实验矩阵，双缓冲在 S3 驱动下不稳 |
| grab_mode | **WHEN_EMPTY** | LATEST 会递增停摆 |
| XCLK | 20 MHz | 10MHz 实测流完全卡死 |
| WiFi | `setSleep(false)` + `client.setNoDelay(true)` | 关省电、禁 Nagle，抖动 ±194ms → 最好 ±43ms |

### 2026-12-06 真机实验矩阵（cam_check 100 帧，抖动门槛 ±60ms）

| 配置 | 结果 |
|---|---|
| XCLK20M + 2fb + LATEST | 流前 1.7s 正常，之后帧间隔 2.6s→4.3s→16s+ 递增停摆 |
| XCLK20M + 1fb + WHEN_EMPTY + 200ms 软节流 | 4.4fps，抖动 ±84ms（**定版基础**） |
| 同上 + 固定曝光 | ±147ms 更差 → AE 不是抖动主因 |
| 2fb + WHEN_EMPTY | ±184ms |
| 去 200ms 软节流 | 1.5fps（write 阻塞叠加） |
| XCLK 10MHz | 流完全卡死 |

定版再叠加 `setNoDelay(true)` 后：最好一轮 202ms ±43ms（5.0fps 达标），
链路繁忙时 ±73~120ms。设备侧 `get=1ms` 证明取帧瞬时，剩余抖动来自
2.4GHz 热点 TCP 链路（Windows 移动热点），属环境因素，最终部署换更优 AP 复验。

`ViolationPolicy.for_fps(fps)` 就是为这件事准备的：帧率变了，帧数阈值要跟着折算，
否则「连续 3 帧」的实际时长会悄悄变。服务端显式装配入口是
`VisionPipeline.from_fps(reader, detector, measured_fps)`，它会同时折算去抖帧数与
盲检帧数（约 4 秒）；`cam_check.py` 会直接打印建议值。

帧宽高不再信写死的 640×480：`MjpegFrameSource` / `DirectoryFrameSource` 在首帧
从 JPEG SOF（或 PNG IHDR）读真实尺寸，写错配置时以像素为准并告警，
`strict_size=True` 则直接失败。换摄像头验收务必显式声明期望分辨率：

```
python tools/cam_check.py --url http://192.168.1.60/stream --expect-size 1280x720
```

## 端点

| 端点 | 用途 |
|---|---|
| `GET /stream` | MJPEG（`multipart/x-mixed-replace`），服务端 `MjpegFrameSource` 消费 |
| `GET /snapshot` | 单帧 JPEG。#16 复核页面的「现在长什么样」用它 |
| `GET /status` | JSON：IP、RSSI、累计帧数、运行时长、是否有 PSRAM |

## 接入服务端

```python
from kitchen.vision import FrameReader, MjpegFrameSource

source = MjpegFrameSource("http://192.168.1.60/stream", device_id="esp32cam-01")
reader = FrameReader(source, stale_after_sec=30)
reader.open()

frame = reader.read()          # None = 没新帧（看门狗会判离线）
pixels = reader.read_bytes(frame)   # 抓拍时才取像素
```

切帧按 JPEG 的 `FFD8`/`FFD9` 标记做，**不解析 multipart boundary**：
boundary 各家固件写法不同，换块板子就会静默失效；JPEG 标记是规范强制的。
纯函数 `extract_jpegs()` 有 6 条单测，真机连不上时也能验证这段逻辑。

**通用演示模式（2026-12-07）**：`--vision-detector general` 走 COCO 预训练
yolov8s（person，任意场景）+ phone 专精组合；活性模型（kitchen-v1）不动，
演示阈值单独放宽（person 0.30 / behavior 0.40）。适合办公室/家用环境演示，
不参与活性模型指标口径。火灾检测仍由火焰传感器（flame_a/b）+ 遥测注入承担。

**管理端「视觉监控」页（2026-12-07）**：前端 `#/vision` 每 1.5 秒轮询
`GET /api/vision/frame`，拿到的是服务端推理流正在消费的最近一帧（base64 JPEG +
帧摘要），**不直连摄像头 /stream**——固件单客户端，页面拉流会把推理挤掉。
真机实测 `available=true`、单帧约 11KB。

端到端联调（流 → YOLO 推理 → 判定层，2026-12-06 真机通过）：

```bash
# 60 秒闭环：打印模型版本/实测 fps/折算策略/类别计数/盲检
python -X utf8 tools/vision_live_check.py --url http://<ip>/stream --seconds 60

# 遮挡演练：ROI 工位视为占用，连续空帧达标即报 blind（挡镜头 30 秒可直接演示）
python -X utf8 tools/vision_live_check.py --url http://<ip>/stream --seconds 30   --assume-occupied --rois '[{"station_id":1,"bbox":[0.05,0.1,0.95,0.95]}]'
```

真机实测：195 ticks / 4.68fps / 推理均值 62ms / clock_fixes=0；
遮挡演练 106 ticks 中 90 帧报 blind，无占用假设时 0 误报。

### v5 双模型（phone 专精，2026-12-06）

kitchen-v1 / clean v4 的 phone 类只差冻结判据 C3（AP50 ≥ 0.30）：v4 实测 0.1036，
其余 5 类全达标（person 0.88 / hat 0.94 / mask 0.90 / uniform 0.81 / cigarette 0.96）。
数据侧根因是 phone 训练框只有 48~60 个（摊在 2 万张图，0.28%）。原 `datasets/vcln`
在仓库清理中丢失，无法原地重训，因此改为：

1. **COCO 2017 val 的 cell phone 子集**（214 图 / 262 框）——公开真实数据，
   `tools/vision_coco_phone.py extract` 生成 `datasets/vpho`（171/43 分割，判据 val 固定）；
2. **copy-paste 合成扩增**——`tools/vision_phone_synth.py` 把手机实例贴到
   COCO val 其余 4786 张背景图上（1500 张合成图，**排除判据 val 的 52 个实例防泄漏**）；
3. 训练 phone 单类 YOLOv8s（640），评测通过 C3 后 `tools/vision_coco_phone.py publish`
   写入活性 manifest 的 `phone_aux` 段（权重/裁决/审计三重哈希校验，AP<0.30 拒绝装载）；
4. 运行时 `CompositeDetector`：**主模型的 phone 框整体丢弃，用专精模型的 phone 框替换**
   （替换不是投票——低质量框会污染判定）。

**处置链路离线演示（2026-12-07）**：手机违规 → 切电 → 工单 → 双通道复核 → 恢复，
全链路 `pass=true`（`var/vision_disposal_demo.json`）。切电已接通下行桥
（`power_cut/CH3` 经 `_action_publisher` 到 MQTT actions topic），真机继电器会动作。

**结果（2026-12-07）**：phone 单类 YOLOv8s（512，4972 张真实训练图 = train2017 4801
+ val2017 171）正式评测 **AP50 = 0.6494，PASS**（冻结判据 C3 ≥ 0.30，实测是门槛的
2.16 倍）；`phone_aux` 已发布进活性 manifest（权重/裁决/审计三重哈希校验）。
离线端到端抽测：同一张 COCO 手机图，复合检测器输出 person×3、hat×2、phone×1。
中途合成扩增方案（1500 张 copy-paste）只到 AP50 0.266，**真实数据才是正解**——
合成图与真实域差异太大，已从训练集移除（审计保留在 `var/phone_synth/`）。

## 验收清单（2026-12-06 真机进度）

1. [x] 串口看到 `[wifi] <ip>`，浏览器打开 `http://<ip>/status` 返回 JSON
2. [x] `http://<ip>/snapshot` 能存下一张清晰的 640×480 图
3. [x] `http://<ip>/stream` 连续 10 分钟不断流（两次长测：笔记本热点 610s/880 帧、
       手机热点 610s/423 帧，均 **0 断流 0 重连**；平均帧率受链路吞吐限制 0.7~1.4fps）
4. [x] 拔掉电源 5 秒再上电，40 秒内自动恢复推流（2026-12-06 实测：上电后连上热点、
       推流恢复，抖动 ±51ms）
5. [ ] 热点/路由器整体关闭再恢复，摄像头自动重连（固件有 20 秒 WiFi 重试 + 重启逻辑）
6. [x] 服务端 `python tools/cam_check.py --url http://<ip>/stream` 连续收 100 帧，
       无时钟修正、无头尾不完整。抖动受链路状态波动：手机热点最好 **±51~57ms 达标**，
       笔记本 Windows 热点 ±73~318ms 不达标（见已知限制「链路吞吐」）
7. [ ] **把工位插座断电**，确认摄像头仍在推流（验证独立供电这条约束，部署现场演示）
8. [ ] 用胶带挡住镜头 30 秒，确认服务端报「视觉被遮挡」而不是「无人」（需服务端管线运行）

第 7 条是这份固件存在的核心理由，答辩现场可以直接演示：切电之后画面还在。

## 已知限制

- **#3 明火离人视觉联锁已接入（2026-12-06）**：`KitchenRuntime` 内建 `flame_guard`，
  `VisionPipeline` 通过 `FlameVisionLink` 把视觉帧投递给它，规则 22（flame_b）的
  `requires vision_no_person > 0.5` 由此生效——视觉判定无人 + 火焰信号 → 关阀/切电/
  声光/语音。单灶部署用 `station_id=None`（全画面）；多灶要给每个灶一个 guard 并用
  `rule_ids` 圈定。视觉线程停摆 30 秒后守卫自动降级为「有人」，只告警不误关阀；
  返岗刷卡（`/api/action/scan`）会复位 #3 工位锁。
- **视觉故障不阻断管理端（2026-12-06 真机断网实测后修复）**：帧源首连失败、ROI 配置
  不完整、模型资产缺失时，管理端照常启动，视觉线程后台重连；看板 `/api/kpi` 与
  `/api/degrade` 明确报「视觉离线：<原因>」，`vision_flame`/`vision_disposal` 标记为
  degraded/off。旧行为是 `VisionRuntime.start()` 直接抛异常导致整个服务起不来——
  摄像头断电一次，管理端跟着挂，这不可接受。已验证场景：设备离线启动、只配 URL 不配
  ROI、ROI JSON 非法、镜像不支持视觉（`KITCHEN_VISION_RUNTIME_SUPPORTED=0`）。
- **没有音频**：整改语音由管理端电脑扬声器播放（A8-04，不占端侧 GPIO、不采购 DFPlayer），不在摄像头上。
  CAM 只有一个麦克风输入且音质很差，播报听不清等于没播。
- **没有本地缓存**：断网期间帧直接丢弃。视觉不是安全类数据（安全阈值在
  端侧主控执行，见 A6-01），断网时按「视觉离线」降级就够了，不需要补传。
- **单客户端（已加自愈）**：`WiFiServer` 一次只服务一个连接。真机实测发现：对端异常断开
  （NAT 丢 FIN）后 `client.connected()` 一直为真，设备被死连接永久锁死，必须断电恢复
  （2026-12-06 复现：kill 拉流进程后 frames 停在 89，后续连接全部超时）。
  固件已加两道自愈：① `server.hasClient()` 发现新连接即让位；② 整帧写不出去且距上次
  成功超过 10 秒判死连接断开。强杀后立即重连已实测通过。仍需要真正多客户端时改用
  `esp_http_server` 的 `httpd_resp_send_chunk`，或在服务端做一路拉流、多路分发。
- **板载 WS2812（GPIO48）**：上电默认常亮（板子硬件默认状态，非固件驱动），
  `setup()` 里用 `neopixelWrite(48, 0, 0, 0)` 关闭。GPIO48 与节点 B 的蜂鸣器
  冲突未解（P1，见 `docs/真机与视觉验收清单.md`），摄像头节点不接外设所以无影响。
- **链路吞吐（帧率上限的真正原因）**：ESP32 lwip 的 TCP 发送窗口默认只有 **5744 字节**，
  热点/AP 的 RTT 40~140ms 时吞吐 ≈ 窗口/RTT ≈ **40KB/s**；帧率 = 吞吐 ÷ 帧大小。
  真机实测两次不同场景吞吐恒在 36~39KB/s（8.4KB/帧×4.7fps ≈ 22.7KB/帧×1.6fps）。
  这是链路层约束，不是固件 bug：手机热点对照下抖动 ±51~57ms 达标，同一设备同一个固件
  在笔记本 Windows 移动热点下 ±73~318ms——**瓶颈在 AP/网卡，不在摄像头**。
  真实路由器部署 RTT 在 5~20ms 量级，吞吐约 1MB/s，5fps×q12 轻松满足。
  当前 `JPEG_QUALITY=20`（帧约 8~14KB）是差链路下的折中，部署环境可回 12。
  服务端 `VisionPipeline.from_fps(measured_fps)` 按实测帧率折算去抖/盲检帧数兜底。