"""
通用远程脚本执行 - 客户端

轻量 HTTP 客户端，不依赖任何业务逻辑，只做：
  1. 上传文件
  2. 远程执行脚本（脚本名 + 参数）
  3. 轮询等待完成
  4. 下载结果文件

用法:
    from remote_client import RemoteScriptClient

    client = RemoteScriptClient("http://your-server:8000")
    task_id = client.upload("input.mp3")
    client.run("audio_translate.py", ["input.mp3", "-t", "zh"], task_id=task_id)
    client.wait(task_id)
    client.download(task_id, "output/final.wav", "final.wav")
"""

import atexit
import os
import secrets
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests


# 云端调度器默认地址：默认分配通道（拍板默认）；环境变量 VT_SCHEDULER_URL
# 可把客户端指到测试调度器
DEFAULT_SCHEDULER_URL = os.environ.get("VT_SCHEDULER_URL", "https://scheduler.xstar.city")
# 调试用本地服务端（--local 直连，不经调度器）
DEFAULT_LOCAL_SERVER = "http://localhost:8000/video-translate"
# 调度器共享令牌（与调度器/worker 端 SCHEDULER_TOKEN 同值）；
# 客户端可用环境变量 VT_SCHEDULER_TOKEN 覆盖（云端令牌轮换时使用）
DEFAULT_SCHEDULER_TOKEN = os.environ.get(
    "VT_SCHEDULER_TOKEN", "be0bf9f650dbb1e32388ab40dcc0018cc98df36adae9b894")

# 排队轮询间隔（秒）：调度器全忙进入排队后的自动重询节奏
_QUEUE_RETRY_SECONDS = 5.0
# 连接调度器连续失败上限：排队途中网络抖动不终止等待，连续超过此次数才判定调度器不可达
_MAX_SCHEDULER_CONNECT_FAILURES = 3

# ─── 客户端 key（监控面板凭据，纯登记与展示，不参与鉴权/调度决策）──
# 优先级：环境变量 VT_CLIENT_KEY > 本地持久化文件 > 首次生成（secrets.token_urlsafe(24)）。
# 持久化路径：%USERPROFILE%/.videotrans/client_key.txt（Windows）/
#            ~/.videotrans/client_key.txt（其他平台），保证同一用户跨任务 key 稳定，
#            从而在调度器监控面板 /dashboard?key= 看到自己全部历史任务。
_CLIENT_KEY_FILENAME = "client_key.txt"
_CLIENT_KEY_DIRNAME = ".videotrans"


def client_key_path() -> Path:
    """客户端 key 持久化文件路径（$HOME/.videotrans/client_key.txt）。"""
    return Path.home() / _CLIENT_KEY_DIRNAME / _CLIENT_KEY_FILENAME


def get_client_key() -> str:
    """获取客户端 key（稳定值，首次调用时生成并持久化）。

    优先级：环境变量 VT_CLIENT_KEY > 本地文件 > 首次生成。
    生成时打印一行说明（含存放路径），避免用户困惑「这个 key 从哪来」。
    """
    env_key = os.environ.get("VT_CLIENT_KEY", "").strip()
    if env_key:
        return env_key

    path = client_key_path()
    try:
        if path.exists():
            stored = path.read_text(encoding="utf-8").strip()
            if stored:
                return stored
    except OSError:
        pass  # 读失败按未生成处理（下面重新生成）

    key = secrets.token_urlsafe(24)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(key, encoding="utf-8")
        print(f"首次运行：已生成客户端 key 并保存到 {path}"
              f"（监控面板凭据，可用环境变量 VT_CLIENT_KEY 覆盖）")
    except OSError as e:
        # 落盘失败不阻断：本次仍用临时 key，监控面板仅本次任务可见
        print(f"[警告] 客户端 key 无法保存到 {path}：{e}（本次任务使用临时 key）")
    return key


