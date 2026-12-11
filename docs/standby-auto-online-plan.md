# 更新计划：待机中心状态机、主从解耦与自动上线（v2）

## 1. 背景与要解决的问题

当前 `rebot-record` 按「双臂常连 + 上电即跟随」设计，在展台与车机现场存在四个明显痛点：

1. **必须先接主臂并进入遥操才能回放动作**：`setup_hardware()` 缺主臂或从臂即退出进程，默认 `follow` 模式才允许点播放；只想让从臂循环「跳舞」时无法脱离主臂运行。
2. **启动默认跟随存在误碰风险**：开机直接进入 `follow`，若主臂处于收纳姿态或被误碰，从臂会立刻跟着动作。
3. **USB 探测脆弱、双 CH340 易撞口**：仅在启动时探测一次，不支持热插拔；遇到两个同款 CH340（`1a86:7523`）时盲选第一个，容易连错串口导致整套服务瘫痪。
4. **缺少串口让权机制**：当宿主机需要临时运行语音视觉抓取或手眼标定等独占串口的外部程序时，没有标准的释放/收回接口。

### 边界约定
- 本仓库保持为通用机械臂控制面，**不内置**外部 Demo（如 `voice-rebot-arm`、手眼标定）的私有路径或 Docker Compose 编排逻辑，仅提供标准的串口让权（`released` 模式）与可选锁文件协调。

---

## 2. 目标状态机（以 `standby` 为默认中心）

```mermaid
stateDiagram-v2
    [*] --> offline: "启动(Web先就绪)"
    offline --> standby: "从臂上线并读真实角"
    standby --> offline: "从臂断开"

    standby --> transition: "播放 / 开遥操 / 录制 / 回零"
    transition --> playback: "目标=动作(仅需从臂)"
    transition --> follow: "目标=遥操(需双臂)"
    transition --> record: "目标=录制(需双臂)"
    transition --> standby: "目标=回零 或 取消"

    playback --> standby: "单次结束(自standby进) / 停止"
    playback --> return_to_follow: "单次结束(自follow进)"
    return_to_follow --> follow: "平滑追上主臂"

    follow --> record: "开始录制"
    record --> follow: "停止并保存"
    follow --> transition: "点播放动作"
    follow --> standby: "退出遥操 / 主臂断开"

    standby --> released: "让出硬件(回零失能+关串口)"
    released --> offline: "收回硬件(重启探测)"

    standby --> paused: "急停"
    follow --> paused: "急停 / 尖峰保护"
    record --> paused: "急停 / 尖峰保护"
    playback --> paused: "急停"
    transition --> paused: "急停"
    paused --> standby: "解除锁定 / 复位完成"
```

### 各模式定义与安全规则

| 模式 (`mode`) | 硬件前提 | 从臂状态 | 动作库可播 | 核心行为 |
|---|---|---|---|---|
| `offline` | 无 | 未连接 | 否（可浏览/编辑） | Web/WS 常驻在线，后台持续探测从臂 |
| `standby` | **仅需从臂** | 使能原地保持（或收工失能） | **是** | **默认就绪态**。忽略主臂输入；点播动作从真实电机角平滑起步 |
| `transition` | 按目标决定 | 30Hz S-curve 平滑插值 | 否（可取消） | 统一承载 4 类过渡：`to_action`(0.6s)、`to_follow`(1.5s)、`to_record`(1.5s)、`to_home`(2.0s) |
| `playback` | **仅需从臂** | 按帧插值驱动（单次/循环/串联） | 否（可停止） | 记录来源态：自 `standby` 进入的单次播放结束回 `standby`；自 `follow` 进入则走 `return_to_follow` |
| `follow` | 需主+从 | 主臂 → 从臂 30Hz 跟随 | 是 | 人工点「开启遥操」并经 1.5s 平滑对齐后进入，保留限速与尖峰保护 |
| `record` | 需主+从 | 同 `follow` + 采样入库 | 否 | 支持自 `standby` 或 `follow` 发起（自 `standby` 先平滑对齐再开录） |
| `return_to_follow` | 需主+从 | 2.0s 平滑追随主臂实时位姿 | 否 | 期间若主臂断开则安全退回 `standby` |
| `paused` | 从臂（如有） | 切断写指令原地锁住 | 否 | 急停或尖峰触发；解除锁定默认回 `standby` |
| `released` | 无 | 已慢速回零失能并关串口 | 否 | 暂停后台探测，让出串口给外部程序 |

