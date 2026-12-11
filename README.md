# rebot-record

Seeed B601-DM 7 轴机械臂的常驻控制、动作录制与回放服务，配套可选的 reBot Arm 102（PiPER Mate）主臂用于遥操与示教。

服务采用待机优先与自动上线架构：只要从臂接电连上主机，无需连接主臂即可直接通过浏览器点播、排队或循环播放动作；插上主臂后自动解锁遥操与录制。

支持任意 x86_64 / ARM64 Linux 主机（Docker 或原生部署），Web UI 通过局域网任意浏览器访问。

## 核心能力

- 待机优先与只接从臂回放：开机进入 `offline`，检测到从臂真实电机反馈后自动上线到 `standby`，不依赖主臂即可单次、循环或队列播放动作。
- 主从臂热插拔与双波特率探测：后台每 1.5 秒巡检串口。从臂走 HDSC CDC / CH343；主臂走只读舵机握手，自动分辨多路 CH340，并依次探测 `1 Mbps` 与 `115200` 波特率。
- 全模式物理安全门禁：遥操、录制、过渡、回放和回归全部经过限位裁剪、角速度限幅和突跳检测；急停进入 `paused` 锁定态，断线重连不会解除，必须人工点击解除锁定。
- 回零验证卸力：一键回零失能先平滑回到零位，读取 6 个臂关节实际角度确认到位后才关闭力矩；未确认到位时保持使能并锁进 `paused`。
- 外部程序让权与上电巡展：支持一键释放串口（`released`）给外部抓取或脚本使用，用完收回；可选配置冷启动首次上线自动倒计时巡展。
- LeRobot 动作导入：内置 `scripts/import_lerobot_recordings.py`，可把 `lerobot-demo` 的角度制 JSON 批量转换并校验后导入动作库。

## 快速部署（Linux + Docker）

### 1. 确认宿主机串口 major 号

```bash
ls -l /dev/ttyUSB* /dev/ttyACM* 2>/dev/null
```

常见设备号为 `188`（CH340 主臂）、`166`（HDSC CDC 从臂）、`170`（CH343）。如果目标主机内核分配了其他 major 号，同步修改 `deploy/docker-compose.yml` 中的 `device_cgroup_rules`。

### 2. 导入已有动作（可选）

如果机器上有历史 `lerobot-demo` 录制文件，先做一次转换预览，确认无异常后再写入 `recordings/`：

```bash
uv run python scripts/import_lerobot_recordings.py ~/lerobot-demo/recordings --dry-run
uv run python scripts/import_lerobot_recordings.py ~/lerobot-demo/recordings --dest ./recordings
```

### 3. 启动容器

```bash
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml logs -f
```

默认对外端口为 `5000`（可用 `REBOT_PORT` 覆盖），在局域网浏览器打开：

```text
http://<主机IP>:5000
```

## 基本操作

1. 从臂上电并接入 USB 后，页面自动从离线切到待机，右侧动作库可以直接点播、循环或勾选多个动作组成队列播放。
2. 需要遥操或录新动作时，插上主臂并上电，1.5 秒内自动点亮遥操与录制入口；遥操中拔掉主臂会安全退回待机，播放中拔掉主臂不受影响。
3. 任何运动过程中按页面急停键或键盘 `Esc` 会立刻锁定在当前姿态（`paused`）；排除现场问题后点击「解除锁定」回到待机。
4. 收工或准备搬运时点击「回零失能」，机械臂缓慢回零并确认到位后卸力；下次点播任意动作会自动重新使能并平滑过渡起步。
5. 需要让出串口给外部程序（如视觉抓取容器）时，点击「让出硬件」安全回零关口；外部程序结束后点击「收回硬件」。

## 架构概览

