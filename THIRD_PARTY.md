# 第三方组件与许可

本仓库原创代码（videodedupe.py、webui.py、build_fpk.py、fpk/ 生命周期脚本与配置、tests/）使用 MIT 许可证，见 `LICENSE`。

## 随包分发的二进制组件

- **FFmpeg / ffprobe**：GPL v3.0（GNU General Public License version 3）。构建时从 [johnvansickle.com/ffmpeg](https://johnvansickle.com/ffmpeg/) 下载 `ffmpeg-release-amd64-static.tar.xz` 静态构建，原样放入 `app/bin/ffmpeg` 与 `app/bin/ffprobe`，未修改源码。本项目仅以独立子进程方式调用，不链接其代码。GPL 全文见 `app/LICENSES/GPL-3.0.txt`；对应源码可从 <https://johnvansickle.com/ffmpeg/> 与 <https://ffmpeg.org/download.html> 获取。分发者自本版本发布之日起三年内，可按 <https://github.com/sumingwang233/fnos-video-dedupe/issues> 提出书面请求，获取该静态构建对应的完整源码或源码获取方式。
- **numpy 2.5.3**：BSD-3-Clause。构建时解包官方 manylinux wheel 到 `app/site-packages/`，用于 32×32 灰度帧的 DCT-II 变换（pHash）。许可证文本随 wheel 位于 `app/site-packages/numpy-*.dist-info/LICENSE.txt`。

## 随包分发的资源

- **Outfit 可变字体**（`fpk/app/fonts/outfit-latin-wght.woff2`、`outfit-latin-ext-wght.woff2`，SIL Open Font License 1.1，© 2021 The Outfit Project Authors）：Web UI 界面字体（拉丁字符集），经 [Strata](https://github.com/Niko1221/Strata) 仓库取自托管子集文件；完整许可文本见 `fpk/app/fonts/OFL.txt`。SIL OFL 允许随包分发与商用，不得单独出售字体本身。

## 算法参考（未复制代码）

- [Video Duplicate Finder v4.1.1](https://github.com/0x90d/videoduplicatefinder)（AGPL-3.0）：v0.1.0 曾以官方容器为扫描引擎；v0.2.0 起仅参考其帧位置（10/25/50/75/90%）与相似度阈值语义（96% ≈ pHash 平均汉明距离 ≤10），未复制任何源码。
- [MediaDedupe](https://github.com/parcival42/MediaDedupe)（MIT）、[vid-fp](https://github.com/Danielnara24/vid-fp)（Apache-2.0）：调研参考，未复制源码。

## 平台组件

- 飞牛 fnOS `python312` 官方运行时与应用框架（fnpack 1.2.3 打包）；Python Software Foundation License。
- 本地构建工具 fnpack 下载自 `static2.fnnas.com`（仅存 `.tools/`，不随包分发）。