### 首帧安全与收工卸力
- **杜绝首帧瞬移**：从臂上线初始化后立即 `refresh_motor_status` 读取 7 轴真实角度 `state_q` 写入 `last_output_joint_states`，保证首次点播动作必走 `transition` 平滑起步。
- **一键回零失能**：提供 `POST /api/arm/home-disable`，慢速回到全 0° 后读取 6 个臂关节实际位置，确认在回零容差（`0.08 rad`）内才逐轴 `disable()`，留在 `standby`（`slave_torque_enabled=false`）；不以夹爪限位偏移阻断整臂卸力。未确认到位时保持使能并进入 `paused`；下次点播或开遥操时自动重新使能并刷新 `state_q`。
- **急停锁定**：普通播放、遥操、录制、回零及硬件让权命令必须等待主动解除锁定。显式电机复位仍按原复位流程执行。

---

## 3. 自动上线模式（Auto-Online）与硬件探测

将同步阻塞的 `setup_hardware()` 改为控制器内常驻的后台探测循环（1.5s 间隔），FastAPI 与 WebSocket 启动即就绪：

1. **从臂探测（HDSC CDC / DM CAN）**：
   - 优先使用环境变量 `SLAVE_PORT`（支持 `/dev/rebot-slave`、`/dev/serial/by-path/...`）。
   - 自动扫描匹配 `manufacturer == "HDSC"` / `product.startswith("CDC")` / `2e88:4603`。
   - 打开后校验前 6 轴电机状态响应，确认通信有效后置 `slave_connected=true`。
2. **主臂探测（CH340 / FashionStar，防双 CH340 撞口）**：
   - 优先使用环境变量 `MASTER_PORT`（支持 `/dev/rebot-master`、`/dev/serial/by-path/...`）。
   - 自动枚举所有 `1a86:7523` 候选串口，排除从臂已占设备后，逐个做**只读舵机握手查询**（读 `id=0` 角度，超时 150ms，不解锁、不写参数）。第一个返回有效角度帧的串口才认作主臂。
   - 默认依次探测 1 Mbps 和 115200 波特率，连接时沿用探测成功的波特率。指定 `MASTER_BAUDRATE` 时只探测指定值。
3. **热插拔分级容错**：
   - 主臂热插：1.5s 内上线点亮遥操/录制按钮，不干扰正在执行的动作。
   - 主臂热拔：`standby`/`playback` 中零中断；`follow`/`record`/`return_to_follow` 中立刻停住并安全退回 `standby`。
   - 从臂热拔或检测到电机反馈丢失（空闲态主动轮询 `refresh_motor_status`，运动态校验 `control_Pos_Vel` 被动回报新鲜度以免阻塞控制周期）：切 `offline` 并清空运行任务；重新插回上电后自动回到 `standby`（不自动恢复被打断的运动）。急停锁定不因断开重连解除。
4. **可选的「上电自动巡展模式」**：
   - 持久化于 `recordings/settings.json`（可被 `REBOT_AUTO_PLAY_ACTION` 环境变量覆盖，默认关闭）。
   - 仅在服务冷启动后**首次** `offline → standby` 时倒计时（默认 3 秒，可取消）并自动进入 `loop` 播放；急停解除、中途掉线重连或从 `released` 收回时绝不触发。

---

## 4. 驱动层修复与 LeRobot 动作迁移

对照 `seeed_b601_dm_follower` 与 `rebot_arm_102_leader` 实机插件，7 轴 CAN ID 与方向系数完全一致：

| 轴 | `rebot-record` | LeRobot | CAN ID (tx/rx) | 主臂 ID | 方向系数 | 软限位 (deg) |
|---|---|---|---|---|---|---|
| 1 | `joint1` | `shoulder_pan` | `0x01 / 0x11` | `0` | `-1.0` | `[-145, 145]` |
| 2 | `joint2` | `shoulder_lift` | `0x02 / 0x12` | `1` | `-1.0` | `[-170, 0]` |
| 3 | `joint3` | `elbow_flex` | `0x03 / 0x13` | `2` | `+1.0` | `[-200, 0]` |
| 4 | `joint4` | `wrist_flex` | `0x04 / 0x14` | `3` | `+1.0` | `[-80, 90]` |
| 5 | `joint5` | `wrist_yaw` | `0x05 / 0x15` | `4` | `+1.0` | `[-90, 90]` |
| 6 | `joint6` | `wrist_roll` | `0x06 / 0x16` | `5` | `-1.0` | `[-90, 90]` |
| 7 | `gripper` | `gripper` | `0x07 / 0x17` | `6` | `-6.0` | `[-270, 0]` |

