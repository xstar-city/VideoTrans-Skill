#!/usr/bin/env python3
"""云端两阶段口型对齐 runner（一次性运维脚本，不进管线）。

复用 video_translate._run_lipsync_stage 的全部客户端编排（plan 陈旧判定 /
HD 切片 -frames:v 钉死 / 片段幂等 / 失败重试 / 带 logo 装配），只把
RemoteScriptClient 的 HTTP 传输换成 SSH 传输（compshare instance ssh/cp）：

    本地客户端编排 ──SSH──> tbdub-4090 节点
      run("lipsync_stage.py", ...)  →  docker run --rm --network host
          TBDub 镜像一次性容器，US3 挂载 VideoTrans 服务端/Common/Shared
          代码（零拷贝，红线：US3 唯一真相源），cwd = 节点本地 workspace
      upload/download               →  instance cp（任务数据落节点本地盘）

节点侧准备（自动）：开机 → 清缓存刷新 us3fs → compose 重建 tbdub-service
（加载批次四两阶段端点）→ 装看门狗（硬上限 3h / 空闲 25min 自动 poweroff，
编排会话死亡也不留孤儿 GPU 任务）→ 上传任务数据 tar。

收尾纪律：无论成败 finally 里 instance stop 并核实 Stopped。

用法（cwd 必须在 对外客户端/）：
    python Tools/cloud_lipsync_runner.py [--video <1.mp4路径>] [--lang zh]
                                         [--instance uhost-1xpccpxv47u2]
                                         [--lipsync-full-res]
                                         [--skip-boot] [--no-stop]
"""
from __future__ import annotations

import argparse
import base64
import json
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

_CLIENT_DIR = Path(__file__).resolve().parent.parent
if str(_CLIENT_DIR) not in sys.path:
    sys.path.insert(0, str(_CLIENT_DIR))

import lipsync_units as lsu  # noqa: E402
import remote_client  # noqa: E402
import video_translate as vt  # noqa: E402
from audio_translate import _compute_dest_dir, _load_task_id  # noqa: E402

COMPSHARE = r"D:\ProgramData\venvs\compshare\Scripts\compshare.exe"
DEFAULT_INSTANCE = "uhost-1xpccpxv47u2"  # tbdub-4090（cn-wlcb-01，存量复用）
DEFAULT_VIDEO = Path(
    r"E:\工作区\文章\微博\素材库\aihot观点视频\2026-11-09_60Minutes\1.mp4")

# 节点侧路径约定（TBDub 云端部署形态，见 OV《分轨驱动口型同步算法立法》）
NODE_WS_ROOT = "/workspace/tbdub-outputs/vt-workspace"  # 任务数据本地盘
NODE_OUT_DIR = "/workspace/tbdub-outputs"
US3_SERVER = "/mnt/us3/VideoTrans/VideoTrans"
US3_COMMON = "/mnt/us3/VideoTrans/Common"
US3_SHARED = "/mnt/us3/Shared"
DRIVER_NAME = "vt-lipsync-driver"
# pgrep/pkill 自匹配防线：轮询 shell 自身 cmdline 含模式串，[-] 断字面匹配
DRIVER_PGREP = "vt-lipsync[-]driver"

_OUT_MARK = "@@VT_OUT@@"
_END_MARK = "@@VT_END@@"


def log(msg: str) -> None:
    print(f"[runner] {msg}", flush=True)


