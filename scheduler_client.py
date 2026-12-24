"""调度器任务客户端。

定位：先登记任务（POST /jobs，幂等键持久化）再分配节点（POST /allocate，202 排队），
持有分配会话四元组（job_id/sid/instance_id/epoch），执行期自动续租，结束显式释放；
release 不代表交付（交付确认独立 /confirm）。仅协议封装与调度会话编排，无业务编排。

对齐契约文档：平台化/06-任务生命周期与恢复.md §2-§4。
"""
from __future__ import annotations

import atexit
import hashlib
import json
import math
import os
import secrets
import threading
import time
import webbrowser
from pathlib import Path

import requests

from remote_client import (
    DEFAULT_SCHEDULER_URL,
    clear_default_session_token,
    get_client_key,
    normalize_server_url,
    set_default_session_token,
)

DEFAULT_NODE_TYPE = "vt"          # 缺省节点类型（调度器 DEFAULT_ALLOCATE_TYPE 同值）
DEFAULT_RENEW_INTERVAL = 300.0    # 续租间隔秒（任务执行期自动续租）
DEFAULT_POLL_SECONDS = 5.0        # 分配排队重询间隔秒
# 执行节点就绪等待参数（用户 2026-12-24 拍板：15s 间隔 / 5 分钟上限）
_WORKER_READY_INTERVAL = 15.0     # 节点未就绪时轮询间隔秒
_WORKER_READY_TIMEOUT = 300.0     # 节点就绪等待上限秒
_PAT_FILENAME = "newapi_pat"      # PAT 文件名（03 §5.2：~/.videotrans/newapi_pat，600 权限）
_STATE_FILENAME = ".vt_job.json"  # 提交键持久化文件（与 .vt_task_id 同目录约定）
_CLIENT_KEY_DIRNAME = ".videotrans"


# ─── 用户访问令牌（PAT）──────────────────────────────────────


def pat_path() -> Path:
    """用户 PAT 持久化路径（~/.videotrans/newapi_pat）。"""
    return Path.home() / _CLIENT_KEY_DIRNAME / _PAT_FILENAME


def load_pat() -> str:
    """读取用户 PAT；缺失/为空抛 FileNotFoundError。"""
    path = pat_path()
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    if not text:
        raise FileNotFoundError(
            f"未找到用户访问令牌(PAT): {path}\n"
            f"  请在用户中心创建 PAT（scope 含 profile:read）后，\n"
            f"  将令牌写入上述文件（一行纯文本）。"
        )
    return text


# ─── 提交摘要与持久提交键 ────────────────────────────────────


def derive_task_title(input_files: list[str | Path]) -> str | None:
    """从输入推导任务展示名：多文件同目录取目录名，单文件取文件名（≤80 字符）。

    只用于门户页显示（调度器 jobs.title）；失败一律返回 None，不影响登记。
    """
    try:
        paths = [Path(p) for p in input_files if str(p).strip()]
        if not paths:
            return None
        if len(paths) == 1:
            name = paths[0].stem
        else:
            parents = {p.parent for p in paths}
            name = paths[0].parent.name if len(parents) == 1 else paths[0].stem
        name = name.strip()
        return name[:80] or None
    except Exception:
        return None


def compute_request_digest(input_files: list[str | Path]) -> str:
    """计算提交请求摘要（内容冲突检测依据）。

    口径（已与调度器侧对齐的假设）：仅输入文件清单——排序后每项
    {"name": 文件名, "size": 字节数} 的规范 JSON（ensure_ascii=False,
    sort_keys=True）sha256 十六进制。**不含目标语言/参数**：续跑追加
    语种（-t 追加）属同一任务延续，不得因摘要变化被拒。
    """
    items = []
    for f in input_files:
        p = Path(f)
        try:
            size = p.stat().st_size
        except FileNotFoundError as e:
            raise FileNotFoundError(f"输入文件不存在: {p}") from e
        items.append({"name": p.name, "size": size})
    items.sort(key=lambda item: (item["name"], item["size"]))
    canonical = json.dumps(items, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def submission_state_path(state_dir: str | Path) -> Path:
    """提交键持久化文件路径（state_dir/.vt_job.json，与 .vt_task_id 同目录约定）。"""
    return Path(state_dir) / _STATE_FILENAME


def save_submission_state(state_dir: str | Path, data: dict) -> Path:
    """原子写（写 .tmp 再 os.replace）UTF-8 JSON。

    必含 idempotency_key/request_digest；job_id 登记成功回填，
    登记响应丢失时可为 None。
    """
    path = submission_state_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(e, OSError) and getattr(e, "winerror", None) in (32, 5):
            # Windows 共享冲突(32)/拒绝访问(5)：同目录已有客户端在写
            raise RuntimeError(
                f"已有客户端正在处理此目录的任务，请等它结束或换目录"
                f"（文件被占用: {path}）") from e
        raise
    return path


def load_submission_state(state_dir: str | Path) -> dict | None:
    """读提交键；缺失返回 None；损坏（JSON 解析失败或缺少
    idempotency_key/request_digest）打印一行警告并返回 None。

    job_id 为 None 属「登记响应丢失」合法中间态，不视为损坏。
    """
    path = submission_state_path(state_dir)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"[警告] 提交键文件损坏或无法读取，按新任务处理：{path}（{e}）")
        return None
    if (not isinstance(data, dict)
            or not data.get("idempotency_key")
            or not data.get("request_digest")):
        print(f"[警告] 提交键文件缺少 idempotency_key 或 request_digest，"
              f"按新任务处理：{path}")
        return None
    return data


def clear_submission_state(state_dir: str | Path) -> None:
    """删除提交键文件；不存在静默。"""
    try:
        submission_state_path(state_dir).unlink()
    except FileNotFoundError:
        pass


