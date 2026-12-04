# 本机 Windows 真机部署（答辩演示用）

真机固件 → 本机 broker → 生产服务 → runtime.db → 看板，全链路在本机跑通。
云侧 Docker 部署见上级目录（mosquitto / docker-compose.yml）。

## 组件

| 文件 | 作用 | 端口 |
|---|---|---|
| `mqtt_broker.py` | amqtt 纯 broker，零模拟器数据 | 0.0.0.0:1883 |
| `run_server.py` | 生产服务（API + 静态前端 + MQTT 网关） | 127.0.0.1:8848 |
| `clear_retained.py` | retained 毒丸清钉 + 验证工具 | — |

## 启动顺序

```powershell
# 1. broker（必须先起）
C:\Users\chenzhiming\AppData\Local\Programs\Python\Python311\python.exe deploy\local_windows\mqtt_broker.py

# 2. 生产服务
C:\Users\chenzhiming\AppData\Local\Programs\Python\Python311\python.exe deploy\local_windows\run_server.py

# 3. 板子上电（固件 secrets.h 指向 192.168.1.3:1883 = 本机 WLAN 口）
```

看板入口 `http://127.0.0.1:8848`；遥测库 `var/runtime.db`。

## 为什么用系统 Python

防火墙对 1883 入站只放行了系统 `python.exe`（免管理员），便携版解释器没有
规则。amqtt/paho 依赖由脚本内 `AMQTT_SITE_PACKAGES` 注入便携 site-packages。
换机器部署时改该环境变量即可。

## retained 毒丸纪律（2026-12-03 破案教训）

- amqtt 0.12 对**每个新连接**无条件推 retained（无需订阅）。
- 任何客户端禁止 `publish(topic, payload, retained=true)` 发布遥测/事件——
  毒丸会打断手写 MQTT 客户端的 PUBACK 状态机（生产固件曾因此死循环）。
- 冒烟固件 `wifi_mqtt_smoke.ino` 已拆雷（去 retained 参）；若再出现
  "连上即被断开"，先跑 `clear_retained.py` 清钉再排查。

## 与演示环境的隔离（A10）

真机数据（1883 + runtime.db）与演示模拟器（18883 + live_demo.db）严格分离，
库文件不共用，真/假数据不得共存于同一帧流。
