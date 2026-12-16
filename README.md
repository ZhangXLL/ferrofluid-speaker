# 磁流体互联音响 · Ferrofluid Speaker

基于 **ESP32-S3 + ESP32-WROOM-32D** 的双控制器交互音响：蓝牙音乐播放、低频音乐驱动磁流体、本地唤醒、Hermes 语音问答、红外家电控制及 Home Assistant 接入。

本仓库是截至 **2026-12-16** 整理的公开源码快照，包含两块板的实际固件工程和电脑端应用。硬件与软件验证记录来自2026年11月；本次发布没有重新刷机或开展性能测量。**本项目采用 ESP32 双板架构，不是 STM32 工程。**

## 系统架构

```mermaid
flowchart LR
    Phone[手机蓝牙音乐] -->|A2DP| WROOM[ESP32-WROOM-32D]
    WROOM -->|I2S| DAC[PCM5102A / 功放 / 扬声器]
    WROOM -->|音乐 PCM / I2S| S3[ESP32-S3 N16R8]
    Mic[INMP441 麦克风] -->|独立 I2S| S3
    S3 -->|PWM / MOSFET| Coil[电磁铁 / 磁流体]
    S3 <-->|控制 / UART| WROOM
    S3 -->|TTS PCM / SPI| WROOM
    WROOM <-->|收发 / 学习| IR[红外模块]
    S3 <-->|Wi-Fi / HTTPS / MQTT| PC[Windows Python 网关]
    PC <-->|原生会话 / 工具 / 记忆| Hermes[用户自己的 Hermes]
    PC <-->|云端 ASR| ASR[讯飞识别]
    S3 <-->|在线合成| TTS[讯飞 TTS]
    PC <-->|HTTP / MQTT| HA[Home Assistant]
```

S3 负责收音、本地唤醒、网络认证、音乐分析和磁流体控制；WROOM 负责 Classic Bluetooth A2DP、I2S 输出、红外和语音播放。普通问答由电脑上的原生 Hermes 处理，保留它的模型、工具、人格和记忆；精确本地指令绕过模型，但仍使用云端 ASR。

## 实现内容

- **音频与固件：** ESP-IDF/FreeRTOS、A2DP、I2S、SPI 音频传输、UART 双板协作、PCM 缓冲及播放完成回执。
- **音乐可视交互：** 低频分析驱动电磁铁脉冲，支持音乐、临时试听和关闭等控制路径。
- **语音：** ESP-SR 本地唤醒、录音期间重叠上传 ASR、下一段提前合成及整回答连续播放。
- **设备控制：** 16 条持久红外按键库、5秒学习窗口、增删改查、稳定 ID/revision/CRC 校验和防重复执行。
- **联网与权限：** Security2 配对、设备证书/mTLS、MQTT 鉴权、租约与播放代次校验、结果未知时不自动补发动作。
- **Windows 交付：** 安装向导、后台运行、登录自启、无线配网、已有音响换电脑的加密迁移、升级/回退和依赖修复。
- **HA 接入：** HTTP 配置与 MQTT 红外按钮同步；用户自己的 Hermes 工具和授权仍由 Hermes 管理。

## 可引用的数据

| 数据 | 已有证据 | 边界 |
|---|---|---|
| 本地语音控制约 **22秒 → 12秒**，按近似值折算缩短约 **45%** | 用户从最后一字到台灯动作的手动计时反馈，2026-11-05 | 单设备、不同轮次的近似对比；不是均值、P95或小于10秒保证 |
| 红外按键容量 **4 → 16条，4倍** | 实际设备只读确认容量16；真实C实现通过第5/16条、重启、损坏及写入边界夹具 | 每条为一个兼容单帧按键；不是16台设备；实机填满16条未验 |
| 一次约 **44.939秒、4段** 长回答完整播放 | 双板日志记录4/4段完成、1433110字节PCM，用户确认听到末句且随后安静，2026-11-21 | 单次实物验收；没有外部仪器测量段间静音，不等于首答延迟 |
| 精确本地命令 **0次模型请求、0次TTS** | 两条真实设备命令记录均为单次红外发送 | ASR仍使用云端；不能写成完全离线语音 |
| 语音采集格式 **16kHz / 16bit / 单声道** | ASR输入协议与源码校验 | 格式参数，不是音质改善测量 |

测量口径、脱敏摘录和原证据文件 SHA256 见 [docs/metrics.md](docs/metrics.md) 与 [evidence/metrics.json](evidence/metrics.json)。**没有底噪改善 dB、SNR/THD+N、PIE 测量精度、唤醒准确率或量产稳定性的可用实测数字，不作此类声明。**

## 仓库结构

```text
application/          Windows网关、Hermes适配、GUI、部署代码及选定离线测试
firmware/s3/          S3公共固件、空凭据默认配置、固定组件依赖
firmware/wroom/       WROOM公共固件、蓝牙/播放/红外及C测试
distribution/         Windows打包、升级和依赖修复工具源码
docs/                 构建、验证、量化口径与验收
evidence/             脱敏的历史验证数据
snapshot.json         来源版本和验证边界
source-manifest.json  发布文件SHA256清单
```

电脑端对应应用 `bb53720c…`，S3 公共版本 `0.16.61-public-wireless`，WROOM 公共版本 `0.13.6-answer-stream`。所包含依赖保留原许可证；上游构建所需源码/库已固定，省略上游示例、文档构建产物、测试与Git元数据。`dependencies-manifest.json`是原完整依赖清单，实际发布子集以`source-manifest.json`为准。

## 阅读与验证

1. 阅读 [docs/build-and-verify.md](docs/build-and-verify.md)，在 ESP-IDF 6.0.2 环境分别构建两块板。
2. 运行文档中的选定 Python 离线测试和发布文件校验。测试不需要音响或模型账号。
3. 实物验收应单独核对蓝牙/磁流体、唤醒问答、静音结束、一次新红外动作与HA，不将编译通过当作全部通过。

本仓库不包含个人模型账号、Hermes个人数据、Wi-Fi密码、QQ/微信凭据、设备证书私钥、配对数据库、NVS备份、真实红外码库或旧Git历史。Hermes本体是外部项目，并非本仓库原创实现。运行产品需要用户自己的服务账号和配置；此源码快照不是免配置可执行安装包。演示视频由项目作者另行提供。

## 许可与归属

第三方组件沿用各自许可证，见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。本次公开不改变第三方授权，也不额外授予本项目原创部分的开源许可证；原创部分暂保留著作权，供项目展示、源码阅读与技术评审。