def _new_idempotency_key() -> str:
    """生成新的提交幂等键。"""
    return secrets.token_urlsafe(16)


# ─── 调度器协议客户端 ────────────────────────────────────────


_QUOTA_MARKERS = ("余额", "额度", "充值", "quota")


def _detail_matches_quota(detail) -> bool:
    """判定 503 detail 是否为「余额不足」类准入拒绝（区别于瞬时拥塞）。

    结构化字段优先（reason/error/code），detail.message 关键词兜底。
    """
    if not isinstance(detail, dict):
        return False
    for key in ("reason", "error", "code"):
        value = str(detail.get(key, "")).lower()
        if value and any(m.lower() in value for m in _QUOTA_MARKERS):
            return True
    message = str(detail.get("message", "")).casefold()
    return any(m.casefold() in message for m in _QUOTA_MARKERS)


class SchedulerError(RuntimeError):
    """调度器交互失败（status_code 可选携带，detail 原始字段可选挂载）。"""

    def __init__(self, message, status_code=None, detail=None):
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


class JobClosed(RuntimeError):
    """任务已处于无需 GPU 的状态（deliverable/completed/expired），由入口原样
    打印 user_message 后以退出码 0 结束（非错误）。"""


def _detail_field(resp):
    """从响应 JSON 提取 detail 原始字段（dict/str/其它；解析失败返回 None）。"""
    try:
        payload = resp.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload.get("detail")


def _detail_message(resp) -> str | None:
    """从响应 JSON 的 detail 字段提取错误消息（dict 取 message，str 直接用）。"""
    detail = _detail_field(resp)
    if isinstance(detail, dict):
        msg = detail.get("message")
        return str(msg) if msg else None
    if isinstance(detail, str) and detail:
        return detail
    return None