### 计划改动项
- **`backend/pipermate.py`**：
  - 将广播 `reset_multi_turn_angle(0xff)` 改为逐舵机 `0..6` 复位（修复 `0xff` 越界问题）。
  - 增加多圈角度解卷绕 `_round_to_valid_range`，避免断电/旋转后 ±360° 偏移卡死限位。
  - 对齐 `JOINT_ANGLE_LIMITS`，提供只读 `probe_master_port(port)` 供自动探测调用。
- **`scripts/import_lerobot_recordings.py`**：
  - 将 `demo-switcher` 录制的 Leader 原始角度 JSON 转换为 `rebot-record` 的 Follower 目标弧度动作（`rad = radians(clamp(raw_deg * direction, min_lim, max_lim))`），支持批量导入现有动作库。

---

## 5. API 与前端改动清单

### 后端接口
- `StateSnapshot` 新增：`slave_connected`、`master_connected`、`slave_port`、`master_port`、`slave_torque_enabled`、`active_queue_ids`、`active_queue_index`、`auto_play_countdown_s`、`hardware_status_hint`。
- 新增/扩展 REST 接口：
  - `POST /api/standby`：安全退出遥操或取消开机倒计时，回到 `standby`。
  - `POST /api/follow`：经 1.5s 平滑对齐进入遥操（无主臂返回 `409`）。
  - `POST /api/actions/play`：支持单动作与多动作串联队列 `{"action_ids": [...], "mode": "loop" | "once"}`（保留旧 `POST /api/actions/{id}/play`）。
  - `POST /api/arm/home-disable`：慢速回零并失能。
  - `POST /api/hardware/release` & `POST /api/hardware/claim`：串口让权与收回。
  - `GET / PATCH /api/settings`：管理开机自动巡展动作设置。

### 前端单页交互
- 顶部 `StatusBanner` 常驻 `从臂 ●` / `主臂 ●` 双硬件状态灯，无硬件时不黑屏。
- 默认 `standby` 主舞台直接呈现动作库（单次、循环、多选串联队列、设为上电自动播放）+ 顶部快捷控制条（`开启遥操`、`开始录制`、`回零失能`）；无主臂时仅置灰遥操与录制。
- 底部 `StatusFoot` 展示串口路径、安全开关与低频「让出硬件」入口。

---

## 6. 实施阶段与验收标准

- [x] **Phase 1 — 驱动与数据工具**：修复 `backend/pipermate.py`，完成 `scripts/import_lerobot_recordings.py` 并在 Mock 模式下校验导入动作的关节范围与连续性。
- [x] **Phase 2 — 后端状态机与自动上线**：重构 `backend/models.py`、`backend/config.py`、`backend/controller.py`、`backend/app.py`、`backend/storage.py`，扩展 `REBOT_MOCK` 支持独立开关主/从模拟，补齐核心状态机与驱动安全单测。
- [x] **Phase 3 — 前端交互升级**：更新 `types.ts`、`modeStyle.ts`、`api.ts`、`StatusBanner.tsx`、`StageMain.tsx`、`StatusFoot.tsx` 及样式，支持无主臂操作、双臂状态灯、多动作串联与开机自播配置。
- [ ] **Phase 4 — 部署与实机验收**：在目标主机（如 `mcv-j40`）完成真机灰度验收（仅从臂直跳、双 CH340 准确识别、遥操平滑切入、热拔主臂不断跳舞、一键回零失能、10 秒回滚演练）。

---

## 7. 后续演进预留（纳入路线图，暂不实施）

当未来需要将机械臂接入展台总控或语音交互时，基于本版本已就绪的标准接口按以下两条路线演进，**保持本仓库核心不被私有 Demo 耦合**：

1. **路线 A — 语音 / 展台总控触发动作库（推荐优先）**：
   - 由外部语音助手（如 Reachy Mini `Online-Voice-Assistant`）或展台总控直接调用本服务 REST API（`POST /api/actions/play`、`POST /api/actions/stop`、`POST /api/arm/home-disable`）触发预录动作表演，无需深度相机与手眼标定，不争抢串口。
2. **路线 B — 切换视觉闭环语音抓取（`voice_rebot_arm`）**：
   - 外部调度器先调用 `POST /api/hardware/release`（本服务自适应慢速回零失能、关闭串口并释放可选 `REBOT_MODE_LOCK_PATH` 文件锁），再拉起 `voice_rebot_arm` 容器执行腕部 RGB-D 相机 + YOLOE 开放词表抓取；结束后停止外部容器并调用 `POST /api/hardware/claim` 无缝收回控制权。
