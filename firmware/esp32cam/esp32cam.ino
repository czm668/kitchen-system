/*
 * ESP32-S3-CAM MJPEG 推流（A5-01）
 *
 * ============================================================
 *  ✅ 2026-12-06 真机验证（COM14，N16R8 + OV3660）
 * ============================================================
 *
 * 已通过：编译（esp32 core 2.0.17）、烧录、出图（640×480 JPEG）、
 * 流 5fps、PSRAM 启用、WiFi 连热点、snapshot。真机实测关键结论：
 *
 * 1. **FQBN 必须显式开八线 PSRAM**，否则帧缓冲分配失败（0xffffffff）
 *    并 3 秒重启循环（`cam_hal: frame buffer malloc failed`）：
 *      esp32:esp32:esp32s3:FlashSize=16M,PSRAM=opi,PartitionScheme=app3M_fat9M_16MB
 * 2. 缓冲参数定版 **fb_count=1 + CAMERA_GRAB_WHEN_EMPTY**：
 *    2+LATEST 实测流前 1.7s 正常、之后帧间隔 2.6s→4.3s→16s+ 递增停摆；
 *    2+WHEN_EMPTY 抖动 ±184ms；1+WHEN_EMPTY 抖动最稳。
 * 3. `WiFi.setSleep(false)` + `client.setNoDelay(true)`：关省电、禁 Nagle。
 *    真机实测 setNoDelay 把抖动从 ±194ms 压到最好 ±43ms（5.0fps）。
 * 4. **供电是帧间隔抖动第一嫌疑**：USB 供电时 ping 尖峰 506ms、流 0.5~1.6fps；
 *    换独立 5V 后 ping 8~15ms、RSSI -15dBm。验收必须独立 5V。
 * 5. 板载 WS2812（GPIO48）上电默认常亮，setup 里 neopixelWrite 关掉。
 * 6. 画面暗光下 JPEG 仅 8~9KB（VGA），cam_check 的 12KB 下限是亮光参考值，
 *    暗光测试属正常，勿误判为编码故障。
 *
 * ------------------------------------------------------------
 *  三条接线硬约束（写错就白干，不是建议）
 * ------------------------------------------------------------
 *
 * 1. **必须独立 5V/2A 供电，绝不接工位插座。**
 *    #16 的 power_cut 切的就是工位插座。摄像头跟着工位取电，一断电就瞎，
 *    于是「拍不到整改画面 → 复核只能凭人嘴说 → 双通道复核形同虚设」。
 *    更隐蔽的是断电瞬间的电涌会让 CAM 反复重启，串口日志刷屏，看起来
 *    像 WiFi 问题，实际是供电策略错了。
 *
 * 2. **USB-TTL 与 5V 不能同时接。**
 *    烧录时用 USB-TTL 的 5V；烧完拔掉，换独立电源。两路同时供会倒灌，
 *    轻则摄像头花屏，重则烧稳压。
 *
 * 3. **GPIO0 拉低才能进下载模式。**烧完必须断开 GPIO0-GND，否则重启后
 *    一直停在下载模式（表现为「摄像头连不上、串口无输出」）。
 *    （本板载 CH340K USB 转串口，arduino-cli upload 自动处理 RTS/DTR，
 *     无需手动短接。）
 *
 * ------------------------------------------------------------
 *  帧率与分辨率
 * ------------------------------------------------------------
 *
 * 640×480 @ 5fps。判定层的 `ViolationPolicy` 默认按 5fps 折算帧数
 * （3 帧 ≈ 1.5 秒）。把这里改成 15fps 会让同样的策略变成 0.2 秒就报警——
 * 单帧抖动全被当成真违规，现场会把摄像头遮住。改帧率必须同步改策略
 * （`ViolationPolicy.for_fps()`）。
 *
 * jpeg_quality 取 12（0 最好、63 最差）。再高会让单帧超过 60KB，
 * 2.4G 弱信号下推流卡顿、延迟堆到秒级，#3 的 12 秒判据就没意义了。
 */