class SchedulerClient:
    """调度器任务客户端（Bearer PAT；仅协议封装，无业务编排）。"""

    def __init__(self, scheduler_url: str, pat: str | None = None,
                 timeout: tuple[float, float] | float = (15, 60)):
        self.scheduler_url = normalize_server_url(scheduler_url)
        # pat=None 时惰性 load_pat()：仅真正发请求时才读 PAT 文件
        self._pat = pat
        self.timeout = timeout
        # 最近一次 allocate 返回 202 时携带的 detail（队位信息等），供排队提示读取
        self.last_allocate_detail: dict | None = None

    def _headers(self) -> dict:
        """构建请求头（Bearer PAT）。"""
        if self._pat is None:
            self._pat = load_pat()
        return {"Authorization": f"Bearer {self._pat}"}

    def _request(self, method: str, path: str, *,
                 json_body: dict | None = None,
                 params: dict | None = None,
                 timeout: tuple[float, float] | float | None = None
                 ) -> requests.Response:
        """发起一次调度器请求（不在此处重试）。

        网络层故障统一转 SchedulerError（status_code=None），
        由 JobSession 分配循环按容错处理。
        """
        url = f"{self.scheduler_url}{path}"
        kwargs: dict = {
            "headers": self._headers(),
            "timeout": self.timeout if timeout is None else timeout,
        }
        if json_body is not None:
            kwargs["json"] = json_body
        if params is not None:
            kwargs["params"] = params
        try:
            return requests.request(method, url, **kwargs)
        except requests.exceptions.RequestException as e:
            raise SchedulerError(
                f"无法连接调度器: {self.scheduler_url}\n  原始错误: {e}"
            ) from e

    def _expect_json(self, resp, what: str) -> dict:
        """非 2xx 统一抛 SchedulerError（透传 detail.message），2xx 返回 JSON dict。"""
        code = resp.status_code
        if 200 <= code < 300:
            try:
                data = resp.json()
            except ValueError as e:
                raise SchedulerError(f"{what}响应不是有效 JSON (HTTP {code})。", code) from e
            if not isinstance(data, dict):
                raise SchedulerError(f"{what}响应格式异常 (HTTP {code})。", code)
            return data
        detail = _detail_message(resp)
        msg = f"{what}失败 (HTTP {code})"
        msg += f"：{detail}" if detail else f"：{self.scheduler_url}"
        raise SchedulerError(msg, code)

    def register_job(self, client_id: str, idempotency_key: str,
                     request_digest: str, node_type: str | None = None,
                     source_language: str | None = None,
                     title: str | None = None) -> dict:
        """登记任务（POST /jobs；200/201 返回含 job_id 的记录）。

        节点类型二选一（解析在登记侧，见 平台化/06 §2.1）：
          - source_language 给定 → 报文带 source_language、**不带 node_type**，
            由调度器按语种路由选节点类型（ASR.asr_selector 同优先级）；
            此时再传任何 node_type 均为 ValueError（语种路由与显式类型
            不可同时指定）。
          - 未给 source_language → 报文带 node_type（None 时取缺省类型
            DEFAULT_NODE_TYPE，旧行为不变）。

        title：展示名（可选，≤200 字符，超长 ValueError）——用户门户页
        「任务」列显示用，一般传输入目录名/文件名；不参与幂等摘要。
        幂等键冲突码 409（服务端确认）；403 为无权操作（保留防御）。
        """
        body = {
            "client_id": client_id,
            "idempotency_key": idempotency_key,
            "request_digest": request_digest,
        }
        if title:
            body["title"] = str(title)
        if source_language:
            if node_type is not None:
                raise ValueError(
                    "source_language 与显式 node_type 不可同时指定"
                    "（登记类型二选一；按语种路由时不要传 node_type）")
            body["source_language"] = source_language
        else:
            body["node_type"] = node_type or DEFAULT_NODE_TYPE
        resp = self._request("POST", "/jobs", json_body=body)
        code = resp.status_code
        if code in (200, 201):
            data = self._expect_json(resp, "任务登记")
            if not data.get("job_id"):
                raise SchedulerError(f"任务登记响应缺少 job_id (HTTP {code})。", code)
            return data
        detail = _detail_message(resp)
        if code == 409:
            raise SchedulerError(
                "提交键冲突：相同幂等键但请求内容或客户端绑定不一致。\n"
                "  如确认要另起任务，请用 --new-task 清理后重跑。", 409)
        if code == 403:
            raise SchedulerError(
                "无权操作：账号或客户端绑定无权执行该操作。"
                "请检查访问令牌（PAT）与客户端绑定状态；如有疑问联系管理员。", 403)
        if code == 401:
            raise SchedulerError(
                f"鉴权失败：PAT 无效或已过期（{self.scheduler_url}）。", 401)
        if code == 503:
            raw_detail = _detail_field(resp)
            if _detail_matches_quota(raw_detail):
                message = str(raw_detail.get("message", "")) if isinstance(raw_detail, dict) else ""
                raise SchedulerError(
                    "余额不足，任务未登记排队：请充值后重试。\n"
                    "  服务端说明: " + message, 503, detail=raw_detail)
            raise SchedulerError(
                detail or "调度器暂时不可用（拥塞或维护中）", 503, detail=raw_detail)
        msg = f"任务登记失败 (HTTP {code})"
        msg += f"：{detail}" if detail else f"：{self.scheduler_url}"
        raise SchedulerError(msg, code)

    def get_job(self, job_id: str) -> dict:
        """查询任务状态（GET /jobs/{job_id}）。"""
        resp = self._request("GET", f"/jobs/{job_id}")
        code = resp.status_code
        if code == 404:
            detail = _detail_message(resp)
            raise SchedulerError(detail or f"任务不存在：{job_id}", 404)
        return self._expect_json(resp, "查询任务")

    def cancel_job(self, job_id: str) -> dict:
        """请求取消任务（POST /jobs/{job_id}/cancel）。"""
        resp = self._request("POST", f"/jobs/{job_id}/cancel")
        return self._expect_json(resp, "取消任务")

    def mint_portal_url(self, job_id: str | None = None, *,
                        client_key: str | None = None,
                        ttl_sec: float = 7200.0) -> str | None:
        """签发用户门户链接（POST /api/link，非一次性、默认 2 小时时效）。

        返回 portal_url（/user?t=<视图链接>，任务列表 + GPU 库存页）；
        未配置链接功能 / 网络失败 / 响应异常一律返回 None，不抛异常——
        打开进度页是辅助体验，不能影响任务提交主链路。
        """
        try:
            body: dict = {"ttl_sec": float(ttl_sec), "one_time": False}
            if client_key:
                body["client_key"] = client_key
            if job_id:
                body["client_key"] = client_key or f"skill-{job_id}"
                body["job_id"] = job_id
            elif not client_key:
                return None  # 无 client_key 且无 job_id：无处挂链接，直接放弃
            data = self._expect_json(
                self._request("POST", "/api/link", json_body=body,
                              timeout=(5, 15)), "签发门户链接")
            url = data.get("portal_url") or data.get("url")
            return url if isinstance(url, str) and url else None
        except Exception:
            return None

    def open_job_page(self, job_id: str | None = None, *,
                      client_key: str | None = None,
                      ttl_sec: float = 7200.0) -> str | None:
        """签发门户链接并用默认浏览器打开；返回打开的 URL，失败静默返回 None。

        任何失败（链接签发、浏览器打开）都不抛异常、不打断任务主链路。
        """
        url = self.mint_portal_url(job_id, client_key=client_key,
                                   ttl_sec=ttl_sec)
        if not url:
            return None
        try:
            webbrowser.open(url)
        except Exception:
            return None
        return url

    def allocate(self, job_id: str, client_id: str) -> dict | None:
        """申请分配节点（POST /allocate）。200 返回分配会话；202 排队中返回 None。"""
        self.last_allocate_detail = None
        resp = self._request("POST", "/allocate",
                             json_body={"job_id": job_id, "client_id": client_id})
        code = resp.status_code
        if code == 200:
            try:
                data = resp.json()
            except ValueError as e:
                raise SchedulerError(f"节点分配响应不是有效 JSON (HTTP {code})。", code) from e
            if not isinstance(data, dict):
                raise SchedulerError(f"节点分配响应格式异常 (HTTP {code})。", code)
            required = ("url", "session_token", "sid", "instance_id", "epoch")
            missing = [k for k in required if data.get(k) in (None, "")]
            if missing:
                raise SchedulerError(
                    f"节点分配响应缺少关键字段：{', '.join(missing)} (HTTP {code})。",
                    code)
            return data
        if code == 202:
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            detail = payload.get("detail") if isinstance(payload, dict) else None
            self.last_allocate_detail = detail if isinstance(detail, dict) else None
            return None
        raw_detail = _detail_field(resp)
        detail = _detail_message(resp)
        msg = f"节点分配失败 (HTTP {code})"
        msg += f"：{detail}" if detail else f"：{self.scheduler_url}"
        raise SchedulerError(msg, code, detail=raw_detail)

    @staticmethod
    def _session_body(job_id, sid, instance_id, epoch) -> dict:
        """分配会话四元组请求体。"""
        return {
            "job_id": job_id,
            "sid": sid,
            "instance_id": instance_id,
            "epoch": epoch,
        }

    def release(self, job_id, sid, instance_id, epoch) -> dict:
        """释放占用（POST /release，四元组；release 不代表交付）。"""
        resp = self._request(
            "POST", "/release", json_body=self._session_body(job_id, sid, instance_id, epoch))
        return self._expect_json(resp, "释放占用")

    def renew(self, job_id, sid, instance_id, epoch) -> dict:
        """会话续租（POST /jobs/{job_id}/renew，四元组）。"""
        resp = self._request(
            "POST", f"/jobs/{job_id}/renew",
            json_body=self._session_body(job_id, sid, instance_id, epoch))
        return self._expect_json(resp, "续租")

    def confirm_delivery(self, job_id, sid, instance_id, epoch) -> dict:
        """交付确认（POST /jobs/{job_id}/confirm，四元组）。"""
        resp = self._request(
            "POST", f"/jobs/{job_id}/confirm",
            json_body=self._session_body(job_id, sid, instance_id, epoch))
        return self._expect_json(resp, "交付确认")

    def get_result(self, job_id: str) -> dict:
        """查询任务结果信息（GET /jobs/{job_id}/result）。"""
        resp = self._request("GET", f"/jobs/{job_id}/result")
        return self._expect_json(resp, "查询结果")

    def submit_batch(self, job_id, sid, instance_id, epoch,
                     task_ids: list[str], client_id: str) -> dict:
        """批量归属上报（POST /jobs/{job_id}/batch；服务端要求报文含 client_id）。"""
        body = self._session_body(job_id, sid, instance_id, epoch)
        body["task_ids"] = sorted(set(task_ids))
        body["client_id"] = client_id
        resp = self._request(
            "POST", f"/jobs/{job_id}/batch", json_body=body)
        return self._expect_json(resp, "上报批量归属")

    def mint_link(self, client_key: str, job_id: str | None = None,
                  ttl_sec: float | None = None) -> dict:
        """签发监控面板临时只读链接（POST /api/link；可选字段仅非 None 才进 body）。"""
        body: dict = {"client_key": client_key}
        if job_id is not None:
            body["job_id"] = job_id
        if ttl_sec is not None:
            body["ttl_sec"] = ttl_sec
        resp = self._request("POST", "/api/link", json_body=body)
        return self._expect_json(resp, "签发临时链接")

    def revoke_link(self, nonce: str | None = None,
                    client_key: str | None = None) -> dict:
        """撤销临时链接（POST /api/link/revoke；nonce 与 client_key 恰传其一）。"""
        if (nonce is None) == (client_key is None):
            raise ValueError("revoke_link 必须且只能传 nonce 或 client_key 其中之一")
        body = {"nonce": nonce} if nonce is not None else {"client_key": client_key}
        resp = self._request("POST", "/api/link/revoke", json_body=body)
        return self._expect_json(resp, "撤销临时链接")


