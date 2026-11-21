// 摄像头节点引脚表（A5-01）
//
// 2026-11-20 主控迁移到 ESP32-S3：默认板型改为 **ESP32-S3-CAM**（Freenove 兼容
// N16R8 + OV3660）。切换板型只需在 esp32cam_stream.ino 改一行 CAMERA_MODEL_*。
//
// 常见板型差异：
//   ESP32-S3-CAM —— 下面第二套（Freenove 兼容板，N16R8 八线 PSRAM）
//   AI-Thinker   —— ESP32 老款，第一套；原 v1.0 设计用它
//   XIAO ESP32S3 —— 完全不同的引脚，且 Sense 版无八线 PSRAM
//   WROVER-KIT   —— 有 PSRAM，但 CAM 接口要另外接线
//
// ⚠️ S3-CAM 没有统一标准：同样叫「ESP32-S3-CAM」，Freenove / 微雪 / 杂牌的
// D0~D7 顺序可能不同。**到货必须先用 esp32-camera 的 CameraWebServer 示例
// 核对一遍**，确认出图后再把这里的数值抄过来，不要直接信任本文件。
//
// 引脚抄错的典型表现：
//   * 全黑 / 全绿      → D0~D7 有一根接错
//   * 初始化 0x105      → 检测不到 sensor，查 SIOD/SIOC/PWDN
//   * 连续重启          → 5V 供电不足，或 PWDN 接错
//   * 花屏 / 条纹       → XCLK 太高，先降到 10 MHz 验证
//
// 抄完别信注释，按固件 README 的验收清单跑一遍。

#ifndef BOARD_CONFIG_H
#define BOARD_CONFIG_H

#if defined(CAMERA_MODEL_ESP32S3_CAM)

// Freenove ESP32-S3-WROOM CAM（N16R8 + OV3660）参考值。
// 这些脚被摄像头独占，节点 A 不再外接任何其他外设。
#define PWDN_GPIO_NUM     -1
#define RESET_GPIO_NUM    -1
#define XCLK_GPIO_NUM     15
#define SIOD_GPIO_NUM      4     // SCCB SDA
#define SIOC_GPIO_NUM      5     // SCCB SCL

#define Y9_GPIO_NUM       16
#define Y8_GPIO_NUM       17
#define Y7_GPIO_NUM       18
#define Y6_GPIO_NUM       12
#define Y5_GPIO_NUM       10
#define Y4_GPIO_NUM        8
#define Y3_GPIO_NUM        9
#define Y2_GPIO_NUM       11
#define VSYNC_GPIO_NUM     6
#define HREF_GPIO_NUM      7
#define PCLK_GPIO_NUM     13

#elif defined(CAMERA_MODEL_AI_THINKER)

// AI-Thinker ESP32-CAM（OV2640），v1.0 设计用的板子，保留备查
#define PWDN_GPIO_NUM     32
#define RESET_GPIO_NUM    -1     // AI-Thinker 的 RESET 没引出
#define XCLK_GPIO_NUM      0
#define SIOD_GPIO_NUM     26     // SCCB SDA
#define SIOC_GPIO_NUM     27     // SCCB SCL

#define Y9_GPIO_NUM       35
#define Y8_GPIO_NUM       34
#define Y7_GPIO_NUM       39
#define Y6_GPIO_NUM       36
#define Y5_GPIO_NUM       21
#define Y4_GPIO_NUM       19
#define Y3_GPIO_NUM       18
#define Y2_GPIO_NUM        5
#define VSYNC_GPIO_NUM    25
#define HREF_GPIO_NUM     23
#define PCLK_GPIO_NUM     22

#else
#error "未选择板型：在 esp32cam_stream.ino 里定义 CAMERA_MODEL_ESP32S3_CAM 或 CAMERA_MODEL_AI_THINKER"
#endif

#endif  // BOARD_CONFIG_H