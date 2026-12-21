from datetime import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any, Dict, List
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import yt_dlp

app = FastAPI(title="yt-dlp Web Service (Native)")

# 以当前项目根目录为默认基准（app/main.py -> 项目根目录）
APP_DIR = Path(__file__).resolve().parent
BASE_DIR = Path(os.getenv("YTDLP_BASE_DIR", APP_DIR.parent)).resolve()
STATIC_DIR = Path(os.getenv("YTDLP_STATIC_DIR", APP_DIR / "static")).resolve()
CONFIG_DIR = Path(os.getenv("YTDLP_CONFIG_DIR", BASE_DIR / "config")).resolve()
COOKIES_PATH = CONFIG_DIR / "cookies.txt"
LOCAL_SOLVER_PATH = CONFIG_DIR / "yt.solver.lib.min.js"
DEFAULT_DOWNLOAD_DIR = Path(
    os.getenv("DOWNLOAD_DIR") or os.getenv("YTDLP_DOWNLOAD_DIR") or (BASE_DIR / "downloads")
).resolve()
SETTINGS_PATH = CONFIG_DIR / "settings.json"
SETTINGS_LOCK = Lock()


class DownloadStopped(Exception):
    """用于主动停止正在执行的 yt-dlp 下载任务。"""


def _load_settings() -> Dict[str, Any]:
    if SETTINGS_PATH.is_file():
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _save_settings(data: Dict[str, Any]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _get_custom_download_dir() -> Path | None:
    with SETTINGS_LOCK:
        raw = str(_load_settings().get("download_dir") or "").strip()
    if not raw:
        return None
    expanded = Path(os.path.expanduser(raw))
    if not expanded.is_absolute():
        expanded = (BASE_DIR / expanded).resolve()
    else:
        expanded = expanded.resolve()
    return expanded


def get_download_dir() -> Path:
    custom = _get_custom_download_dir()
    return custom if custom is not None else DEFAULT_DOWNLOAD_DIR


DOWNLOAD_DIR = DEFAULT_DOWNLOAD_DIR

TASKS: Dict[str, Dict[str, Any]] = {}
TASK_CONTROLS: Dict[str, Dict[str, Event]] = {}
TASKS_LOCK = Lock()


def _create_task_control(task_id: str) -> Dict[str, Event]:
    ctrl = {
        "pause": Event(),   # set() 表示暂停中
        "cancel": Event(),  # set() 表示已请求停止
    }
    with TASKS_LOCK:
        TASK_CONTROLS[task_id] = ctrl
    return ctrl


def _get_task_control(task_id: str) -> Dict[str, Event] | None:
    with TASKS_LOCK:
        return TASK_CONTROLS.get(task_id)


def _check_control(task_id: str, ctrl: Dict[str, Event]) -> None:
    """在下载钩子/关键节点检查停止与暂停信号。"""
    if ctrl["cancel"].is_set():
        raise DownloadStopped("任务已被用户停止")

    if ctrl["pause"].is_set():
        _set_task(task_id, status="paused")
        _append_log(task_id, "任务已暂停，等待继续...")
        while ctrl["pause"].is_set():
            if ctrl["cancel"].is_set():
                raise DownloadStopped("任务在暂停期间被用户停止")
            time.sleep(0.2)
        _set_task(task_id, status="running")
        _append_log(task_id, "任务已继续下载...")


class ExtractRequest(BaseModel):
    url: str | None = None
    urls: str | None = None
    video_url: str | None = None
    cookies_text: str | None = None
    cookies_from_browser: str | None = None

    def resolve_first_url(self) -> str:
        raw = self.url or self.video_url or self.urls or ""
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    return item.strip()
        elif isinstance(raw, str):
            for line in re.split(r"[\r\n]+", raw):
                line = line.strip()
                if line:
                    return line
        raise HTTPException(status_code=422, detail="缺少视频链接 url/urls")


class DownloadRequest(BaseModel):
    urls: str | List[str] | None = None
    url: str | None = None
    video_url: str | None = None
    link: str | None = None
    format_id: str | None = None
    format: str | None = None
    quality: str | None = None
    container: str | None = None
    sub_dir: str | None = None
    subtitles: bool = False
    embed_metadata: bool = False
    embed_thumbnail: bool = False
    playlist: bool = False
    download_dir: str | None = None
    proxy: str | None = None
    sub_langs: str | None = None
    rate_limit: str | None = None
    cookies_text: str | None = None
    cookies_from_browser: str | None = None

    def resolve_urls(self) -> List[str]:
        candidates: List[str] = []
        raw_multi = self.urls
        if isinstance(raw_multi, list):
            for item in raw_multi:
                if isinstance(item, str) and item.strip():
                    candidates.append(item.strip())
        elif isinstance(raw_multi, str) and raw_multi.strip():
            for line in re.split(r"[\r\n]+", raw_multi):
                cleaned = line.strip()
                if cleaned:
                    candidates.append(cleaned)

        if not candidates:
            for single in (self.url, self.video_url, self.link):
                if isinstance(single, str) and single.strip():
                    candidates.append(single.strip())
                    break

        if not candidates:
            raise HTTPException(status_code=422, detail="缺少视频链接 urls")
        return candidates


def _detect_node_path() -> str | None:
    """自动探测本机可用的 node 可执行文件路径。"""
    env_node = (os.getenv("NODE_BIN") or os.getenv("YTDLP_NODE_PATH") or "").strip()
    if env_node and Path(env_node).is_file():
        return env_node

    found = shutil.which("node")
    if found:
        return found

    for candidate in (
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
        str(Path.home() / ".nvm/current/bin/node"),
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def _detect_ffmpeg_location() -> str | None:
    """自动探测本机 ffmpeg 路径（若存在则显式传入，便于音视频合并与后处理）。"""
    env_ffmpeg = (os.getenv("FFMPEG_LOCATION") or "").strip()
    if env_ffmpeg and Path(env_ffmpeg).exists():
        return env_ffmpeg

    found = shutil.which("ffmpeg")
    if found:
        return found

    for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if Path(candidate).is_file():
            return candidate
    return None


def _parse_cookies_from_browser(raw: str | None) -> tuple[str, ...] | None:
    """解析 cookies_from_browser 参数（例如 'chrome' 或 'chrome:Default'），返回 yt-dlp 需要的元组。"""
    val = (raw or os.getenv("YTDLP_COOKIES_FROM_BROWSER") or "").strip()
    if not val:
        return None
    if ":" in val:
        browser, profile = val.split(":", 1)
        browser = browser.strip()
        profile = profile.strip()
        if browser and profile:
            return (browser, profile)
    return (val,)


def _resolve_cookie_auth(
    cookies_text: str | None = None,
    cookies_from_browser: str | None = None,
) -> tuple[str | None, Path | None, tuple[str, ...] | None, str]:
    """
    解析 Cookie 认证方式：
    1. 优先支持显式指定的 cookies_from_browser 或环境变量 YTDLP_COOKIES_FROM_BROWSER
    2. 其次使用页面提交的 cookies_text（写入临时副本）
    3. 其次使用 config/cookies.txt（复制为临时副本，防止原文件被改写）
    """
    browser_tuple = _parse_cookies_from_browser(cookies_from_browser)
    if browser_tuple:
        return None, None, browser_tuple, f"已启用浏览器实时 Cookie: {':'.join(browser_tuple)}"

    if isinstance(cookies_text, str) and cookies_text.strip():
        tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".txt", delete=False)
        try:
            tmp.write(cookies_text.strip() + "\n")
            tmp.flush()
            return tmp.name, Path(tmp.name), None, "已使用页面表单提交的 cookies_text（临时副本）"
        finally:
            tmp.close()

    if COOKIES_PATH.is_file() and COOKIES_PATH.stat().st_size > 0:
        tmp = tempfile.NamedTemporaryFile(mode="wb", suffix=".txt", delete=False)
        tmp_path = Path(tmp.name)
        tmp.close()
        shutil.copyfile(COOKIES_PATH, tmp_path)
        return str(tmp_path), tmp_path, None, f"已加载 Cookie 文件（副本隔离，原文件不被改写）: {COOKIES_PATH}"

    return None, None, None, "警告: 未检测到有效 cookies.txt / cookies_text / cookies_from_browser，可能触发 bot 验证"


def _inspect_local_solver() -> tuple[bool, str]:
    """检查本地 yt.solver.lib.min.js 文件状态。"""
    if LOCAL_SOLVER_PATH.is_file():
        size = LOCAL_SOLVER_PATH.stat().st_size
        if size > 0:
            return True, f"已检测到本地求解器文件: {LOCAL_SOLVER_PATH} ({size} bytes)"
        return False, f"警告: 本地求解器文件为空: {LOCAL_SOLVER_PATH}"
    return False, f"提示: 未找到本地求解器文件 {LOCAL_SOLVER_PATH}"


def _ensure_cached_lib_solver(ydl_opts: Dict[str, Any]) -> str:
    """将本地 yt.solver.lib.min.js 写入 yt-dlp 缓存（challenge-solver/lib），供 EJS 优先加载。"""
    ok, inspect_msg = _inspect_local_solver()
    if not ok:
        return inspect_msg

    try:
        from yt_dlp.cache import Cache
        from yt_dlp.extractor.youtube.jsc._builtin import vendor

        code = LOCAL_SOLVER_PATH.read_text(encoding="utf-8")
        probe_opts: Dict[str, Any] = {"quiet": True}
        if ydl_opts.get("cachedir") is not None:
            probe_opts["cachedir"] = ydl_opts["cachedir"]
        probe_ydl = yt_dlp.YoutubeDL(probe_opts)
        cache = Cache(probe_ydl)
        cache.store(
            "challenge-solver",
            "lib",
            {
                "version": vendor.VERSION,
                "variant": "minified",
                "code": code,
            },
        )
        return f"已同步本地求解器到缓存 (challenge-solver/lib, v{vendor.VERSION}): {LOCAL_SOLVER_PATH}"
    except Exception as exc:
        return f"提示: 跳过本地求解器缓存同步（{exc}），将交由 yt-dlp 默认机制处理"


def _parse_rate_limit(rate_limit: str | None) -> int | float | str | None:
    if not isinstance(rate_limit, str):
        return None
    raw = rate_limit.strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    return raw


def _build_format_selector(req_data: Dict[str, Any]) -> str:
    for explicit in (req_data.get("format_id"), req_data.get("format")):
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()

    quality = (req_data.get("quality") or "").strip().lower()
    if not quality or quality in {"best", "default", "auto"}:
        return "bv*+ba/b"
    if quality in {"audio", "bestaudio"}:
        return "ba/b"
    m = re.search(r"(\d{3,4})p?", quality)
    if m:
        height = m.group(1)
        return f"bv*[height<={height}]+ba/b[height<={height}]/bv*+ba/b"
    return quality


def _resolve_target_dir(sub_dir: str | None, custom_download_dir: str | None = None) -> Path:
    if isinstance(custom_download_dir, str) and custom_download_dir.strip():
        expanded = Path(os.path.expanduser(custom_download_dir.strip()))
        base = expanded.resolve() if expanded.is_absolute() else (BASE_DIR / expanded).resolve()
    else:
        base = get_download_dir().resolve()

    if isinstance(sub_dir, str) and sub_dir.strip():
        sub_expanded = Path(os.path.expanduser(sub_dir.strip()))
        if sub_expanded.is_absolute():
            return sub_expanded.resolve()
        candidate = (base / sub_dir.strip().lstrip("/")).resolve()
        if base == candidate or base in candidate.parents:
            return candidate
    return base


def _resolve_final_filepath(info: Dict[str, Any], fallback_filename: str, container: str) -> str:
    """尽量解析合并/后处理后的真实输出文件路径。"""
    candidates: List[Path] = []
    req_dls = info.get("requested_downloads")
    if isinstance(req_dls, list):
        for item in req_dls:
            if isinstance(item, dict) and item.get("filepath"):
                candidates.append(Path(str(item["filepath"])))

    base_path = Path(fallback_filename)
    if container in {"mp4", "mkv", "webm", "mp3", "m4a", "flac", "wav"}:
        candidates.append(base_path.with_suffix(f".{container}"))
    candidates.append(base_path)

    for c in candidates:
        if c.is_file():
            return str(c.resolve())

    parent = base_path.parent
    stem = base_path.stem
    if parent.is_dir():
        matches = sorted(
            [p for p in parent.glob(f"{glob_escape(stem)}.*") if p.is_file() and not p.name.endswith(".part")],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if matches:
            return str(matches[0].resolve())

    return str(candidates[0].resolve()) if candidates else fallback_filename


def glob_escape(s: str) -> str:
    return re.sub(r"([*?[])", r"[\1]", s)


def build_ydl_opts(extra_opts: Dict[str, Any] | None = None) -> Dict[str, Any]:
    disable_remote_ejs = os.getenv("DISABLE_REMOTE_EJS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    opts: Dict[str, Any] = {
        "force_ipv4": True,
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 5,
        "quiet": True,
        "no_warnings": False,
    }

    node_exe = _detect_node_path()
    if node_exe:
        opts["js_runtimes"] = {
            "node": {
                "exe": node_exe,
            }
        }

    ffmpeg_loc = _detect_ffmpeg_location()
    if ffmpeg_loc:
        opts["ffmpeg_location"] = ffmpeg_loc

    if not disable_remote_ejs:
        opts["remote_components"] = ["ejs:github"]

    if extra_opts:
        opts.update(extra_opts)
    return opts


def _append_log(task_id: str, line: str) -> None:
    text = line.strip()
    if not text:
        return
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if task is not None:
            logs: List[str] = task.setdefault("logs", [])
            if not logs or logs[-1] != text:
                logs.append(text)
                if len(logs) > 200:
                    del logs[: len(logs) - 200]


def _set_task(task_id: str, **updates: Any) -> None:
    with TASKS_LOCK:
        if task_id in TASKS:
            TASKS[task_id].update(updates)


def _public_task(task: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in task.items() if not k.startswith("_")}


class _TaskLogger:
    def __init__(self, task_id: str) -> None:
        self.task_id = task_id

    def debug(self, msg: str) -> None:
        if msg and not msg.startswith("[debug] "):
            _append_log(self.task_id, msg)

    def warning(self, msg: str) -> None:
        if msg:
            _append_log(self.task_id, f"WARNING: {msg}")

    def error(self, msg: str) -> None:
        if msg:
            _append_log(self.task_id, f"ERROR: {msg}")


def _run_download_task(task_id: str, req_data: Dict[str, Any]) -> None:
    ctrl = _get_task_control(task_id) or _create_task_control(task_id)
    url: str = req_data["url"]

    try:
        _check_control(task_id, ctrl)
        _set_task(task_id, status="running", progress="0%")
        _append_log(task_id, "开始处理下载任务...")

        target_dir = _resolve_target_dir(req_data.get("sub_dir"), req_data.get("download_dir"))
        target_dir.mkdir(parents=True, exist_ok=True)
        _set_task(task_id, output_dir=str(target_dir))

        cookiefile, temp_cookie_path, browser_tuple, cookie_status = _resolve_cookie_auth(
            cookies_text=req_data.get("cookies_text"),
            cookies_from_browser=req_data.get("cookies_from_browser"),
        )
        _append_log(task_id, cookie_status)
    except DownloadStopped as exc:
        _append_log(task_id, str(exc))
        _set_task(task_id, status="stopped", error=None)
        return

    postprocessors: List[Dict[str, Any]] = []
    last_logged_bucket = -1

    def _progress_hook(d: Dict[str, Any]) -> None:
        nonlocal last_logged_bucket
        _check_control(task_id, ctrl)

        if d.get("status") == "downloading":
            pct = (d.get("_percent_str") or "").strip()
            speed = (d.get("_speed_str") or "").strip()
            eta = (d.get("_eta_str") or "").strip()
            if pct:
                _set_task(task_id, progress=pct)
            try:
                val = float(pct.replace("%", ""))
                bucket = int(val // 10)
            except ValueError:
                bucket = -1
            if bucket != last_logged_bucket and pct:
                last_logged_bucket = bucket
                detail = " ".join(part for part in (pct, speed, f"ETA {eta}" if eta else "") if part)
                _append_log(task_id, f"下载进度: {detail}")
        elif d.get("status") == "finished":
            _set_task(task_id, progress="100%")
            _append_log(task_id, "单段下载完成，正在后处理...")

    extra: Dict[str, Any] = {
        "outtmpl": str(target_dir / "%(title)s [%(id)s].%(ext)s"),
        "format": _build_format_selector(req_data),
        "noplaylist": not bool(req_data.get("playlist")),
        "progress_hooks": [_progress_hook],
        "logger": _TaskLogger(task_id),
    }

    container = (req_data.get("container") or "").strip().lower()
    if container in {"mp4", "mkv", "webm", "mp3", "m4a", "flac", "wav"}:
        extra["merge_output_format"] = container

    if req_data.get("subtitles"):
        extra["writesubtitles"] = True
        extra["writeautomaticsub"] = True

    sub_langs = (req_data.get("sub_langs") or "").strip()
    if sub_langs:
        langs = [item.strip() for item in sub_langs.split(",") if item.strip()]
        if langs:
            extra["writesubtitles"] = True
            extra["subtitleslangs"] = langs

    if req_data.get("embed_metadata"):
        postprocessors.append({"key": "FFmpegMetadata"})

    if req_data.get("embed_thumbnail"):
        extra["writethumbnail"] = True
        postprocessors.append({"key": "EmbedThumbnail"})

    if postprocessors:
        extra["postprocessors"] = postprocessors

    if browser_tuple:
        extra["cookiesfrombrowser"] = browser_tuple
    elif cookiefile:
        extra["cookiefile"] = cookiefile

    proxy = (req_data.get("proxy") or "").strip()
    if proxy:
        extra["proxy"] = proxy

    parsed_limit = _parse_rate_limit(req_data.get("rate_limit"))
    if parsed_limit is not None:
        extra["ratelimit"] = parsed_limit

    ydl_opts = build_ydl_opts(extra)
    solver_msg = _ensure_cached_lib_solver(ydl_opts)
    _append_log(task_id, solver_msg)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            _check_control(task_id, ctrl)
            filename = ydl.prepare_filename(info)
        final_path = _resolve_final_filepath(info if isinstance(info, dict) else {}, filename, container)
        _append_log(task_id, f"下载完成: {final_path}")
        _set_task(
            task_id,
            status="completed",
            progress="100%",
            title=info.get("title") if isinstance(info, dict) else None,
            filepath=final_path,
        )
    except DownloadStopped as exc:
        _append_log(task_id, str(exc))
        _set_task(task_id, status="stopped", error=None)
    except Exception as exc:
        _append_log(task_id, f"任务失败: {exc}")
        _set_task(task_id, status="failed", error=str(exc))
    finally:
        if temp_cookie_path is not None:
            try:
                temp_cookie_path.unlink(missing_ok=True)
            except OSError:
                pass


@app.get("/")
def serve_index():
    index_file = STATIC_DIR / "index.html"
    if index_file.is_file():
        return FileResponse(index_file)
    return {"status": "ok", "message": "yt-dlp-web is running natively"}


@app.get("/api/info")
def get_info() -> Dict[str, Any]:
    solver_ok, _ = _inspect_local_solver()
    browser_tuple = _parse_cookies_from_browser(None)
    return {
        "status": "ok",
        "mode": "native",
        "base_dir": str(BASE_DIR),
        "download_dir": str(get_download_dir()),
        "default_download_dir": str(DEFAULT_DOWNLOAD_DIR),
        "custom_download_dir": str(_get_custom_download_dir()) if _get_custom_download_dir() else None,
        "config_dir": str(CONFIG_DIR),
        "node_path": _detect_node_path(),
        "ffmpeg_path": _detect_ffmpeg_location(),
        "yt_dlp_version": getattr(yt_dlp.version, "__version__", "unknown"),
        "cookies_from_browser": ":".join(browser_tuple) if browser_tuple else None,
        "cookies_configured": COOKIES_PATH.is_file() and COOKIES_PATH.stat().st_size > 0,
        "local_solver_configured": solver_ok,
    }


@app.post("/api/formats")
def list_formats(req: ExtractRequest) -> Dict[str, Any]:
    url = req.resolve_first_url()
    cookiefile, temp_cookie_path, browser_tuple, _ = _resolve_cookie_auth(
        cookies_text=req.cookies_text,
        cookies_from_browser=req.cookies_from_browser,
    )
    extra: Dict[str, Any] = {"skip_download": True}
    if browser_tuple:
        extra["cookiesfrombrowser"] = browser_tuple
    elif cookiefile:
        extra["cookiefile"] = cookiefile

    ydl_opts = build_ydl_opts(extra)
    _ensure_cached_lib_solver(ydl_opts)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"提取格式失败: {exc}") from exc
    finally:
        if temp_cookie_path is not None:
            try:
                temp_cookie_path.unlink(missing_ok=True)
            except OSError:
                pass

    raw_formats: List[Dict[str, Any]] = info.get("formats") or []
    formats = [
        {
            "format_id": f.get("format_id"),
            "ext": f.get("ext"),
            "resolution": f.get("resolution"),
            "fps": f.get("fps"),
            "vcodec": f.get("vcodec"),
            "acodec": f.get("acodec"),
            "filesize": f.get("filesize") or f.get("filesize_approx"),
        }
        for f in raw_formats
        if f.get("format_id")
    ]
    return {
        "id": info.get("id"),
        "title": info.get("title"),
        "formats": formats,
    }


@app.post("/api/downloads")
@app.post("/api/download")
def create_download(req: DownloadRequest) -> Dict[str, Any]:
    urls = req.resolve_urls()
    created_tasks: List[Dict[str, Any]] = []
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    quality_label = (req.quality or req.format_id or req.format or "best").strip() or "best"

    for single_url in urls:
        task_id = uuid4().hex[:8]
        target_dir_str = str(_resolve_target_dir(req.sub_dir, req.download_dir))
        req_data = {
            "url": single_url,
            "format_id": req.format_id,
            "format": req.format,
            "quality": req.quality,
            "container": req.container,
            "download_dir": req.download_dir,
            "sub_dir": req.sub_dir,
            "subtitles": req.subtitles,
            "embed_metadata": req.embed_metadata,
            "embed_thumbnail": req.embed_thumbnail,
            "playlist": req.playlist,
            "proxy": req.proxy,
            "sub_langs": req.sub_langs,
            "rate_limit": req.rate_limit,
            "cookies_text": req.cookies_text,
            "cookies_from_browser": req.cookies_from_browser,
        }
        task = {
            "id": task_id,
            "url": single_url,
            "quality": quality_label,
            "container": req.container,
            "output_dir": target_dir_str,
            "created_at": now_str,
            "status": "queued",
            "progress": "0%",
            "title": None,
            "filepath": None,
            "error": None,
            "logs": ["已加入队列，等待开始下载..."],
            "_req_data": dict(req_data),
        }
        with TASKS_LOCK:
            TASKS[task_id] = task
        _create_task_control(task_id)
        created_tasks.append(task)

        worker = Thread(target=_run_download_task, args=(task_id, req_data), daemon=True)
        worker.start()

    public_tasks = [_public_task(t) for t in created_tasks]
    first = public_tasks[0]
    return {"task": first, "tasks": public_tasks, **first}


@app.post("/api/tasks/{task_id}/pause")
def pause_task(task_id: str) -> Dict[str, Any]:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task.get("status") not in {"queued", "running"}:
            raise HTTPException(status_code=400, detail="仅排队中或下载中的任务支持暂停")
        ctrl = TASK_CONTROLS.get(task_id)
        if ctrl is None:
            ctrl = {"pause": Event(), "cancel": Event()}
            TASK_CONTROLS[task_id] = ctrl
        ctrl["pause"].set()
        task["status"] = "paused"
        logs: List[str] = task.setdefault("logs", [])
        logs.append("已发送暂停指令...")
        public = _public_task(task)
    return {"task": public, **public}


@app.post("/api/tasks/{task_id}/resume")
def resume_task(task_id: str) -> Dict[str, Any]:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task.get("status") != "paused":
            raise HTTPException(status_code=400, detail="仅暂停中的任务支持继续")
        ctrl = TASK_CONTROLS.get(task_id)
        if ctrl is not None:
            ctrl["pause"].clear()
        task["status"] = "running"
        logs: List[str] = task.setdefault("logs", [])
        logs.append("已发送继续指令...")
        public = _public_task(task)
    return {"task": public, **public}


@app.post("/api/tasks/{task_id}/stop")
def stop_task(task_id: str) -> Dict[str, Any]:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task.get("status") not in {"queued", "running", "paused"}:
            raise HTTPException(status_code=400, detail="仅未完成的任务支持停止")
        ctrl = TASK_CONTROLS.get(task_id)
        if ctrl is None:
            ctrl = {"pause": Event(), "cancel": Event()}
            TASK_CONTROLS[task_id] = ctrl
        ctrl["cancel"].set()
        ctrl["pause"].clear()
        task["status"] = "stopped"
        logs: List[str] = task.setdefault("logs", [])
        logs.append("已发送停止指令，正在中断下载...")
        public = _public_task(task)
    return {"task": public, **public}


@app.post("/api/tasks/{task_id}/retry")
def retry_task(task_id: str) -> Dict[str, Any]:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task.get("status") not in {"failed", "stopped"}:
            raise HTTPException(status_code=400, detail="仅失败或已停止的任务支持重试")
        req_data = dict(task.get("_req_data") or {})
        if not req_data.get("url"):
            req_data["url"] = task["url"]
        task["status"] = "queued"
        task["progress"] = "0%"
        task["error"] = None
        task["filepath"] = None
        logs: List[str] = task.setdefault("logs", [])
        logs.append("--- 用户手动触发重试，已重新加入队列 ---")
        if len(logs) > 200:
            del logs[: len(logs) - 200]
        public = _public_task(task)

    _create_task_control(task_id)
    worker = Thread(target=_run_download_task, args=(task_id, req_data), daemon=True)
    worker.start()
    return {"task": public, **public}


@app.post("/api/tasks/{task_id}/open-location")
def open_task_location(task_id: str) -> Dict[str, Any]:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        filepath_raw = task.get("filepath")
        output_dir_raw = task.get("output_dir")

    file_path = Path(filepath_raw).resolve() if filepath_raw else None
    dir_path = Path(output_dir_raw).resolve() if output_dir_raw else get_download_dir()

    reveal_file = bool(file_path and file_path.exists())
    target_dir = file_path.parent if reveal_file else dir_path
    if not target_dir.exists():
        raise HTTPException(status_code=404, detail=f"目录不存在: {target_dir}")

    try:
        if sys.platform == "darwin":
            if reveal_file and file_path is not None:
                subprocess.Popen(["open", "-R", str(file_path)])
                mode = "revealed"
            else:
                subprocess.Popen(["open", str(target_dir)])
                mode = "opened_dir"
        elif os.name == "nt":
            if reveal_file and file_path is not None:
                subprocess.Popen(["explorer", "/select,", str(file_path)])
                mode = "revealed"
            else:
                subprocess.Popen(["explorer", str(target_dir)])
                mode = "opened_dir"
        else:
            subprocess.Popen(["xdg-open", str(target_dir)])
            mode = "opened_dir"
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"打开目录失败: {exc}") from exc

    return {
        "status": "ok",
        "mode": mode,
        "filepath": str(file_path) if reveal_file and file_path else None,
        "output_dir": str(target_dir),
    }


class SettingsUpdateRequest(BaseModel):
    download_dir: str | None = None


@app.get("/api/settings")
def get_settings() -> Dict[str, Any]:
    custom = _get_custom_download_dir()
    return {
        "download_dir": str(get_download_dir()),
        "default_download_dir": str(DEFAULT_DOWNLOAD_DIR),
        "custom_download_dir": str(custom) if custom else None,
        "settings_path": str(SETTINGS_PATH),
    }


@app.post("/api/settings")
def update_settings(req: SettingsUpdateRequest) -> Dict[str, Any]:
    raw = (req.download_dir or "").strip()
    if not raw:
        with SETTINGS_LOCK:
            data = _load_settings()
            data.pop("download_dir", None)
            _save_settings(data)
        target = DEFAULT_DOWNLOAD_DIR
        target.mkdir(parents=True, exist_ok=True)
        return {
            "status": "ok",
            "download_dir": str(target),
            "default_download_dir": str(DEFAULT_DOWNLOAD_DIR),
            "custom_download_dir": None,
        }

    expanded = Path(os.path.expanduser(raw))
    target = expanded.resolve() if expanded.is_absolute() else (BASE_DIR / expanded).resolve()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"无法创建或访问下载目录: {exc}") from exc

    with SETTINGS_LOCK:
        data = _load_settings()
        data["download_dir"] = str(target)
        _save_settings(data)

    return {
        "status": "ok",
        "download_dir": str(target),
        "default_download_dir": str(DEFAULT_DOWNLOAD_DIR),
        "custom_download_dir": str(target),
    }


@app.get("/api/tasks")
def get_tasks() -> Dict[str, Any]:
    with TASKS_LOCK:
        items = [_public_task(t) for t in TASKS.values()]
    return {"tasks": items, "items": items}


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