# ── 会话级默认令牌（调度器分配后登记，release/取消时清除）──────────────
# 调度器 JobSession.ensure 分配节点成功后 set_default_session_token 登记
# 会话令牌；此后新建的 RemoteScriptClient（未显式传 api_key，如各阶段直连
# worker URL 的 client）默认以它作 Bearer 鉴权。release() / 取消清理时
# clear_default_session_token() 注销，防止令牌泄漏到下一个任务。
_default_session_token: str | None = None


def set_default_session_token(token: str | None) -> None:
    """登记调度器分配的会话令牌（全局默认鉴权令牌）。"""
    global _default_session_token
    _default_session_token = token


def clear_default_session_token() -> None:
    """清除会话级默认令牌（release / 取消清理路径调用）。"""
    global _default_session_token
    _default_session_token = None


def get_default_session_token() -> str | None:
    """读取当前会话级默认令牌（未登记/已清除返回 None）。"""
    return _default_session_token


_LOCAL_TOKEN_FILENAME = "local_token"


def local_token_path() -> Path:
    """本机操作员共享令牌路径（$HOME/.videotrans/local_token，部署期下发）。"""
    return Path.home() / _CLIENT_KEY_DIRNAME / _LOCAL_TOKEN_FILENAME


def get_local_token() -> str | None:
    """读取本机操作员共享令牌（VT_LOCAL_TOKEN 环境变量优先，其次令牌文件）。

    仅用于 loopback 直连（--local 本机服务端）：Worker 会话桥 strict 模式下，
    变更类端点（upload/run/cancel/…）凭「部署期共享令牌精确匹配」放行本机
    直连（平台化/用户与计费 00 立法的本机直连豁免）。无令牌返回 None。
    """
    env_token = os.environ.get("VT_LOCAL_TOKEN", "").strip()
    if env_token:
        return env_token
    try:
        path = local_token_path()
        if path.exists():
            stored = path.read_text(encoding="utf-8").strip()
            if stored:
                return stored
    except OSError:
        pass
    return None


def normalize_server_url(server: str, port: int = 8000) -> str:
    """将用户输入的服务端地址规范化为完整 URL。

    支持的输入形式：
      - "1.2.3.4"              → "http://1.2.3.4:8000"
      - "my-server"            → "http://my-server:8000"
      - "http://1.2.3.4/"      → "http://1.2.3.4:8000"
      - "http://1.2.3.4:9000/" → "http://1.2.3.4:9000"
      - "https://example.com"  → "https://example.com"（https 默认 443，不追加端口）
      - "https://example.com:8443/" → "https://example.com:8443"
    """
    if server.startswith("http://") or server.startswith("https://"):
        parsed = urlparse(server)
        host = parsed.hostname
        if not host:
            # URL 解析失败，回退为原样返回
            return server
        parsed_port = parsed.port
        # 显式路径后缀（如 /video-translate）必须保留：服务端按路由前缀
        # 挂载、根路径 404（服务 URL 后缀约定），探活与业务请求都要带上
        path = (parsed.path or "").rstrip("/")
        if parsed_port:
            return f"{parsed.scheme}://{host}:{parsed_port}{path}"
        if parsed.scheme == "https":
            # https 裸域名走默认 443 端口，不追加本地服务默认端口（:8000 连不上）
            return f"https://{host}{path}"
        return f"http://{host}:{port}{path}"
    return f"http://{server}:{port}"