# ─── 调度会话编排 ────────────────────────────────────────────

_active_session: "JobSession | None" = None

_OFFLINE_FETCH_UNAVAILABLE_MSG = (
    "离线取回通道尚未开通，结果未取回，不视为已交付；"
    "请通过用户中心或管理员面板取回"
)


def _try_offline_fetch(result, state_dir, timeout=(15, 60)) -> tuple[int, int]:
    """按结果清单尝试离线取回文件，返回 (成功数, 总数)。

    清单口径固定：result["files"] 为非空 list 且每项必需字段 "url"/"path"/"size"
    齐全才可消费（多余字段如 task_id 不影响判定）；否则返回 (0, 0)（调用方
    据此按「通道尚未开通」处理）。
    下载地址是清单里的绝对 URL，不经调度器基址、**不带 Bearer PAT 头**
    （外部/对象存储地址，不能把用户凭证发给第三方）。逐项流式写入
    `state_dir/retrieved/<path>`，先写 .part 再原子替换；size 必校验。
    每文件成功打印行在清单项带 task_id 时一并输出。
    """
    if not isinstance(result, dict):
        return 0, 0
    files = result.get("files")
    if not isinstance(files, list) or not files:
        return 0, 0
    if not all(isinstance(item, dict) and item.get("url")
               and item.get("path") and item.get("size") is not None
               for item in files):
        return 0, 0

    retrieved_root = Path(state_dir) / "retrieved"
    ok = 0
    for item in files:
        rel = item["path"]
        rel_path = Path(str(rel))
        if rel_path.is_absolute() or ".." in rel_path.parts:
            print(f"[离线取回] 失败: 非法路径 {rel!r}")
            continue
        dest = retrieved_root / rel_path
        part = dest.with_name(dest.name + ".part")
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with requests.get(item["url"], stream=True, timeout=timeout) as resp:
                resp.raise_for_status()
                with open(part, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=64 * 1024):
                        if chunk:
                            fh.write(chunk)
                            written += len(chunk)
            size = item["size"]
            if int(size) != written:
                raise ValueError(
                    f"文件大小校验失败：期望 {size} 字节，实际 {written} 字节")
            os.replace(part, dest)
            ok += 1
            task_id = item.get("task_id")
            if task_id:
                print(f"[离线取回] 成功: {rel}（task {task_id}，{written} 字节）")
            else:
                print(f"[离线取回] 成功: {rel} ({written} 字节)")
        except Exception as e:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            print(f"[离线取回] 失败: {rel}：{e}")
    return ok, len(files)