def _compshare_json(args: list[str], timeout: float = 900) -> dict:
    """跑 compshare --json 子命令，返回解析后的信封（ok=False 抛异常）。"""
    proc = subprocess.run(
        [COMPSHARE, "--json", *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)
    try:
        env = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(
            f"compshare 输出非 JSON（exit={proc.returncode}）: "
            f"{proc.stdout[:500]} | {proc.stderr[:500]}")
    if not env.get("ok"):
        raise RuntimeError(f"compshare 失败: {env.get('error')}")
    return env.get("data") or {}


class SshRemoteClient:
    """RemoteScriptClient 的 SSH 替身：只实现口型编排用到的接口面。

    run/wait 语义对齐 HTTP 版：run 提交后台任务立即返回，wait 活跃度超时
    （900s 无新输出才判超时），增量 stdout 经 on_progress 回显。
    """

    # 节点元数据放类级：_run_lipsync_stage 内部会新建 client 实例，
    # prepare_node 探测的镜像/uid 必须跨实例共享
    _image: str | None = None
    _uid_gid: str | None = None

    def __init__(self, base_url: str, *a, **kw):
        # base_url 形如 "ssh:uhost-xxxx"
        self.instance = base_url.split(":", 1)[1]
        self._offset: dict[str, int] = {}
        self._lines: dict[str, int] = {}

    # ── 底层传输 ──────────────────────────────────────────

    def ssh(self, cmd: str, timeout: float = 180) -> str:
        """远端执行 sh 命令，返回标记之间的纯载荷（屏蔽 CLI 横幅噪声）。"""
        wrapped = (f"echo {_OUT_MARK}; {cmd}; rc=$?; echo; echo {_END_MARK}$rc; "
                   f"exit $rc")
        proc = subprocess.run(
            [COMPSHARE, "instance", "ssh", self.instance, "--",
             "sh", "-lc", wrapped],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout)
        out = proc.stdout
        if _OUT_MARK not in out or _END_MARK not in out:
            raise RuntimeError(
                f"SSH 执行异常（exit={proc.returncode}）: "
                f"{out[:300]} | {proc.stderr[:300]}")
        payload = out.split(_OUT_MARK, 1)[1].rsplit(_END_MARK, 1)[0]
        rc_str = out.rsplit(_END_MARK, 1)[1].strip().splitlines()[0]
        if rc_str.strip() != "0":
            raise RuntimeError(
                f"远端命令失败 rc={rc_str}: {cmd[:200]}\n{payload[:800]}")
        return payload.strip("\n")

    def cp(self, local: str, remote: str, *, upload: bool,
           timeout: float = 1200) -> None:
        if upload:
            args = ["instance", "cp", self.instance, local, ":" + remote]
        else:
            args = ["instance", "cp", self.instance, ":" + remote, local]
        _compshare_json(args, timeout=timeout)

    def _ws(self, task_id: str) -> str:
        return f"{NODE_WS_ROOT}/{task_id}"

    # ── RemoteScriptClient 接口面 ─────────────────────────

    def upload(self, file_path, task_id: str = None, dest_path: str = None,
               **kw) -> dict:
        local = Path(file_path)
        remote = f"{self._ws(task_id)}/{dest_path}"
        parent = remote.rsplit("/", 1)[0]
        self.ssh(f"mkdir -p {shlex.quote(parent)}")
        # 内容级幂等：md5 一致免传（plan 复用刷新 / HD 切片重传都受益）
        local_md5 = lsu.compute_file_md5(local)
        remote_md5 = self.ssh(
            f"md5sum {shlex.quote(remote)} 2>/dev/null | cut -d' ' -f1 || true")
        if remote_md5.strip() == local_md5:
            return {"skipped": True}
        self.cp(str(local), remote, upload=True)
        return {"uploaded": True}

    def download(self, task_id: str, remote_path: str, local_path=None,
                 **kw) -> dict:
        local = Path(local_path)
        local.parent.mkdir(parents=True, exist_ok=True)
        remote = f"{self._ws(task_id)}/{remote_path}"
        self.cp(str(local), remote, upload=False)
        if not local.is_file() or local.stat().st_size == 0:
            raise RuntimeError(f"下载后文件缺失或为空: {local}")
        return {"downloaded": True}

    def delete_files(self, task_id: str, paths: list[str], **kw) -> dict:
        for p in paths:
            if ".." in Path(p).parts:
                raise ValueError(f"非法远端路径: {p}")
        quoted = " ".join(shlex.quote(p) for p in paths)
        self.ssh(f"cd {shlex.quote(self._ws(task_id))} && rm -f -- {quoted}")
        return {"deleted": len(paths)}

    def run(self, script: str, args: list[str] = [], task_id: str = None,
            **kw) -> dict:
        if script != "lipsync_stage.py":
            raise RuntimeError(f"本 runner 只支持 lipsync_stage.py: {script}")
        if self._image is None or self._uid_gid is None:
            raise RuntimeError("runner 未完成节点准备（镜像/uid 未探测）")
        ws = self._ws(task_id)
        quoted_args = " ".join(shlex.quote(str(a)) for a in args)
        # 一次性驱动容器：host 网络直连 localhost:8208/tbdub；代码全 US3
        # 只读挂载；workspace 本地盘 rw；--user 对齐 ubuntu 防 root 属主残留
        cmd_script = f"""#!/bin/sh
cd {shlex.quote(ws)} || exit 90
sudo -n docker run --rm --name {DRIVER_NAME} --network host \\
  --user {self._uid_gid} \\
  -v {US3_SERVER}:/vt-server:ro \\
  -v {US3_COMMON}:/vt-common:ro \\
  -v {US3_SHARED}:/vt/Shared:ro \\
  -v {shlex.quote(ws)}:/work -w /work \\
  -e PYTHONPATH=/vt-server:/vt-common/src:/vt \\
  -e GRADIO_TEMP_DIR=/tmp/gradio_client -e XDG_RUNTIME_DIR=/tmp \\
  -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONUNBUFFERED=1 \\
  {self._image} python /vt-server/lipsync_stage.py {quoted_args}
echo $? > {shlex.quote(ws)}/.lipsync.rc
"""
        with tempfile.NamedTemporaryFile(
                "w", suffix=".sh", delete=False, encoding="utf-8",
                newline="\n") as f:
            f.write(cmd_script)
            tmp = f.name
        try:
            self.ssh(f"rm -f {shlex.quote(ws)}/.lipsync.rc "
                     f"{shlex.quote(ws)}/.lipsync.log")
            self.cp(tmp, f"{ws}/.lipsync_cmd.sh", upload=True)
        finally:
            Path(tmp).unlink(missing_ok=True)
        self.ssh(f"cd {shlex.quote(ws)} && "
                 f"nohup setsid sh .lipsync_cmd.sh > .lipsync.log 2>&1 "
                 f"< /dev/null & echo started")
        self._offset[task_id] = 0
        self._lines[task_id] = 0
        return {"status": "running"}

    def wait(self, task_id: str, poll_interval: float = 2.0,
             timeout: float = 900.0, network_retry_seconds: float = 120.0,
             on_progress=None) -> dict:
        ws = self._ws(task_id)
        last_activity = time.time()
        net_fail_start: float | None = None
        while True:
            try:
                offset = self._offset.get(task_id, 0)
                # base64 回传保证字节偏移精确（中文日志多字节不可按字符数）
                raw = self.ssh(
                    f"tail -c +{offset + 1} {shlex.quote(ws)}/.lipsync.log "
                    f"2>/dev/null | head -c 65536 | base64 -w0; "
                    f"echo; echo RC; cat {shlex.quote(ws)}/.lipsync.rc "
                    f"2>/dev/null || true; echo; echo ALIVE; "
                    f"pgrep -f 'docker run --rm --name {DRIVER_PGREP}' "
                    f">/dev/null && echo 1 || echo 0",
                    timeout=120)
                net_fail_start = None
            except KeyboardInterrupt:
                raise
            except Exception as e:
                now = time.time()
                if net_fail_start is None:
                    net_fail_start = now
                if now - net_fail_start > network_retry_seconds:
                    raise TimeoutError(f"节点 SSH 持续不通: {e}")
                print(f"  [警告] SSH 瞬时失败，重试中: {str(e)[:150]}")
                time.sleep(poll_interval)
                continue

            b64_part, _, rest = raw.partition("\nRC\n")
            chunk = base64.b64decode(b64_part.strip() or "")
            rc_part, _, alive_part = rest.partition("\nALIVE\n")
            rc_str = rc_part.strip()
            alive = alive_part.strip() == "1"

            if chunk:
                self._offset[task_id] = offset + len(chunk)
                text = chunk.decode("utf-8", errors="replace")
                self._lines[task_id] = self._lines.get(task_id, 0) + \
                    text.count("\n")
                last_activity = time.time()
                if on_progress:
                    on_progress({"stdout": text,
                                 "total_lines": self._lines[task_id]})

            if rc_str:
                rc = int(rc_str)
                # rc 已落盘：把剩余日志读完再返回（一次最多 64KB，循环排空）
                if len(chunk) >= 65536:
                    continue
                return {"status": "done" if rc == 0 else "failed",
                        "return_code": rc}

            if not alive and not chunk:
                # 进程不在且无 rc：启动即炸（docker run 失败等），宽限 30s
                if time.time() - last_activity > 30:
                    return {"status": "failed", "return_code": -1,
                            "error": "驱动进程消失且无退出码"}
            if time.time() - last_activity > timeout:
                raise TimeoutError(f"任务 {task_id} 已 {timeout:.0f}s 无新输出")
            time.sleep(poll_interval)

    def cancel(self, task_id: str) -> dict:
        try:
            # 分两次：docker kill 段含字面容器名，与 pkill 同串会自匹配
            self.ssh(f"sudo -n docker kill {DRIVER_NAME} 2>/dev/null; true")
            self.ssh(f"pkill -f 'docker run --rm --name {DRIVER_PGREP}' "
                     f"2>/dev/null; true")
        except Exception as e:
            print(f"  [警告] 远端取消失败: {e}")
        return {"cancelled": True}


# ── 节点准备 ──────────────────────────────────────────────

def boot_instance(instance: str) -> None:
    data = _compshare_json(["instance", "show", instance, "--status"])
    state = json.dumps(data)
    if '"Running"' in state:
        log(f"实例 {instance} 已在 Running")
        return
    log(f"启动实例 {instance}（抢卡重试最多 15 轮 × 60s）...")
    for attempt in range(1, 16):
        try:
            _compshare_json(["instance", "start", instance, "--timeout", "600"],
                            timeout=660)
            break
        except Exception as e:
            log(f"第 {attempt} 次启动失败: {str(e)[:200]}")
            if attempt == 15:
                raise
            time.sleep(60)
    _compshare_json(["instance", "wait", instance, "--state", "Running",
                     "--timeout", "600"], timeout=660)
    log("实例已 Running")


def wait_ssh(client: SshRemoteClient) -> None:
    log("等待 sshd 就绪 ...")
    deadline = time.time() + 300
    while time.time() < deadline:
        try:
            client.ssh("echo ok", timeout=60)
            return
        except Exception:
            time.sleep(10)
    raise RuntimeError("sshd 300s 未就绪")


def prepare_node(client: SshRemoteClient) -> None:
    # 1) 探测 TBDub 服务容器形态（镜像 tag + compose 文件组合 + 工作目录）
    #    整份 inspect JSON 回传本地解析，避开远端 --format 模板的引号地狱
    info = client.ssh("sudo -n docker inspect tbdub-service", timeout=120)
    meta = json.loads(info)[0]
    image = meta["Config"]["Image"]
    labels = meta["Config"].get("Labels") or {}
    config_files = labels.get("com.docker.compose.project.config_files", "")
    working_dir = labels.get("com.docker.compose.project.working_dir", "")
    if not image or not config_files or not working_dir:
        raise RuntimeError(
            f"tbdub-service compose 元数据不全: {image=} {config_files=} "
            f"{working_dir=}")
    client._image = image
    client._uid_gid = client.ssh("echo $(id -u):$(id -g)").strip()
    SshRemoteClient._image = client._image
    SshRemoteClient._uid_gid = client._uid_gid
    log(f"TBDub 镜像: {image}；compose: {config_files}；uid:gid={client._uid_gid}")

    # 2) 清缓存式刷新 us3fs（restart 不清磁盘缓存，红线正解三步）。
    #    先停 TBDub 容器释放 bind 挂载，否则 systemctl stop 卡 EBUSY
    log("刷新 us3fs（停容器 → stop → 清 /tmp/us3fs_cache → start）...")
    client.ssh("sudo -n docker stop tbdub-service 2>/dev/null; true",
               timeout=180)
    client.ssh("sudo -n systemctl stop us3fs-xstar && "
               "sudo -n rm -rf /tmp/us3fs_cache && "
               "sudo -n systemctl start us3fs-xstar", timeout=300)
    time.sleep(8)
    # 预热 US3FS 目录缓存（生产 compose 同款）：readdir 懒加载，不预热则
    # python import 扫包时深层目录不可见（Shared.Audio.TTS 实测炸过）
    log("预热 US3FS 目录缓存（find 遍历）...")
    client.ssh(f"find /mnt/us3/Shared {US3_SERVER} {US3_COMMON} "
               f"-type f -name '*.py' > /dev/null 2>&1; true", timeout=300)
    # 3) 验证新代码可见（批次四两阶段端点 + 服务端两阶段执行器 + 关键深层文件）
    check = client.ssh(
        f"grep -c multitrack_analyze /mnt/us3/TBDub/app.py; "
        f"grep -c multitrack_generate_segment {US3_SERVER}/lipsync_stage.py; "
        f"test -d {US3_COMMON}/src/Common && echo common-ok; "
        f"test -f {US3_SHARED}/Gradio/gradio_client_utils.py && echo shared-ok; "
        f"test -f {US3_SHARED}/Audio/TTS/Client/client_config.py && echo tts-ok")
    lines = check.strip().splitlines()
    if len(lines) < 5 or not lines[0].isdigit() or int(lines[0]) < 1 or \
            not lines[1].isdigit() or int(lines[1]) < 1 or \
            "common-ok" not in check or "shared-ok" not in check or \
            "tts-ok" not in check:
        raise RuntimeError(f"US3 新代码不可见（刷新/预热失败?）: {check}")
    log("US3 两阶段新代码已可见")

    # 4) 重建 TBDub 容器（bind 引用旧挂载实例，us3fs 重挂后必须重建）
    log("compose 重建 tbdub-service ...")
    f_args = " ".join(f"-f {shlex.quote(p)}" for p in config_files.split(","))
    client.ssh(f"cd {shlex.quote(working_dir)} && "
               f"sudo -n docker compose {f_args} up -d --force-recreate",
               timeout=600)
    deadline = time.time() + 300
    while time.time() < deadline:
        try:
            code = client.ssh(
                "curl -s -o /dev/null -w '%{http_code}' "
                "http://127.0.0.1:8208/tbdub/ || true")
            if code.strip() == "200":
                break
        except Exception:
            pass
        time.sleep(10)
    else:
        raise RuntimeError("TBDub 服务 300s 未就绪（8208 非 200）")
    # 端点注册验证：gradio config 里应出现两阶段具名端点
    cfg = client.ssh("curl -s http://127.0.0.1:8208/tbdub/config | "
                     "grep -o multitrack_analyze | head -1 || true")
    if "multitrack_analyze" not in cfg:
        raise RuntimeError("TBDub 未注册 multitrack_analyze（旧代码仍在跑?）")
    log("TBDub 两阶段端点已注册")

    # 4b) 驱动容器 import 冒烟：与正式 run 同款挂载/PYTHONPATH，
    #     analyze 前暴露 import 链问题（不浪费 GPU 轮次）
    smoke = client.ssh(
        f"sudo -n docker run --rm --network host "
        f"-v {US3_SERVER}:/vt-server:ro -v {US3_COMMON}:/vt-common:ro "
        f"-v {US3_SHARED}:/vt/Shared:ro "
        f"-e PYTHONPATH=/vt-server:/vt-common/src:/vt "
        f"-e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp "
        f"{image} python -c \"import lipsync_stage; print('import-ok')\"",
        timeout=300)
    if "import-ok" not in smoke:
        raise RuntimeError(f"驱动容器 import 冒烟失败: {smoke[:800]}")
    log("驱动容器 import 冒烟通过")

    # 5) 看门狗：硬上限 3h；驱动容器连续缺席 25min 即 poweroff（孤儿兜底）
    watchdog = f"""#!/bin/sh
# 口型跑批看门狗：编排会话死亡也不留孤儿 GPU 任务（报告已随 run 落盘）
start=$(date +%s)
idle=0
while true; do
  sleep 60
  now=$(date +%s)
  if [ $((now - start)) -gt 10800 ]; then
    echo "$(date) 硬上限 3h 到，poweroff"
    sudo -n poweroff
  fi
  if sudo -n docker ps --format '{{{{.Names}}}}' | grep -q {DRIVER_NAME}; then
    idle=0
  else
    idle=$((idle + 60))
  fi
  if [ $idle -gt 1500 ]; then
    echo "$(date) 驱动容器缺席 25min，poweroff"
    sudo -n poweroff
  fi
done
"""
    with tempfile.NamedTemporaryFile(
            "w", suffix=".sh", delete=False, encoding="utf-8",
            newline="\n") as f:
        f.write(watchdog)
        tmp = f.name
    try:
        client.cp(tmp, f"{NODE_OUT_DIR}/vt-watchdog.sh", upload=True)
    finally:
        Path(tmp).unlink(missing_ok=True)
    # pkill 与启动必须分两次 SSH：同一条命令行里若含字面 vt-watchdog.sh
    # （启动段），pkill -f 会匹配并杀掉承载命令的 shell 自身
    client.ssh("pkill -f 'vt-watchdog[.]sh' 2>/dev/null; true")
    client.ssh(f"cd {NODE_OUT_DIR} && "
               f"nohup setsid sh vt-watchdog.sh > vt-watchdog.log 2>&1 "
               f"< /dev/null & echo watchdog-started")
    log("看门狗已装（3h 硬上限 / 25min 空闲自动关机）")


def upload_task_data(client: SshRemoteClient, video: Path, task_id: str,
                     dest_dir: str, lang_dir_name: str) -> None:
    """任务数据 tar 一次上传：ASR 句窗 txt + 原声分句 + 目标语言 TTS 分句。"""
    segments = video.parent / "segments"
    ws_dest = f"{NODE_WS_ROOT}/{task_id}/{dest_dir}"
    client.ssh(f"mkdir -p {shlex.quote(ws_dest)} && "
               f"sudo -n chown -R ubuntu:ubuntu {NODE_WS_ROOT} 2>/dev/null; "
               f"true")
    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as f:
        tar_path = Path(f.name)
    try:
        n = 0
        with tarfile.open(tar_path, "w:gz") as tar:
            for pattern in ("ASR/*.txt", "*.mp3", f"{lang_dir_name}/*.mp3"):
                for p in sorted(segments.glob(pattern)):
                    if p.is_file():
                        tar.add(p, arcname=f"segments/{p.relative_to(segments)}")
                        n += 1
        size_mb = tar_path.stat().st_size / 1048576
        log(f"上传任务数据 {n} 文件（{size_mb:.1f} MB）...")
        client.cp(str(tar_path), f"{ws_dest}/vt-data.tar.gz", upload=True)
    finally:
        tar_path.unlink(missing_ok=True)
    client.ssh(f"cd {shlex.quote(ws_dest)} && tar xzf vt-data.tar.gz && "
               f"rm -f vt-data.tar.gz && echo extracted")
    log("任务数据已就位")


def stop_instance(instance: str) -> None:
    log(f"收尾：停机 {instance} ...")
    for attempt in (1, 2):
        try:
            _compshare_json(["instance", "stop", instance, "--yes",
                             "--timeout", "600"], timeout=660)
            data = _compshare_json(["instance", "show", instance, "--status"])
            if '"Stopped"' in json.dumps(data):
                log("实例已 Stopped（计费停止）")
                return
            log(f"停机后状态未确认 Stopped: {json.dumps(data)[:200]}")
        except Exception as e:
            log(f"第 {attempt} 次停机失败: {str(e)[:200]}")
        time.sleep(15)
    log("[严重警告] 实例停机未确认！看门狗会 poweroff，但请人工核实计费状态")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--video", default=str(DEFAULT_VIDEO))
    parser.add_argument("--lang", default="zh")
    parser.add_argument("--instance", default=DEFAULT_INSTANCE)
    parser.add_argument("--lipsync-full-res", action="store_true",
                        help="保留原分辨率（默认交付分辨率长边 ≤1920，OOM 修复自动生效）")
    parser.add_argument("--skip-boot", action="store_true",
                        help="实例已 Running 且节点已准备时跳过（调试续跑用）")
    parser.add_argument("--no-stop", action="store_true",
                        help="跑完不停机（调试用；看门狗仍会兜底关机）")
    args = parser.parse_args()

    video = Path(args.video).resolve()
    segments = video.parent / "segments"
    task_id = _load_task_id(video, task_id_dir=video.parent)
    if not task_id:
        log(f"[错误] 缺 .vt_task_id: {video.parent}")
        return 2
    dest_dir = _compute_dest_dir(video)
    lang_dir_name = vt.get_language_dir_name(args.lang)
    out_video = vt.build_translated_output_path(video, video, args.lang)
    lipsync_out = vt.build_lipsync_output_path(out_video)
    final_audio = segments / lang_dir_name / "final.mp3"
    logo_png = vt.BRAND_LOGO_PATH if vt.BRAND_LOGO_PATH.is_file() else None
    for required in (video, out_video, final_audio, segments / "ASR"):
        if not required.exists():
            log(f"[错误] 缺少输入: {required}")
            return 2
    if logo_png is None:
        log(f"[警告] 品牌 logo 资产缺失，本次不打标: {vt.BRAND_LOGO_PATH}")
    log(f"任务 {task_id} | {video.name} → {lipsync_out.name} | "
        f"实例 {args.instance}")

    client = SshRemoteClient(f"ssh:{args.instance}")
    boot_ok = False
    exit_code = 1
    try:
        if not args.skip_boot:
            boot_instance(args.instance)
        boot_ok = True
        wait_ssh(client)
        if not args.skip_boot:
            prepare_node(client)
            upload_task_data(client, video, task_id, dest_dir, lang_dir_name)
        else:
            # 续跑路径也要探测镜像/uid（run 依赖）
            meta = json.loads(client.ssh(
                "sudo -n docker inspect tbdub-service", timeout=120))[0]
            SshRemoteClient._image = meta["Config"]["Image"]
            SshRemoteClient._uid_gid = client.ssh(
                "echo $(id -u):$(id -g)").strip()

        # 传输层替换：编排逻辑 100% 复用正式客户端
        remote_client.RemoteScriptClient = SshRemoteClient
        t0 = time.time()
        vt._run_lipsync_stage(
            {video: {}}, [], [args.lang], f"ssh:{args.instance}",
            task_id_dir=video.parent,
            keep_server_files=True,      # -k 调试纪律：节点产物留档
            lipsync_full_rerun=False,
            lipsync_full_res=args.lipsync_full_res,
            logo_png=logo_png, logo_corner="auto",
            logo_hold=60.0, logo_fade=1.0, logo_rest=2.0, logo_pop=True,
            use_gpu=False)
        elapsed = time.time() - t0
        if lipsync_out.is_file():
            log(f"口型成片已产出: {lipsync_out} "
                f"（{lipsync_out.stat().st_size / 1048576:.1f} MB，"
                f"口型阶段耗时 {elapsed / 60:.1f} min）")
            exit_code = 0
        else:
            log(f"[错误] 口型成片未产出: {lipsync_out}")
    except KeyboardInterrupt:
        log("用户中断")
        exit_code = 130
    finally:
        if boot_ok and not args.no_stop:
            stop_instance(args.instance)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())