```text
Browser (React + TypeScript + Tailwind SPA)
   │  REST /api/*  &  WebSocket /ws (10 Hz)
   ▼
FastAPI (backend/app.py)
   ├─ Control Thread (default 30 Hz, backend/controller.py)
   │    ├─ Master read (optional CH340 / FashionStar UART)
   │    ├─ Safety Gate (limits + slew + spike + NaN reject)
   │    └─ Slave write (HDSC CDC / DM_CAN 7-axis)
   └─ Hardware Supervisor Thread (1.5 s)
        ├─ Idle active CAN health check / active-motion passive feedback check
        └─ Hot-plug discovery & safe fallback
```

## 常用环境变量

完整定义见 `backend/config.py`，均可在 `deploy/docker-compose.yml` 中配置：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `REBOT_PORT` | `5000` | Docker 宿主机映射端口 |
| `SLAVE_PORT` | 自动探测 | 指定从臂串口（如 `/dev/rebot-slave`） |
| `MASTER_PORT` | 自动探测 | 指定主臂串口（如 `/dev/rebot-master`） |
| `MASTER_BAUDRATE` | 自动探测 | 指定主臂波特率；留空依次探测 `1000000` 与 `115200` |
| `REBOT_BAUDRATE` | `921600` | 从臂 USB-CAN 串口波特率 |
| `REBOT_GRIPPER` | `1` | 是否启用夹爪映射 |
| `REBOT_GRIPPER_FORCE` | `350` | 夹爪力控电流上限（范围 `50`-`5000`） |
| `REBOT_UPDATE_HZ` | `30` | 控制循环频率 |
| `REBOT_TRANSITION_TIME` | `0.6` | 播放前过渡到动作首帧的最短时间（秒） |
| `REBOT_FOLLOW_TRANSITION_TIME` | `1.5` | 待机进入遥操的最短平滑时间（秒） |
| `REBOT_RETURN_TIME` | `2.0` | 从遥操发起的单次播放结束后滑回主臂的时长（秒） |
| `REBOT_SAFETY_DEFAULT` | `1` | 启动时默认开启安全限幅与突跳保护 |
| `REBOT_AUTO_PLAY_ACTION` | 空 | 可选，冷启动首次上线自动循环播放的动作 ID 或名称 |
| `REBOT_AUTO_PLAY_DELAY` | `3.0` | 自动巡展启动前倒计时（秒） |
| `REBOT_MODE_LOCK_PATH` | 空 | 可选，与外部程序共享的 `flock` 文件路径 |
| `REBOT_RECORDINGS_DIR` | `./recordings` | 动作库与设置文件存储目录 |
| `REBOT_MOCK` | `0` | 设为 `1` 启动纯内存模拟硬件，用于 macOS 与前端联调 |

## 数据与存储

动作文件保存在 `recordings/actions/<uuid>.json`（原子写入，名称存在文件内，按创建时间排序），巡展配置保存在 `recordings/settings.json`。如果 `actions/` 为空且根目录存在旧版 `slot_<N>.json`，首次启动会自动导入并保留原文件。

## 本地开发与测试

```bash
# 后端无硬件联调（macOS / Linux）
REBOT_MOCK=1 uv run uvicorn backend.app:app --reload --port 8000

# 后端单元测试
uv run pytest -v tests/

# 前端热重载开发（代理 /api 与 /ws 到 :8000）
cd frontend && npm install && npm run dev

# 前端类型检查与生产构建
cd frontend && npm run build
```

## 常见问题

- 页面一直停在离线：确认从臂 24 V 电源已通电且 USB-CAN 线插牢；只有 USB 通电、电机没 24 V 供电时，服务会拒绝上线以避免假零点瞬移。
- 主臂插上没反应：查看容器日志确认是否被 `MASTER_BAUDRATE` 锁错波特率，或宿主机 `device_cgroup_rules` 缺少 `188`。
- 回零失能失败并进入锁定：检查机械臂是否被物理遮挡或某臂关节未回到零位附近，排除后先解除锁定再重试。

## License

MIT。`backend/u2can/` 来自 [cmjang/DM_CAN](https://github.com/cmjang/DM_CAN)（MIT）。