class JobSession:
    """一次业务提交的调度会话：登记→分配→续租→释放（编排层）。"""

    def __init__(self, client: SchedulerClient, job: dict,
                 allocation: dict | None,
                 state_dir: Path, client_id: str,
                 renew_interval: float = DEFAULT_RENEW_INTERVAL,
                 force_new_key: bool = False):
        self._client = client
        self._job = job
        self._job_id = job["job_id"]
        self._state_dir = Path(state_dir)
        self._client_id = client_id   # 登记时使用的客户端标识，批次上报随报文携带
        self._renew_interval = renew_interval
        self._force_new_key = force_new_key   # -e 编辑返修：completed 门滚动新键放行
        self._roll_new_key = False            # 恢复门控要求 ensure 滚动新幂等键重新登记
        self._allocation = None
        self._worker_url = ""
        self._sid = None
        self._instance_id = None
        self._epoch = None
        self._session_token = None
        if allocation is not None:
            self._bind_allocation(allocation)
        self._stop_event = threading.Event()
        self._renew_thread: threading.Thread | None = None
        self._release_lock = threading.Lock()
        self._released = False
        self._hold_release = False   # True=取消未证实停止，禁止释放（atexit 钩子跳过）
        self._link_nonce: str | None = None
        self._task_ids: set[str] = set()
        self._atexit_hook = None
        self._atexit_registered = False

    def _bind_allocation(self, allocation: dict) -> None:
        """绑定调度器分配结果（四元组 + 节点地址 + 会话令牌）。"""
        self._allocation = allocation
        self._worker_url = allocation["url"]
        self._sid = allocation["sid"]
        self._instance_id = allocation["instance_id"]
        self._epoch = allocation["epoch"]
        self._session_token = allocation["session_token"]

    @property
    def job_id(self) -> str:
        return self._job_id

    @property
    def worker_url(self) -> str:
        return self._worker_url

    def _wait_worker_ready(self) -> None:
        """等待执行节点 worker 就绪（GET /health 返回 200）。

        节点刚分配时可能仍在 booting/warming，:8000 不通不等于节点故障：
        探活失败时以调度器 GET /jobs/{id} 的 node_state/node_starting 为准——
        启动中则等待（15s 间隔、5 分钟上限，用户 2026-12-24 拍板），
        failed 立即失败；超时抛 ConnectionError（断点续跑语义保留）。
        """
        worker_url = self._worker_url.rstrip("/")
        health_url = f"{worker_url}/health"
        started = time.monotonic()
        while True:
            try:
                resp = requests.get(health_url, timeout=10)
                if resp.status_code == 200:
                    return
            except requests.exceptions.RequestException:
                pass
            node_state = None
            node_starting = False
            try:
                job = self._client.get_job(self._job_id)
                if isinstance(job, dict):
                    node_state = job.get("node_state")
                    node_starting = bool(job.get("node_starting"))
            except Exception:
                pass
            if node_state == "failed":
                raise ConnectionError(
                    f"执行节点启动失败（调度器节点状态: failed，"
                    f"节点地址: {worker_url}）")
            elapsed = time.monotonic() - started
            if elapsed >= _WORKER_READY_TIMEOUT:
                raise ConnectionError(
                    f"等待执行节点就绪超时（已等待 {elapsed:.0f} 秒，"
                    f"节点地址: {worker_url}）：节点仍在启动中，"
                    f"稍后可重跑续接（断点续跑语义保留）")
            if node_starting or node_state in ("booting", "warming"):
                print(f"节点启动中，预计 1~2 分钟"
                      f"（调度器节点状态: {node_state}）")
            else:
                print(f"等待节点服务就绪…"
                      f"（调度器节点状态: {node_state or '未知'}）")
            time.sleep(_WORKER_READY_INTERVAL)

    def open_panel_link(self) -> None:
        """签发门户页链接并用默认浏览器打开（尽力而为，失败不阻断）。

        打开 /user 门户页（本账号任务列表 + GPU 库存，即
        SchedulerClient.open_job_page / mint_portal_url 的同一入口）：
        服务端 /api/link 响应自带 portal_url，优先用它。此处不经
        mint_portal_url 签发而是保留 mint_link——nonce 要留存给
        _revoke_link 在任务结束时撤销链接（mint_portal_url 不回 nonce）。
        """
        try:
            resp = self._client.mint_link(
                get_client_key(), job_id=self._job_id)
            url = resp.get("portal_url") or resp.get("url")
            if not url:
                raise SchedulerError("签发临时链接响应缺少 url")
            print(f"任务门户链接（本次任务，2 小时时效）: {url}")
            self._link_nonce = resp.get("nonce")
            webbrowser.open(url)
        except Exception:
            print("[说明] 监控链接签发失败（可由 skill 主管模型手动签发），继续任务")

    def _revoke_link(self) -> None:
        """尽力撤销本次任务签发的监控临时链接（nonce 为空跳过；失败仅警告）。"""
        nonce = self._link_nonce
        if not nonce:
            return
        self._link_nonce = None
        try:
            self._client.revoke_link(nonce=nonce)
        except Exception as e:
            print(f"[警告] 撤销监控链接失败（job {self._job_id}）：{e}")

    def note_task_id(self, task_id: str) -> None:
        """登记本任务的 task_id（集合去重）。"""
        if task_id:
            self._task_ids.add(task_id)

    def submit_batch(self) -> dict | None:
        """向调度器上报本任务已登记的全部 task_id；未分配返回 None。"""
        if self._allocation is None:
            return None
        return self._client.submit_batch(
            self._job_id, self._sid, self._instance_id, self._epoch,
            sorted(self._task_ids), client_id=self._client_id)

    def _gate_on_job_state(self, job: dict) -> None:
        """登记后按上次任务状态门控分派（由 ensure 查 get_job 后调用）。

        deliverable 全量取回并确认后 / completed / expired：不申请 GPU，
        抛 JobClosed 由入口以退出码 0 结束；deliverable 缺通道或部分失败
        抛 RuntimeError（不视为已交付，入口 exit 1）；
        failed/cancelled：置 _roll_new_key 让 ensure 滚动新幂等键重新登记续跑；
        其余状态（queued/allocated/running/awaiting_client/interrupted/cancelling/未知）
        放行进入分配（interrupted 打印续跑提示，其余静默）。
        """
        status = job.get("status")
        if status == "deliverable":
            # 不分配；尽力查结果清单并尝试离线取回。
            # 缺通道/部分失败 = RuntimeError（入口 exit 1，不视为已交付）；
            # 仅全量取回并确认交付后抛 JobClosed（事实性完成，exit 0）。
            result = None
            try:
                result = self._client.get_result(self._job_id)
            except Exception as e:
                print(f"[说明] 查询结果信息失败：{e}")
            ok, total = _try_offline_fetch(
                result, self._state_dir, timeout=self._client.timeout)
            if total <= 0:
                raise RuntimeError(_OFFLINE_FETCH_UNAVAILABLE_MSG)
            if ok != total:
                raise RuntimeError(
                    f"离线取回部分失败：{ok}/{total} 取回成功，"
                    f"缺 {total - ok} 个，不视为已交付")
            print(f"离线取回完成 {ok} 个文件")
            # 离线交付确认：从 .vt_job.json 读上次分配会话四元组
            # （本次未分配、无活动会话，四元组由上次 allocate 成功时写回）
            saved = load_submission_state(self._state_dir) or {}
            sid = saved.get("sid")
            instance_id = saved.get("instance_id")
            epoch = saved.get("epoch")
            if sid in (None, "") or instance_id in (None, "") or epoch in (None, ""):
                # 文件虽全部取回，但缺上次分配会话无法上报交付确认 = 未闭环，
                # 不得按成功（JobClosed/exit 0）结束
                raise RuntimeError(
                    f"文件已全部取回本地（{ok} 个），但缺少上次分配会话信息"
                    f"（.vt_job.json 无四元组），交付确认未上报，任务未闭环"
                    f"——请重跑本命令或联系管理员核对任务状态")
            self._client.confirm_delivery(
                self._job_id, sid, instance_id, epoch)
            raise JobClosed(
                f"上次任务结果已取回并上报交付确认（job {self._job_id}，"
                f"状态 deliverable）：离线取回完成 {ok} 个文件")
        if status == "completed":
            if self._force_new_key:
                # -e 编辑返修：明确的新执行意图，滚动新键放行
                print("编辑返修：登记新任务（复用服务端工作区）")
                self._roll_new_key = True
                return
            raise JobClosed(
                f"上次任务已完成（job {self._job_id}）。编辑返修请加 -e"
                f"（将登记新任务并复用服务端工作区）；确要从零重跑请加 -n。")
        if status == "expired":
            raise JobClosed(
                f"上次任务的结果已过保留期，无法取回（job {self._job_id}）。"
                f"确要重跑请加 -n 登记新任务。")
        if status in ("failed", "cancelled"):
            print(f"上次任务 {status}（job {self._job_id}），"
                  f"将登记新任务续跑（凭 .vt_task_id 从旧工作区恢复）")
            self._roll_new_key = True
            return
        if status == "interrupted":
            print(f"检测到上次运行中断（job {self._job_id}），"
                  f"将重新分配节点并从可恢复阶段续跑")

    @classmethod
    def ensure(cls, state_dir, input_files, *, client_id: str | None = None,
               node_type: str | None = None,
               source_language: str | None = None,
               scheduler_url: str | None = None,
               pat: str | None = None, poll_seconds: float = DEFAULT_POLL_SECONDS,
               renew_interval: float = DEFAULT_RENEW_INTERVAL,
               force_new_key: bool = False,
               _register_atexit: bool = True) -> "JobSession":
        """登记并分配（幂等；断线重跑安全）。

        source_language：语种路由依据（由调用方传入，如入口的 args.source）。
        给定时报文带 source_language、不带 node_type，节点类型由调度器按
        语种路由解析；与显式 node_type 不可同时指定（双层校验，先于任何 HTTP）。
        node_type：显式指定节点类型；None（缺省）时按缺省类型
        DEFAULT_NODE_TYPE 登记（旧行为不变），与「显式传 vt」可区分。
        force_new_key=True（-e 编辑返修）：忽略已存提交键（清旧写新），
        明确登记新任务。
        """
        digest = compute_request_digest(input_files)
        state = load_submission_state(state_dir)
        if force_new_key:
            # -e 编辑返修：明确的新执行意图——清旧键写新键
            clear_submission_state(state_dir)
            state = None
        if state is not None and state.get("request_digest") != digest:
            raise SchedulerError(
                "检测到输入内容与上次提交不一致（.vt_job.json 摘要不匹配）。\n"
                "  继续上次的任务请恢复输入后重跑；确要另起任务请加 --new-task。")
        if not client_id:
            client_id = get_client_key()

        client = SchedulerClient(scheduler_url or DEFAULT_SCHEDULER_URL, pat=pat)
        # 登记瞬时故障有界重试：网络类/5xx 且非额度不足 → 警告重试，
        # 连续 3 次判不可达；quota 503、403/409、401 及其他码原样上抛
        _transient_codes = (None, 500, 502, 503, 504)
        skip_gate = False   # 滚动新键重登记后的全新任务不再过门控
        while True:
            if state is None:
                idempotency_key = _new_idempotency_key()
                state = {
                    "job_id": None,
                    "idempotency_key": idempotency_key,
                    "request_digest": digest,
                }
                # 06 §2.1：客户端在首次发送前持久保存本次提交键
                save_submission_state(state_dir, state)
            else:
                # 合法 state 必有 idempotency_key（缺键已由 load 判损坏）；
                # job_id 为空属「登记响应丢失」，复用同一幂等键登记取回原记录
                idempotency_key = state["idempotency_key"]

            register_failures = 0   # 连续登记瞬时故障次数
            while True:
                try:
                    if source_language and node_type is not None:
                        raise ValueError(
                            "source_language 与显式 node_type 不可同时指定"
                            "（登记类型二选一；按语种路由时不要传 node_type）")
                    job = client.register_job(
                        client_id, idempotency_key, digest,
                        node_type=node_type,
                        source_language=source_language,
                        title=derive_task_title(input_files))
                    break
                except SchedulerError as e:
                    if (e.status_code in _transient_codes
                            and not _detail_matches_quota(e.detail)):
                        register_failures += 1
                        if register_failures >= 3:
                            raise ConnectionError(
                                "任务登记失败：调度器连续多次不可达"
                                f"（{client.scheduler_url}，"
                                f"已连续失败 {register_failures} 次）"
                            ) from e
                        first_line = (str(e).splitlines() or [""])[0]
                        print(f"[警告] 任务登记瞬时故障（连续第 {register_failures} 次）："
                              f"{first_line}；{poll_seconds:g} 秒后重试")
                        time.sleep(poll_seconds)
                        continue
                    raise
            job_id = job["job_id"]
            state["job_id"] = job_id
            state["request_digest"] = digest
            state["scheduler_url"] = client.scheduler_url
            save_submission_state(state_dir, state)
            print(f"任务已登记: job_id={job['job_id']}")
            session = cls(client, job, None, state_dir,
                          renew_interval=renew_interval,
                          force_new_key=force_new_key,
                          client_id=client_id)
            if not skip_gate:
                # 登记后恢复门控：get_job 尽力（失败不阻断）；
                # 三态门抛 JobClosed 原样上抛；其余异常不阻断分配
                try:
                    last_job = client.get_job(job_id)
                except Exception:
                    last_job = None
                if isinstance(last_job, dict):
                    try:
                        session._gate_on_job_state(last_job)
                    except RuntimeError:
                        # JobClosed（exit 0）与无通道/部分失败/确认失败（exit 1）
                        # 均须原样上抛；其余意外异常不阻断分配
                        raise
                    except Exception:
                        pass
            if not session._roll_new_key:
                break
            # failed/cancelled（或 -e 下的 completed）：滚动新幂等键重新登记，
            # 不得复用旧键
            clear_submission_state(state_dir)
            state = None
            skip_gate = True
        session.open_panel_link()

        # 分配循环：202 排队重询；瞬时故障（网络类/5xx）计数告警继续；
        # 连续 3 次同类瞬时故障判不可达；Ctrl+C 撤销排队需求
        consecutive_failures = 0   # 连续瞬时故障次数
        consecutive_network = 0    # 连续网络类故障次数（status_code=None）
        consecutive_5xx = 0        # 连续 5xx 故障次数
        try:
            while True:
                try:
                    alloc = client.allocate(job_id, client_id)
                except SchedulerError as e:
                    if e.status_code == 503 and _detail_matches_quota(e.detail):
                        quota_message = (
                            str(e.detail.get("message", ""))
                            if isinstance(e.detail, dict) else "")
                        raise SchedulerError(
                            "余额不足，分配被拒绝：请充值后重试。\n"
                            "  服务端说明: " + quota_message,
                            503, detail=e.detail) from e
                    if e.status_code in _transient_codes:
                        consecutive_failures += 1
                        if e.status_code is None:
                            consecutive_network += 1
                            consecutive_5xx = 0
                        else:
                            consecutive_5xx += 1
                            consecutive_network = 0
                        first_line = (str(e).splitlines() or [""])[0]
                        print(f"[警告] 调度器瞬时故障（连续第 {consecutive_failures} 次）："
                              f"{first_line}；{poll_seconds:g} 秒后重询")
                        if consecutive_network >= 3:
                            raise ConnectionError(
                                f"无法连接调度器: {client.scheduler_url}"
                                f"（已连续重试 {consecutive_failures} 次）\n"
                                f"  请确认调度器已启动且地址正确。"
                            ) from e
                        if consecutive_5xx >= 3:
                            raise ConnectionError(
                                f"调度器持续返回 5xx: {client.scheduler_url}"
                                f"（已连续重试 {consecutive_failures} 次）\n"
                                f"  请稍后重试或确认调度器状态。"
                            ) from e
                        time.sleep(poll_seconds)
                        continue
                    raise
                # 拿到 200/202 响应即清零瞬时故障计数
                consecutive_failures = 0
                consecutive_network = 0
                consecutive_5xx = 0
                if alloc is not None:
                    break
                hint = ""
                detail = client.last_allocate_detail
                if isinstance(detail, dict) and detail.get("position") is not None:
                    hint = f"（第 {detail.get('position')} 位"
                    if detail.get("waiting") is not None:
                        hint += f" / 共 {detail.get('waiting')} 个等待"
                    hint += "）"
                print(f"已提交，排队等待分配中{hint}…每 {poll_seconds:g} 秒重询，"
                      f"Ctrl+C 退出")
                time.sleep(poll_seconds)
        except KeyboardInterrupt:
            try:
                client.cancel_job(job_id)
            except Exception as e:
                print(f"[警告] 撤销排队任务失败：{e}")
            print(f"已请求撤销排队任务 {job_id}")
            raise

        session._bind_allocation(alloc)
        # 分配成功后把分配会话四元组（+节点地址）写回 .vt_job.json，
        # 供下次 deliverable 门离线确认交付（本次未分配、无活动会话）
        state["sid"] = alloc["sid"]
        state["instance_id"] = alloc["instance_id"]
        state["epoch"] = alloc["epoch"]
        state["url"] = alloc["url"]
        save_submission_state(state_dir, state)
        # 节点可能仍在启动/预热：等待 worker /health 就绪后再进入执行
        session._wait_worker_ready()
        global _active_session
        _active_session = session
        set_default_session_token(alloc["session_token"])
        print(f"已分配执行节点（job {job['job_id']}）")
        session._start_renew_thread(register_atexit=_register_atexit)
        return session

    def _start_renew_thread(self, register_atexit: bool = True) -> None:
        """启动后台续租线程（daemon）并注册 atexit 释放钩子。"""
        self._renew_thread = threading.Thread(
            target=self._renew_loop,
            name=f"vt-job-renew-{self._job_id}",
            daemon=True,
        )
        self._renew_thread.start()
        if register_atexit:
            self._atexit_hook = self._release_at_exit
            atexit.register(self._atexit_hook)
            self._atexit_registered = True

    def _release_at_exit(self) -> None:
        """进程退出释放钩子：取消未证实停止（_hold_release）时跳过 POST /release。"""
        with self._release_lock:
            hold = self._hold_release
        if hold:
            print(f"[说明] 任务 {self._job_id} 取消未证实停止，"
                  f"退出时跳过释放（调度器对账/兜底排水收尾）")
            return
        self.release()

    def _renew_loop(self) -> None:
        """后台线程：每 renew_interval 秒尽力续租；release() 置停止事件。失败打印一行警告继续。"""
        while not self._stop_event.wait(self._renew_interval):
            try:
                self._client.renew(
                    self._job_id, self._sid, self._instance_id, self._epoch)
            except Exception as e:
                print(f"[警告] 任务 {self._job_id} 续租失败：{e}")

    def release(self) -> None:
        """停续租、停 atexit、clear_default_session_token、尽力 POST /release（幂等，失败仅警告）。

        显式 release 是更高优先级意图：即使 _hold_release 为 True（取消未证实停止），
        显式调用仍允许放行，并清除 hold 标记。
        """
        self._revoke_link()
        with self._release_lock:
            if self._released:
                return
            self._released = True
            self._hold_release = False
        self._stop_event.set()
        if self._renew_thread is not None and self._renew_thread.is_alive():
            self._renew_thread.join(timeout=5.0)
        if self._atexit_registered and self._atexit_hook is not None:
            try:
                atexit.unregister(self._atexit_hook)
            except Exception:
                pass
            self._atexit_registered = False
        clear_default_session_token()
        global _active_session
        if _active_session is self:
            _active_session = None
        try:
            self._client.release(
                self._job_id, self._sid, self._instance_id, self._epoch)
        except Exception as e:
            print(f"[警告] 释放任务占用失败（job {self._job_id}）：{e}")

    def cancel(self, confirm_timeout: float = 60.0,
               poll_interval: float = 2.0) -> dict:
        """取消任务；**证实停止前不得释放占用**。

        流程：POST cancel → 有界轮询 get_job 等终态（cancelled/completed/failed）
        → 证实停止才 release；超时未证实则置 _hold_release 并保留会话
        （不 release、不清默认令牌、atexit 释放同样跳过），交调度器对账
        与兜底排水收尾。
        """
        try:
            self._client.cancel_job(self._job_id)
        except Exception as e:
            print(f"[警告] 请求取消任务失败（job {self._job_id}）：{e}；继续轮询任务状态")
        terminal = ("cancelled", "completed", "failed")
        attempts = max(1, math.ceil(confirm_timeout / max(poll_interval, 1e-6)))
        last: dict = {}
        try:
            for idx in range(attempts):
                try:
                    last = self._client.get_job(self._job_id)
                except Exception as e:
                    print(f"[警告] 查询任务状态失败（job {self._job_id}）：{e}")
                if isinstance(last, dict) and last.get("status") in terminal:
                    self._revoke_link()
                    self.release()
                    return last
                if idx < attempts - 1:
                    time.sleep(poll_interval)
        except KeyboardInterrupt:
            # 轮询中被中断：同样按未证实处理（保留会话不释放）后原样上抛
            with self._release_lock:
                self._hold_release = True
            self._stop_event.set()
            print("[警告] 取消未证实停止，保留会话不释放（调度器对账/兜底排水收尾）")
            raise
        with self._release_lock:
            self._hold_release = True
        self._stop_event.set()
        print("[警告] 取消未证实停止，保留会话不释放（调度器对账/兜底排水收尾）")
        return last if isinstance(last, dict) else {}

    def confirm(self) -> dict:
        """交付确认（POST /jobs/{job_id}/confirm 四元组）。"""
        return self._client.confirm_delivery(
            self._job_id, self._sid, self._instance_id, self._epoch)