def resolve_via_scheduler(scheduler: str, port: int = 8000, timeout: float = 15.0,
                          token: Optional[str] = None,
                          retry_seconds: float = _QUEUE_RETRY_SECONDS) -> str:
    """向调度器请求分配一个空闲服务端节点，返回该节点 URL。

    全忙时进入排队：首次拿到排队票据（ticket）后，每次请求携带
    X-Queue-Ticket 头，每 retry_seconds 秒自动重询，直到分到节点（无限等）；
    Ctrl+C 随时退出排队。排队途中网络抖动只警告并继续重试，
    连续 _MAX_SCHEDULER_CONNECT_FAILURES 次连不上才判定调度器不可达。

    参数:
        scheduler: 调度器地址，支持 IP、域名或完整 URL（同 normalize_server_url；
                   https 默认 443 不追加端口）
        port: 调度器默认端口（当地址未显式带端口时使用）
        timeout: 单次请求超时（秒）
        token: 调度器共享令牌，随请求头 X-Scheduler-Token 携带；
               默认取 DEFAULT_SCHEDULER_TOKEN（环境变量 VT_SCHEDULER_TOKEN 可覆盖）
        retry_seconds: 排队重询间隔（秒）

    返回:
        分配到的服务端节点 URL，如 "http://1.2.3.4:8000"

    异常:
        ConnectionError: 调度器连续多次不可达
        RuntimeError: 暂无在线节点 / 旧版调度器全忙（无排队票据）等分配错误
        KeyboardInterrupt: 排队等待中被 Ctrl+C 打断（打印提示后原样上抛）

    副作用: 分配成功后注册 atexit 钩子，进程结束时向调度器 POST /release
            释放任务占用（P12）；强杀场景由调度器兜底排水承接。
    """
    scheduler_url = normalize_server_url(scheduler, port=port)
    if token is None:
        token = DEFAULT_SCHEDULER_TOKEN
    queue_ticket: Optional[str] = None
    last_position: Optional[int] = None
    consecutive_failures = 0

    try:
        while True:
            headers = {}
            if token:
                headers["X-Scheduler-Token"] = token
            if queue_ticket:
                headers["X-Queue-Ticket"] = queue_ticket
            try:
                resp = requests.get(f"{scheduler_url}/allocate",
                                    headers=headers, timeout=timeout)
            except (requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout) as e:
                consecutive_failures += 1
                if consecutive_failures >= _MAX_SCHEDULER_CONNECT_FAILURES:
                    raise ConnectionError(
                        f"无法连接调度器: {scheduler_url}"
                        f"（已连续重试 {consecutive_failures} 次）\n"
                        f"  请确认调度器已启动且地址正确。\n"
                        f"  原始错误: {e}"
                    )
                print(f"连接调度器失败，{retry_seconds:.0f} 秒后重试"
                      f"（第 {consecutive_failures} 次）")
                time.sleep(retry_seconds)
                continue

            consecutive_failures = 0

            if resp.status_code == 200:
                worker_url = resp.json()["server_url"]
                print(f"已通过调度器 {scheduler_url} 分配空闲服务端: {worker_url}")

                # P12 任务生命周期：进程结束（含异常退出）= 任务全部阶段结束，
                # 通知调度器释放占用，节点恢复空闲关机判定；调度器另有兜底排水
                # 防进程被强杀（atexit 不执行）时节点永占。尽力而为，失败不阻断退出。
                def _release_at_exit() -> None:
                    try:
                        release_headers = {"X-Scheduler-Token": token} if token else {}
                        requests.post(f"{scheduler_url}/release",
                                      json={"url": worker_url},
                                      headers=release_headers, timeout=5)
                    except Exception:
                        pass

                atexit.register(_release_at_exit)
                return worker_url

            # 503 等：从 detail 中区分排队（queued=true，持票继续等）与硬错误
            detail = None
            try:
                detail = resp.json().get("detail")
            except ValueError:
                detail = None

            if isinstance(detail, dict) and detail.get("queued"):
                queue_ticket = detail.get("ticket", queue_ticket)
                position = detail.get("position")
                waiting = detail.get("waiting")
                if position != last_position:
                    if last_position is None:
                        print(f"所有服务端都在忙碌中，已进入排队"
                              f"（第 {position} 位 / 共 {waiting} 个等待）。"
                              f"每 {retry_seconds:.0f} 秒自动重试，Ctrl+C 退出")
                    else:
                        print(f"排队位次变化: 第 {position} 位 / 共 {waiting} 个等待")
                    last_position = position
                time.sleep(retry_seconds)
                continue

            # 无 queued 字段：暂无在线节点 / 旧版调度器全忙 / 其他错误，维持原报错文案
            message = None
            if isinstance(detail, dict):
                message = detail.get("message")
            elif isinstance(detail, str):
                message = detail
            if not message:
                message = f"调度器分配失败 (HTTP {resp.status_code}): {scheduler_url}"
            raise RuntimeError(message)
    except KeyboardInterrupt:
        print("已退出排队")
        raise


