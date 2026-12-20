# yt-dlp Web

基于 FastAPI 与 `yt-dlp` 的轻量本机 Web 下载界面，支持批量任务提交、格式提取与点选、实时进度、倒置日志查看与失败任务一键重试，适合在宿主机直接运行（免 Docker 网络/DNS 转发配置）。

## 特性
- **免 Docker 宿主机运行**：自动探测本机 `node` 与 `ffmpeg`，在虚拟环境 `.venv` 中管理依赖与最新版 `yt-dlp`。
- **灵活 Cookie 认证**：支持 `YTDLP_COOKIES_FROM_BROWSER`（如 `chrome`）、请求参数传入，或使用 `config/cookies.txt` 临时副本隔离（避免原文件被回写修改）。
- **后台启停脚本**：提供 `./start.sh`（后台 `nohup` 启动、日志写入 `logs/server.log`、PID 记录 `logs/server.pid`）与 `./stop.sh`。
- **队列日志倒置显示**：最新日志固定置顶，轮询刷新时尽量保持当前阅读位置不跳动。
- **已完成日志折叠与比对链接**：任务进入 `completed` 状态后默认折叠日志（仍可展开查看），并展示下载地址/源链接与一键复制按钮，方便后续比对。
- **自定义下载目录**：顶部提供“自定义下载目录”按钮，支持设置任意绝对路径或 `~` 路径并持久化到 `config/settings.json`，也可一键恢复默认 `./downloads`。
- **高级选项折叠**：将 Format ID、保存子目录与代理地址收纳在“高级选项”折叠面板中。
- **失败任务一键重试**：下载失败的任务卡片会自动显示“重试”按钮，保留原参数重新入队执行。

## 快速开始

```bash
git clone <你的仓库地址>
cd yt-dlp-web
chmod +x start.sh stop.sh

# 可选：直接读取 Chrome 实时 Cookie 启动
YTDLP_COOKIES_FROM_BROWSER=chrome ./start.sh
```

启动后访问 `http://127.0.0.1:8080`；查看后台日志运行 `tail -f logs/server.log`；停止服务运行 `./stop.sh`。

## 安全与使用说明
- **仅建议本机使用**：默认绑定 `127.0.0.1`，不建议直接暴露在公网或无鉴权共享网络中。
- **任务队列说明**：当前任务状态保存在内存中，服务重启后队列与日志会清空。
- **合规声明**：本项目仅为 `yt-dlp` 命令行/库封装工具，请遵守目标平台服务条款及所在地区相关法律法规。