def cancel_active_job() -> None:
    """尽力取消当前活动任务会话（Ctrl+C 处理器调用）；无活动会话静默。

    内部走 session.cancel()：证实停止才释放；未证实则保留会话不释放
    （由调度器对账/兜底排水收尾）。
    """
    session = _active_session
    if session is None:
        return
    try:
        session.cancel()
    except Exception as e:
        print(f"[警告] 取消活动任务失败：{e}")


def confirm_active_delivery() -> None:
    """交付确认（有活动会话时 confirm；无会话/已释放静默跳过；异常上抛由调用方兜）。"""
    session = _active_session
    if session is None or session._released:
        return
    session.confirm()


def declare_batch_task(task_id: str) -> None:
    """登记本任务 task_id 并向调度器上报批量归属（归档前调用；尽力而为）。

    服务端凭 task_ids 区分「整批交付」与「首个子任务归档」，避免首个
    归档被误判为整批完成；无活动会话（--local/未对接入口）静默跳过。
    """
    session = _active_session
    if session is None:
        return
    session.note_task_id(task_id)
    try:
        session.submit_batch()
    except Exception as e:
        print(f"[警告] 批量归属上报失败（job {session.job_id}）：{e}")


def declare_batch_task_ids(task_ids) -> bool:
    """向调度器一次性声明本任务全部 task_id（归档前调用；尽力而为）。

    服务端凭完整集合区分「首个子任务归档」与「整批交付」（批次未声明
    会被保守拒判）；无活动会话（--local/未对接入口）静默跳过并返回 True；
    失败仅打印警告、不阻断归档，返回 False。
    返回：True=已上报或无需上报；False=上报失败。
    """
    session = _active_session
    if session is None:
        return True
    for task_id in task_ids:
        if task_id:
            session.note_task_id(task_id)
    try:
        session.submit_batch()
    except Exception as e:
        print(f"[警告] 批量归属上报失败（job {session.job_id}）：{e}")
        return False
    return True