#include "esp_camera.h"
#include <WiFi.h>
#include <esp_task_wdt.h>

// ---------------------------------------------------------------- 板型
// 节点 A 用 ESP32-S3-CAM（N16R8 + OV3660）。同型号已有 50 元渠道，保留该方案。
// 只做 MJPEG 推流，推理在服务端，PSRAM 用不满但不影响使用。
// 老 ESP32-CAM 可作备选：把下面一行改成 CAMERA_MODEL_AI_THINKER（引脚表见 board_config.h）。
#define CAMERA_MODEL_ESP32S3_CAM
#include "board_config.h"

// ---------------------------------------------------------------- 网络
// 放在 secrets.h 里，别把密码提到 git（本文件在版本库里）
#include "secrets.h"          // WIFI_SSID / WIFI_PASS / CAM_HOSTNAME

// ---------------------------------------------------------------- 参数
#define FRAME_INTERVAL_MS 200     // 5 fps，与判定层策略对齐
// JPEG 质量：0 最好、63 最差。真机实测（2026-12-06）发现链路吞吐被锁在
// ~40KB/s：ESP32 lwip 的 TCP 发送窗口只有 5744B，热点/AP 的 RTT 40~140ms，
// 吞吐≈窗口/RTT。帧率 = 吞吐/帧大小，所以亮场景 22.7KB/帧时只有 1.6fps，
// q12 撑不住 5fps。q20 把帧压到 ~12KB，换来 3fps+；真实路由部署 RTT 低，
// 可回 q12。另有服务端 VisionPipeline.from_fps 按实测 fps 折算兜底。
#define JPEG_QUALITY 20
#define WDT_TIMEOUT_SEC 20        // 任务看门狗：卡死 20 秒自动重启
#define STATUS_LED -1             // GPIO33 撞八线 PSRAM，不用板载灯

WiFiServer server(80);
unsigned long lastFrameAt = 0;
unsigned long framesServed = 0;
unsigned long wifiDrops = 0;

void setupCamera() {
  camera_config_t config = {};
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer   = LEDC_TIMER_0;
  config.pin_d0       = Y2_GPIO_NUM;
  config.pin_d1       = Y3_GPIO_NUM;
  config.pin_d2       = Y4_GPIO_NUM;
  config.pin_d3       = Y5_GPIO_NUM;
  config.pin_d4       = Y6_GPIO_NUM;
  config.pin_d5       = Y7_GPIO_NUM;
  config.pin_d6       = Y8_GPIO_NUM;
  config.pin_d7       = Y9_GPIO_NUM;
  config.pin_xclk     = XCLK_GPIO_NUM;
  config.pin_pclk     = PCLK_GPIO_NUM;
  config.pin_vsync    = VSYNC_GPIO_NUM;
  config.pin_href     = HREF_GPIO_NUM;
  config.pin_sscb_sda = SIOD_GPIO_NUM;
  config.pin_sscb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn     = PWDN_GPIO_NUM;
  config.pin_reset    = RESET_GPIO_NUM;
  config.xclk_freq_hz = 20000000;
  config.pixel_format = PIXFORMAT_JPEG;

  // 先小分辨率试一次：PSRAM 不足的板子直接给 UXGA 会 malloc 失败，
  // 表现为 `cam_hal: EV-EOF-OVF` 刷屏、帧率为 0
  // 定版参数（2026-12-06 真机实验矩阵，cam_check 100 帧，抖动门槛 ±60ms）：
  //   2fb+LATEST → 递增停摆；1fb+WHEN_EMPTY → 4.4fps ±84ms 最优；
  //   固定曝光 → ±147ms（排除 AE）；2fb+WHEN_EMPTY → ±184ms；去软节流 → 1.5fps。
  if (psramFound()) {
    config.frame_size   = FRAMESIZE_VGA;   // 640x480
    config.jpeg_quality = JPEG_QUALITY;
    config.fb_count     = 1;               // 单缓冲（双缓冲在 S3 驱动下不稳）
    config.fb_location  = CAMERA_FB_IN_PSRAM;
    config.grab_mode    = CAMERA_GRAB_WHEN_EMPTY;
  } else {
    config.frame_size   = FRAMESIZE_VGA;
    config.jpeg_quality = JPEG_QUALITY;
    config.fb_count     = 1;
    config.grab_mode    = CAMERA_GRAB_WHEN_EMPTY;
  }

  esp_err_t err = esp_camera_init(&config);
  if (err != ESP_OK) {
    Serial.printf("[cam] 初始化失败 0x%x，检查引脚表与 5V/2A 供电\n", err);
    delay(3000);
    ESP.restart();          // 不重启的话会一直返回空帧，上层看到的是「没人」
  }

  sensor_t *s = esp_camera_sensor_get();
  Serial.printf("[cam] PID=0x%04x VER=0x%02x MIDL=0x%02x MIDH=0x%02x\n",
                s->id.PID, s->id.VER, s->id.MIDH, s->id.MIDL);
  Serial.printf("[cam] framesize=%d quality=%d xclk=%u Hz\n",
                s->status.framesize, s->status.quality, 20000000);
  s->set_vflip(s, 1);       // 倒装的板子要开；装反了画面是天翻地覆的，
  s->set_hmirror(s, 1);     // 判定层不会报错，只会一直判错
}

