# 第三方组件与归属

- ESP-IDF / Espressif组件：按各组件目录中的LICENSE、NOTICE、idf_component.yml及源码头部声明使用。`managed_components`包含用于已验证公共固件的构建输入，原始清单为`firmware/s3/dependencies-manifest.json`。
- ESP-SR：`firmware/s3/managed_components/espressif__esp-sr/LICENSE`，含Espressif平台用途条件及预编译库。不能将其一概视作无平台限制的MIT代码。
- ESP-DSP、ESP-MQTT、ESP WebSocket Client、cJSON等：保留各组件原许可证，不更改版权声明。
- 小智音频相关代码：`firmware/s3/components/ff_audio_lab/XIAOZHI-LICENSE`及对应源码头部声明，原作者与贡献者归属保持。
- Security2 Python兼容代码：`application/third_party/esp-idf-security2/LICENSE`及`upstream-manifest.json`。
- pySerial离线wheel：`application/third_party/pyserial/LICENSE.txt`及`upstream-manifest.json`。
- Hermes Agent：外部原生代理项目，本仓库只包含接入/部署代码，不包含用户个人Hermes目录，也不将Hermes的模型、工具和记忆实现列为原创。项目主页：https://github.com/NousResearch/hermes-agent 。

上游文档生成产物、示例、测试与Git元数据未复制，构建所需源码、头文件、库和许可证保留。原清单包含完整上游文件集合，实际发布集合见本仓库`source-manifest.json`。

本项目原创部分尚未单独授予开源许可证。公开仓库用于展示和评审，不代表重新授权第三方代码。需要复用或商用时，请分别核对本项目授权和所用组件的许可条件。
