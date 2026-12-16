# 构建与验收

## 固件

前置：ESP-IDF **6.0.2**，包含esp32/esp32s3工具链；ASCII路径下克隆仓库。组件已按公共构建输入固定，不自动追上游最新版本。

在 ESP-IDF PowerShell 终端分别执行：

```powershell
cd firmware/s3
powershell -NoProfile -ExecutionPolicy Bypass -File .\build.ps1
```

再从仓库根目录执行：

```powershell
cd firmware/wroom
powershell -NoProfile -ExecutionPolicy Bypass -File .\build.ps1
```

两者预期均为 `Project build complete`。构建不刷写。新构建目录从空凭据sdkconfig.defaults生成，不包含个人身份和账号。ESP-SR等组件带预编译库，依赖ESP-IDF与目标架构。

已有音响不能以公开默认配置覆盖私人sdkconfig，更不能直接执行整片擦除或默认全片flash。需要升级设备时，应另外按对应硬件的应用分区、唤醒模型与身份保持流程操作。

## Python 离线测试

前置：Python 3.11、Windows 10/11；从仓库根目录执行，建议使用新的虚拟环境：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r application/gateway/requirements-daily.txt
$env:PYTHONPATH = (Resolve-Path application).Path
.\.venv\Scripts\python.exe -B -m unittest gateway.test_asr gateway.test_speech_queue
```

这组测试使用本地HTTP/WebSocket、模拟ASR服务及播放端口，没有云模型、付费请求或真实设备动作。仅代表所选模块，不声称全仓库全部测试通过。

仓库发布输入校验：

```powershell
.\.venv\Scripts\python.exe tools/verify-source.py
```

预期摘要与清单完全相符。Git配置变化不参与文件摘要；已修改源码时应先判断差异，不覆盖本地修改来强行通过。

## 实物验收（需设备与个人账号另行配置）

1. 设备正常供电、双板接线符合实际硬件，电脑与音响处于能联网的同一家庭网络，原安装版启动到就绪。
2. 播放蓝牙音乐，检查音频与低强度磁流体响应，最后明确关闭磁流体输出。
3. 唤醒后提一个新问题，听完再追问一次，随后静音；预期两段完整且安静结束。
4. 红外管理先只刷新，检查原记录保持；仅向确认可观察的目标发送一次新命令，核对动作。结果未知时不自动重发。
5. 测量延迟时，从最后一字结束到目标实物动作计时，记录网络、命令、固件/主机版本、样本数量；不要用后台含采音/释放的全轮总时长代替。

出现设备身份不匹配、配对拒绝、动作不明确或供电异常时停止实物测试，保留具体错误码。不要恢复出厂、删除data或循环重放旧命令。

## 验证边界

发布阶段执行情况见 [evidence/publication-checks.json](../evidence/publication-checks.json)。历史公共固件构建通过与发布后的新路径构建应分别记录；编译/软件桩成功不代表新电脑、任意网络或全部硬件能力验收通过。
