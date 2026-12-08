# Android native dependencies

从固定的公开上游提交构建 ANGLE、Skia、HarfBuzz 和 ICU 79.1 的 Android PIC 静态库。四个组件使用同一份 [源码和工具链锁](sources.lock.json)。

| 架构 | Android ABI |
| --- | --- |
| ARM64 | arm64-v8a |
| ARM | armeabi-v7a |
| x86 | x86 |
| x86-64 | x86_64 |

本地链接验收基于 NDK 30.0.16248370 和 Android API 24。ANGLE 通过其锁定的 depot_tools 和 CIPD 获取构建工具。Skia 启用 Ganesh GLES、HarfBuzz 文本整形及 ICU Unicode 支持，构建时引用锁定的 HarfBuzz 和 Unicode ICU 头文件。最终链接从独立归档取用 HarfBuzz 和 ICU 79.1。

## 接入基线

固定 NDK 版本用于统一编译器和 libc++。接入项目选择最终共享库所用的 libc++ 配置。API 24 是原生最低兼容级别，应用的 compileSdk 和 targetSdk 独立设置。源码锁中的 Chromium 版本用于追溯上游来源。

## 构建和下载

在 Actions 中运行 **Build Android native dependencies** 并选择一个 ABI 或 **all**。每个组件在独立任务中从固定提交构建两遍，检查归档成员的 ELF 架构，并记录库和头文件哈希差异。

选择 **all** 后，四组联合链接验收通过时，流水线会自动将同一个 SDK ZIP 发布到对应版本的 [GitHub Release](https://github.com/yyg20101/android-native-deps/releases)。版本由源码锁中的 `sdk_version` 决定。同版本已发布的完整 SDK 会直接复用。发布新版本时，更新 `sdk_version` 并运行完整矩阵。

每次运行的 Artifacts 包含以下内容。

- **android-native-deps-sdk** 汇总四个 ABI。选择 **all** 且四组联合链接验收通过后生成。

- **android-native-deps-组件-ABI** 包含静态库、对应的公开头文件、许可证、源码和构建收据、SHA-256 清单及链接输入。
- **android-native-deps-audit-ABI** 包含四个组件的联合链接结果、链接命令和报告。报告检查 ELF 机器架构、动态依赖、导出符号、PT_LOAD 和 GNU_RELRO 对齐。64 位使用 16 KiB，32 位使用 4 KiB。验收在 Linux runner 上执行静态链接。
- **diagnosis-组件-ABI** 记录失败的构建命令和已经取得的依赖、配置证据。完整输出位于对应任务日志。

组件产物保留 30 天。依赖源码与编译目录在任务结束时清理。

组件包的 `build-evidence/pass-1/provenance.json` 将归档成员与实际编译输入、分发头文件、固定源码和许可文件关联。GN 递归目标与构建工具收据保存在同一目录。汇总 ZIP 的 `SHA256SUMS` 覆盖各组件与链接报告，`build-receipt.json` 记录构建提交和运行链接。Release 旁附交付收据，记录原始 Artifact ID 和 ZIP SHA-256。