def resolve_server(local: bool = False) -> str:
    """解析最终服务端 URL（客户端连接目标唯一入口）。

    - local=True：直连本机服务端 DEFAULT_LOCAL_SERVER（调试用，不经调度器）
    - 默认：走云端调度器（DEFAULT_SCHEDULER_URL，环境变量 VT_SCHEDULER_URL
      可覆盖）自动分配空闲节点，全忙时排队等待直至分到

    异常:
        ConnectionError: 调度器连续多次不可达
        RuntimeError: 暂无在线节点等分配错误
    """
    if local:
        print(f"使用本地服务端: {DEFAULT_LOCAL_SERVER}")
        return DEFAULT_LOCAL_SERVER
    return resolve_via_scheduler(DEFAULT_SCHEDULER_URL)


class RemoteScriptClient:
    """通用远程脚本执行客户端"""

    def __init__(self, base_url: str, api_key: Optional[str] = None,
                 timeout: tuple[float, float] | float = (30, 300),
                 client_key: Optional[str] = None):
        """
        参数:
            base_url: 服务端地址，如 "http://<ServerIP>:8000"
            api_key: 可选，API 密钥（预留，服务端暂未实现鉴权）
            timeout: 单次 HTTP 请求超时（秒），支持两种格式：
                     - 元组 (connect_timeout, read_timeout)，如 (30, 300)
                       connect_timeout: 建立连接的超时（秒），默认 30s
                                        （跨公网瞬时延迟较常见，太小容易误判断开）
                       read_timeout: 等待响应的超时（秒），默认 300s
                     - 单个数字: 同时用于连接和读取（兼容旧用法）
            client_key: 可选，客户端 key（监控面板过滤凭据）；不传则取
                        get_client_key()（环境变量 / 本地持久化 / 首次生成）。
        """
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        # 惰性求值：只有真正发起 upload/run 时才生成/读取 key，
        # 避免仅做探测（check_server 等）的调用方被写入本地文件
        self._client_key = client_key

    @property
    def client_key(self) -> str:
        """客户端 key（首次访问时解析：环境变量 > 本地持久化 > 生成）。"""
        if not self._client_key:
            self._client_key = get_client_key()
        return self._client_key

    def _headers(self) -> dict:
        """构建请求头（显式 api_key 优先；loopback 直连回退本机操作员令牌）。"""
        h = {}
        token = self.api_key or get_default_session_token()
        if not token:
            host = (urlparse(self.base_url).hostname or "").lower()
            if host in ("localhost", "127.0.0.1", "::1"):
                token = get_local_token()
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    # ─── 健康检查 ──────────────────────────────────────────

    def check_server(self, timeout: float = 10.0) -> None:
        """验证服务端可达性，不可达时抛出 ConnectionError。

        在执行任何业务操作前调用，避免后续请求卡死。
        使用独立的短超时，不受 self.timeout 影响。

        异常:
            ConnectionError: 服务端不可达或响应异常
        """
        try:
            resp = requests.get(
                f"{self.base_url}/health",
                headers=self._headers(),
                timeout=timeout,
            )
            if resp.status_code != 200:
                raise ConnectionError(
                    f"服务端响应异常 (HTTP {resp.status_code}): {self.base_url}"
                )
        except requests.exceptions.ConnectionError as e:
            raise ConnectionError(
                f"无法连接服务端: {self.base_url}\n"
                f"  请确认服务端已启动且端口正确。\n"
                f"  原始错误: {e}"
            )
        except requests.exceptions.Timeout:
            raise ConnectionError(
                f"连接服务端超时 ({timeout}s): {self.base_url}\n"
                f"  可能原因：端口被占用（如 Docker Desktop 端口残留），服务端进程僵死。"
            )

    # ─── 任务目录检查 ────────────────────────────────────────

    def task_exists(self, task_id: str) -> bool:
        """检查 task_id 对应的任务目录是否存在于服务端。

        用于客户端断点续跑前验证旧 task_id 是否仍然有效
        （服务端 workspace 可能被清理或重部署）。
        """
        try:
            resp = requests.get(
                f"{self.base_url}/files/{task_id}",
                headers=self._headers(),
                timeout=self.timeout,
            )
            return resp.status_code == 200
        except requests.exceptions.RequestException:
            return False

    # ─── 上传文件 ──────────────────────────────────────────

    def upload(self, file_path: str | Path,
               task_id: Optional[str] = None,
               dest_path: Optional[str] = None) -> dict:
        """
        上传文件到服务端

        参数:
            file_path: 本地文件路径
            task_id: 可选，关联已有的任务 ID
            dest_path: 可选，服务端目标子路径（如 "《逐玉》_a3f1/1.mp3"），
                       文件将存为 workspace/{task_id}/{dest_path}，
                       不传则直接放在任务目录根下

        返回:
            {"task_id": "...", "file_name": "...", "file_path": "...", "size": 123}
        """
        file_path = Path(file_path)
        if not file_path.exists():
            raise FileNotFoundError(f"文件不存在: {file_path}")

        params = {}
        if task_id:
            params["task_id"] = task_id
        if dest_path:
            params["dest_path"] = dest_path
        # 客户端 key 随上传登记到节点（纯登记，供调度器监控面板按 key 过滤）
        params["client_key"] = self.client_key

        with open(file_path, "rb") as f:
            resp = requests.post(
                f"{self.base_url}/upload",
                files={"file": (file_path.name, f)},
                params=params,
                headers=self._headers(),
                timeout=self.timeout,
            )
        resp.raise_for_status()
        return resp.json()

    def upload_bytes(self, file_name: str, data: bytes,
                     task_id: Optional[str] = None) -> dict:
        """
        上传二进制数据到服务端

        参数:
            file_name: 文件名
            data: 文件内容
            task_id: 可选，关联已有的任务 ID

        返回:
            同 upload()
        """
        params = {}
        if task_id:
            params["task_id"] = task_id
        params["client_key"] = self.client_key

        resp = requests.post(
            f"{self.base_url}/upload",
            files={"file": (file_name, data)},
            params=params,
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    # ─── 执行脚本 ──────────────────────────────────────────

    def run(self, script: str, args: list[str] = [],
            task_id: Optional[str] = None,
            env: Optional[dict[str, str]] = None,
            client_mode: bool = False,
            video_summary: Optional[str] = None) -> dict:
        """
        远程执行脚本

        参数通过 JSON body 传递，避免 URL 长度限制（支持大批量输入）。

        参数:
            script: 脚本文件名，如 "audio_translate.py"
            args: 命令行参数列表
            task_id: 可选，关联已有的上传任务
            env: 可选，额外环境变量
            client_mode: 可选，是否为客户端模式（服务端据此调整行为）
            video_summary: 可选，视频名称摘要（用于 Web UI 展示）

        返回:
            {"task_id": "...", "script": "...", "status": "running"}
        """
        body = {
            "script": script,
            "args": args,
            "client_key": self.client_key,
        }
        if task_id:
            body["task_id"] = task_id
        if env:
            body["env"] = env
        if client_mode:
            body["client_mode"] = True
        if video_summary:
            body["video_summary"] = video_summary

        resp = requests.post(
            f"{self.base_url}/run",
            json=body,
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    # ─── 查询状态 ──────────────────────────────────────────

    def status(self, task_id: str, since_line: int = 0) -> dict:
        """
        查询任务状态

        参数:
            task_id: 任务 ID
            since_line: 增量日志起始行号，0 表示获取全部

        返回:
            {"task_id": "...", "status": "running|done|failed|cancelled",
             "return_code": 0, "stdout": "...", "stderr": "...",
             "total_lines": 123}
        """
        params = {}
        if since_line > 0:
            params["since_line"] = since_line

        resp = requests.get(
            f"{self.base_url}/status/{task_id}",
            params=params,
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    # ─── 等待完成 ──────────────────────────────────────────

    def wait(self, task_id: str, poll_interval: float = 2.0,
             timeout: float = 900.0,
             network_retry_seconds: float = 60.0,
             on_progress: Optional[callable] = None) -> dict:
        """
        轮询等待任务完成

        超时策略：服务端确认任务运行态即视为节点心跳。每次轮询成功且服务端
        返回 status=running 时刷新活跃时钟，长时间无新输出的任务不会被误杀；
        仅当服务端持续 timeout 秒未确认任务处于运行态（例如状态持续为
        unknown）时才判定超时。

        网络容错：HTTP 请求出现瞬时网络故障（连接超时、断开、读超时等）时，
        不会立刻终止，而是打印警告并继续重试，直到累计连续失败时间超过
        network_retry_seconds 才放弃。这避免了客户端因短暂网络抖动
        （服务端仍在正常跑）就杀掉整个进程。

        参数:
            task_id: 任务 ID
            poll_interval: 轮询间隔（秒）
            timeout: 服务端持续未确认任务运行态的最大容忍时长（秒），默认 900s（15 分钟）
            network_retry_seconds: 网络故障最大累计容忍时长（秒），
                                   默认 60s。期间任何一次成功都会清零计数。
            on_progress: 可选回调，每次轮询时调用，参数为 status dict

        返回:
            最终的 status dict

        异常:
            TimeoutError: 服务端持续未确认任务运行态超 timeout，或网络持续不通超 network_retry_seconds
            RuntimeError: 任务失败或被取消
            KeyboardInterrupt: 透传给上层（不会被捕获）
        """
        since_line = 0
        last_raw_total_lines = 0
        last_activity_time = time.time()
        # 网络抖动重试状态
        network_failure_start: float | None = None
        consecutive_failures = 0

        while True:
            try:
                info = self.status(task_id, since_line=since_line)
            except KeyboardInterrupt:
                # 上层负责处理 Ctrl+C，不在这里吞掉
                raise
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError,
                requests.exceptions.HTTPError,
            ) as e:
                # 网络层瞬时故障：累计计时，超过阈值才放弃
                now = time.time()
                if network_failure_start is None:
                    network_failure_start = now
                consecutive_failures += 1
                elapsed = now - network_failure_start

                if elapsed > network_retry_seconds:
                    raise TimeoutError(
                        f"任务 {task_id} 网络持续不通已 {elapsed:.0f}s "
                        f"(连续 {consecutive_failures} 次失败)，最后错误: {e}"
                    )

                print(
                    f"  [网络抖动] 第 {consecutive_failures} 次失败 "
                    f"(累计 {elapsed:.0f}s/{network_retry_seconds:.0f}s)，"
                    f"将重连并继续轮询... ({type(e).__name__})"
                )
                # 网络抖动期间冻结活跃度时钟，不能把没收到响应当作"任务无输出"
                last_activity_time = now
                time.sleep(poll_interval)
                continue

            # 成功一次：重置网络失败计数
            if network_failure_start is not None:
                print(f"  [网络已恢复] 重连成功，继续轮询")
                network_failure_start = None
                consecutive_failures = 0

            if on_progress:
                on_progress(info)

            # since_line 基于 total_lines（过滤后的可见行数），用于增量 stdout 对齐
            total_lines = info.get("total_lines", 0)
            if total_lines > since_line:
                since_line = total_lines

            # 活跃度检测：基于 raw_total_lines（原始未过滤行数）
            # 因为 client_mode 下服务端会过滤 stdout，可见行数增长缓慢，
            # 但子进程仍在持续输出日志，raw_total_lines 能反映真实活跃状态
            raw_total_lines = info.get("raw_total_lines", total_lines)
            if raw_total_lines > last_raw_total_lines:
                last_activity_time = time.time()
                last_raw_total_lines = raw_total_lines

            # 服务端确认任务处于运行态即视为服务节点心跳：节点 api_server 与
            # 任务进程均存活（进程退出才会置 done/failed），刷新活跃时钟
            if info["status"] == "running":
                last_activity_time = time.time()

            if info["status"] in ("done", "failed", "cancelled"):
                if info["status"] != "done":
                    msg = f"任务 {task_id} 状态: {info['status']}"
                    stderr = (info.get("stderr") or "").strip()
                    if stderr:
                        msg += f"\nstderr: {stderr}"
                    raise RuntimeError(msg)
                return info

            # 活跃度超时兜底：服务端持续未确认任务运行态（如磁盘 fallback 返回 unknown）
            idle_seconds = time.time() - last_activity_time
            if idle_seconds > timeout:
                raise TimeoutError(
                    f"任务 {task_id} 已 {timeout:.0f}s 服务端未确认任务仍在运行 "
                    f"(状态: {info['status']}, 原始输出行数: {raw_total_lines})"
                )

            time.sleep(poll_interval)

    # ─── 下载结果 ──────────────────────────────────────────

    def download(self, task_id: str, remote_path: str,
                 local_path: Optional[str | Path] = None) -> Path:
        """
        下载任务结果文件

        参数:
            task_id: 任务 ID
            remote_path: 服务端文件路径（相对于任务工作目录）
            local_path: 本地保存路径，默认为当前目录下的文件名

        返回:
            本地文件路径
        """
        resp = requests.get(
            f"{self.base_url}/download/{task_id}/{remote_path}",
            headers=self._headers(),
            timeout=self.timeout,
            stream=True,
        )
        resp.raise_for_status()

        if local_path is None:
            # 从 URL 或 Content-Disposition 推断文件名
            local_path = Path(remote_path).name

        local_path = Path(local_path)
        local_path.parent.mkdir(parents=True, exist_ok=True)

        with open(local_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)

        return local_path

    # ─── 列出文件 ──────────────────────────────────────────

    def list_files(self, task_id: str, sub_dir: str = "",
                   since: float = 0, with_hash: bool = False) -> dict:
        """
        列出任务工作目录中的文件

        参数:
            task_id: 任务 ID
            sub_dir: 子目录路径
            since: 增量过滤，只返回 mtime > since 的文件，0 表示列出全部
            with_hash: 是否请求服务端返回文件 MD5 哈希（用于内容对比）

        返回:
            {"task_id": "...", "path": "...", "items": [...]}
            with_hash=True 时，文件项包含 "hash" 字段
        """
        params = {}
        if sub_dir:
            params["sub_dir"] = sub_dir
        if since > 0:
            params["since"] = since
        if with_hash:
            params["with_hash"] = "true"

        resp = requests.get(
            f"{self.base_url}/files/{task_id}",
            params=params,
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    # ─── 服务端时间查询 ──────────────────────────────────────

    def get_server_time(self) -> dict:
        """获取服务端时间，用于客户端编辑重跑前的时间同步检查。

        返回:
            {"server_time": float, "timezone": str}
        """
        resp = requests.get(
            f"{self.base_url}/server-time",
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    # ─── 批量删除文件 ──────────────────────────────────────

    def delete_files(self, task_id: str,
                     files: list[str] | None = None,
                     dirs: list[str] | None = None) -> dict:
        """批量删除任务工作目录中的文件/目录。

        参数:
            task_id: 任务 ID
            files: 要删除的文件相对路径列表
            dirs: 要删除的目录相对路径列表

        返回:
            {"task_id": "...", "deleted_files": [...], "deleted_dirs": [...], "errors": [...]}
        """
        body = {
            "files": files or [],
            "dirs": dirs or [],
        }
        resp = requests.post(
            f"{self.base_url}/delete/{task_id}",
            json=body,
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    # ─── 追加编辑重跑日志 ──────────────────────────────────

    def append_rerun_log(self, task_id: str, dest_dir: str,
                         input_files: list[str],
                         changes: list[dict],
                         uploads: list[str],
                         deletes_files: list[str],
                         deletes_dirs: list[str],
                         summary: str) -> dict:
        """向服务端追加编辑重跑日志条目（JSONL 格式）。

        服务端负责分配 seq 和 timestamp，客户端只传变更内容。

        参数:
            task_id: 任务 ID
            dest_dir: 输入文件在服务端工作目录中的子目录名
            input_files: 输入文件名列表
            changes: 变更列表，每项包含 action/stem/target_lang/details
            uploads: 上传的文件路径列表（segments/ 相对路径）
            deletes_files: 删除的文件路径列表（segments/ 相对路径）
            deletes_dirs: 删除的目录路径列表（segments/ 相对路径）
            summary: 人类可读的变更摘要

        返回:
            {"seq": int, "timestamp": str}
        """
        body = {
            "dest_dir": dest_dir,
            "input_files": input_files,
            "changes": changes,
            "uploads": uploads,
            "deletes_files": deletes_files,
            "deletes_dirs": deletes_dirs,
            "summary": summary,
        }
        resp = requests.post(
            f"{self.base_url}/rerun-log/{task_id}",
            json=body,
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    # ─── 取消任务 ──────────────────────────────────────────

    def cancel(self, task_id: str) -> dict:
        """取消正在运行的任务"""
        resp = requests.post(
            f"{self.base_url}/cancel/{task_id}",
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    # ─── 归档任务到 US3 ────────────────────────────────────

    def archive_task(self, task_id: str, timeout: float = 1800.0) -> dict:
        """通知服务端将任务归档到 US3，上传后删除服务端本地文件。

        此方法应在客户端下载并校验完所有文件后调用，
        作为翻译任务的最后一个步骤。

        参数:
            task_id: 任务 ID
            timeout: 单次请求超时（秒），默认 1800（30 分钟），
                     大任务目录上传可能需要较长时间

        返回:
            {"task_id": "...", "status": "archived"|"failed", ...}
            status="archived" 表示上传成功且本地已删除
            status="failed" 表示上传失败，本地文件保留（local_preserved=True）

        异常:
            requests.HTTPError: 服务端返回 404（任务不存在）或 503（US3 未配置）
        """
        resp = requests.post(
            f"{self.base_url}/archive/{task_id}",
            headers=self._headers(),
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp.json()

    # ─── 从 US3 恢复任务 ──────────────────────────────────

    def restore_task(self, task_id: str, timeout: float = 1800.0) -> dict | None:
        """从 US3 恢复任务到服务端本地工作目录。

        如果服务端本地已存在任务目录，直接返回（无需恢复）。
        如果 US3 上存在，下载到服务端本地。
        如果都不存在，返回 None。

        参数:
            task_id: 任务 ID
            timeout: 单次请求超时（秒），默认 1800（30 分钟）

        返回:
            恢复结果 dict，或 None（任务在本地和 US3 均不存在）

        异常:
            requests.HTTPError: 服务端返回 503（US3 未配置）或其他非 404 错误
        """
        try:
            resp = requests.post(
                f"{self.base_url}/restore/{task_id}",
                headers=self._headers(),
                timeout=timeout,
            )
            resp.raise_for_status()
            return resp.json()
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return None
            raise

    # ─── 便捷方法：上传 → 执行 → 等待 ──────────────────────

    def run_with_files(self, script: str, args: list[str],
                       files: list[str | Path],
                       poll_interval: float = 2.0,
                       timeout: float = 3600.0,
                       on_progress: Optional[callable] = None) -> dict:
        """
        一站式：上传文件 → 执行脚本 → 等待完成

        参数:
            script: 脚本名
            args: 命令行参数
            files: 要上传的本地文件路径列表
            poll_interval: 轮询间隔
            timeout: 最大等待时间
            on_progress: 进度回调

        返回:
            最终的 status dict
        """
        # 上传所有文件，共享同一个 task_id
        task_id = None
        for f in files:
            result = self.upload(f, task_id=task_id)
            task_id = result["task_id"]

        # 执行脚本
        self.run(script, args, task_id=task_id)

        # 等待完成
        return self.wait(task_id, poll_interval=poll_interval,
                         timeout=timeout, on_progress=on_progress)