void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(CAM_HOSTNAME);
  // 关 modem sleep：默认省电模式按 DTIM 间隔收包，推流时引入百毫秒级抖动
  WiFi.setSleep(false);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("[wifi] 连接中");
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
    if (millis() - start > 20000) {
      // WiFi 连不上就不让 loop 空转：重启比「永远离线」好，
      // 至少上层能看到帧源在反复上下线
      wifiDrops++;
      Serial.println("\n[wifi] 20 秒未连上，重启");
      ESP.restart();
    }
  }
  Serial.printf("\n[wifi] %s → http://%s/stream\n",
                WiFi.localIP().toString().c_str(), WiFi.localIP().toString().c_str());
}

void setup() {
  Serial.begin(115200);
  Serial.setDebugOutput(false);
  // 板载 WS2812 在 GPIO48，上电默认常亮（不是本固件驱动的，是板子默认状态）。
  // 摄像头节点这个脚不外接任何东西，直接关掉省电也省眼。
  neopixelWrite(48, 0, 0, 0);
  #if STATUS_LED >= 0
  pinMode(STATUS_LED, OUTPUT);
#endif

  // 任务看门狗：摄像头驱动偶发卡死（DMA 挂了），没有看门狗就整机僵住，
  // 上层只能看到「视觉离线」，而这个离线是永久性的
  esp_task_wdt_init(WDT_TIMEOUT_SEC, true);
  esp_task_wdt_add(NULL);

  setupCamera();
  connectWiFi();
  server.begin();
  Serial.println("[http] 服务已启动：/stream（MJPEG）、/snapshot（单帧）");
}

// ---------------------------------------------------------------- MJPEG 流
void handleStream(WiFiClient &client) {
  client.setNoDelay(true);   // 禁 Nagle：否则小包合并发送，帧到达时刻被拖后
  client.println("HTTP/1.1 200 OK");
  client.println("Content-Type: multipart/x-mixed-replace; boundary=frame");
  client.println("Cache-Control: no-cache");
  client.println("Connection: close");
  client.println();

  unsigned long lastSendAt = millis();   // 最后一次整帧写成功的时刻
  while (client.connected()) {
    esp_task_wdt_reset();                 // 服务客户端期间也要喂狗

    // 新客户端抢占：单客户端模型下，旧连接若已半开（对端异常断开、
    // NAT 丢 FIN），connected() 会一直为真，新连接进不来直到 TCP keepalive
    // （默认 2 小时）超时。真机 2026-12-06 实测：kill 拉流进程后设备
    // frames 停在 89、后续所有连接超时，必须断电才恢复。让位优先。
    if (server.hasClient()) {
      Serial.println("[stream] 新客户端抢占，旧连接让位");
      break;
    }

    unsigned long now = millis();
    if (now - lastFrameAt < FRAME_INTERVAL_MS) {
      delay(5);
      continue;
    }
    lastFrameAt = now;

    unsigned long t0 = millis();
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) {
      Serial.println("[cam] 取帧失败");
      continue;                            // 不 break：偶发失败不该断流
    }
    unsigned long t_get = millis();
    client.printf("--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n",
                  fb->len);
    size_t sent = client.write(fb->buf, fb->len);
    client.print("\r\n");
    unsigned long t_end = millis();
    esp_camera_fb_return(fb);
    framesServed++;

    // 写超时自愈：整帧写不出去且距上次成功超过 10 秒 → 判死连接断开。
    // 没有这条，死连接会把单客户端模型永久锁死（上面抢占只能兜新连接）。
    if (sent == fb->len) {
      lastSendAt = millis();
    } else if (t_end - lastSendAt > 10000) {
      Serial.printf("[stream] 写阻塞 %lus，断开死连接\n",
                    (t_end - lastSendAt) / 1000);
      break;
    }

    // 每 100 帧打一次分段耗时（get≈1ms 正常；write 才是链路抖动来源）
    if (framesServed % 100 == 0) {
      Serial.printf("[stream] #%lu len=%u get=%lums write=%lums\n",
                    framesServed, fb->len, t_get - t0, t_end - t_get);
    }
  }
  client.stop();
}

// ---------------------------------------------------------------- 单帧
void handleSnapshot(WiFiClient &client) {
  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) {
    client.println("HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n");
    return;
  }
  client.println("HTTP/1.1 200 OK");
  client.println("Content-Type: image/jpeg");
  client.printf("Content-Length: %u\r\n", fb->len);
  client.println("Connection: close");
  client.println();
  client.write(fb->buf, fb->len);
  esp_camera_fb_return(fb);
}

void handleStatus(WiFiClient &client) {
  client.println("HTTP/1.1 200 OK");
  client.println("Content-Type: application/json");
  client.println("Connection: close");
  client.println();
  client.printf("{\"device_id\":\"%s\",\"ip\":\"%s\",\"rssi\":%d,"
                "\"frames\":%lu,\"uptime_ms\":%lu,\"psram\":%s}\r\n",
                CAM_HOSTNAME,
                WiFi.localIP().toString().c_str(),
                WiFi.RSSI(),
                framesServed,
                millis(),
                psramFound() ? "true" : "false");
}

void loop() {
  esp_task_wdt_reset();

  // WiFi 掉线自己重连：不重连的话进程还在、端口还开着，但流是死的，
  // 上层看门狗要等 30 秒才判离线，中间这段时间的违规全漏
  if (WiFi.status() != WL_CONNECTED) {
    wifiDrops++;
    Serial.println("[wifi] 掉线，重连");
    WiFi.disconnect();
    connectWiFi();
    return;
  }

  WiFiClient client = server.available();
  if (!client) {
    delay(2);
    return;
  }

  // 读请求行（GET /stream HTTP/1.1）
  unsigned long deadline = millis() + 2000;
  String request = "";
  while (client.connected() && millis() < deadline && !request.endsWith("\r\n")) {
    if (client.available()) request += (char)client.read();
  }

  if (request.indexOf("GET /stream") >= 0) {
    handleStream(client);
  } else if (request.indexOf("GET /snapshot") >= 0) {
    handleSnapshot(client);
  } else if (request.indexOf("GET /status") >= 0) {
    handleStatus(client);
  } else {
    client.println("HTTP/1.1 404 Not Found\r\nConnection: close\r\n");
    client.println("可用端点：/stream /snapshot /status");
  }
  client.stop();
}
