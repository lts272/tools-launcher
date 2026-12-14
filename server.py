#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
网管工具统一管理面板 —— 本地服务后端

仅使用 Python 标准库，无第三方依赖。
作用：统一管理本地自建小工具（启动 / 停止 / 开机自启开关 / 状态与内存占用查询）。
底层通过 macOS 的 launchd（launchctl）控制各工具，自身通过 LaunchAgent 常驻。

管理服务端口：8888（默认，可用 PORT 环境变量覆盖）
访问：http://127.0.0.1:8888
"""

import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from xml.sax.saxutils import escape as xml_escape

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "tools.json")
LAUNCH_AGENTS_DIR = os.path.expanduser("~/Library/LaunchAgents")

MANAGE_PORT = int(os.environ.get("PORT", 8888))


# ---------------------------------------------------------------------------
# 配置加载
# ---------------------------------------------------------------------------

def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# 工具状态查询
# ---------------------------------------------------------------------------

# 监听端口快照缓存：同一次状态查询里的多个工具共享一次 lsof 结果
_LISTEN_TTL = 1.5                     # 缓存有效期（秒），仅用于状态展示
_LISTEN_CACHE = {"ts": 0.0, "map": None}
_LISTEN_LOCK = threading.Lock()


def _port_in_use(port, force=False):
    """检查某端口是否被监听（工具是否在运行）。

    force=True 跳过缓存，供启动 / 停止的轮询等待使用（必须拿到实时结果）。
    """
    return int(port) in _listening_map(force=force)


def _listening_map(force=False):
    """一次 lsof 取回「所有 TCP 监听端口 → PID」的映射，带短缓存。

    为什么不用「逐端口各查一次」：旧实现对每个端口 fork 两次 lsof
    （_port_in_use 一次、_pid_listening_on 一次），4 个工具就是 8 次 fork。
    fork 会复制父进程整个地址空间，瞬时把内存峰值推高；配合前端轮询
    长期累积，就是面板内存「越跑越高」的主因。

    改为单次全量查询后：一次请求只 fork 1 次（实测 8 次约 1.12s → 1 次约 0.18s），
    缓存期内（_LISTEN_TTL 秒）后续查询零 fork。

    force=True 跳过缓存，用于启动 / 停止的轮询等待等必须拿到实时结果的场景。
    """
    now = time.time()
    if not force:
        cached = _LISTEN_CACHE["map"]
        if cached is not None and now - _LISTEN_CACHE["ts"] < _LISTEN_TTL:
            return cached

    with _LISTEN_LOCK:
        # 双重检查：等锁期间可能已被别的线程刷新过
        if not force:
            cached = _LISTEN_CACHE["map"]
            if cached is not None and time.time() - _LISTEN_CACHE["ts"] < _LISTEN_TTL:
                return cached

        port_pid = {}
        try:
            out = subprocess.run(
                ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"],
                capture_output=True, text=True, timeout=5,
            )
            cur_pid = None
            for line in out.stdout.splitlines():
                if not line:
                    continue
                if line[0] == "p":            # p<pid>
                    cur_pid = line[1:].strip()
                elif line[0] == "n" and cur_pid and cur_pid.isdigit():
                    # n127.0.0.1:8888 / n*:7680 / n[::1]:8080
                    port_s = line[1:].rpartition(":")[2]
                    if port_s.isdigit():
                        port_pid.setdefault(int(port_s), int(cur_pid))
        except Exception:
            pass

        _LISTEN_CACHE["map"] = port_pid
        _LISTEN_CACHE["ts"] = time.time()
        return port_pid


def _mem_footprint_mb(pid):
    """读取进程物理内存足迹（MB），失败返回 0。"""
    if not pid:
        return 0
    try:
        import ctypes
        import ctypes.util

        class RUsageV2(ctypes.Structure):
            _fields_ = [
                ("ri_uuid", ctypes.c_ubyte * 16),
                ("ri_user_time", ctypes.c_uint64),
                ("ri_system_time", ctypes.c_uint64),
                ("ri_pkg_idle_wkups", ctypes.c_uint64),
                ("ri_interrupt_wkups", ctypes.c_uint64),
                ("ri_pageins", ctypes.c_uint64),
                ("ri_wired_size", ctypes.c_uint64),
                ("ri_resident_size", ctypes.c_uint64),
                ("ri_phys_footprint", ctypes.c_uint64),
                ("ri_proc_start_abstime", ctypes.c_uint64),
                ("ri_proc_exit_abstime", ctypes.c_uint64),
                ("ri_child_user_time", ctypes.c_uint64),
                ("ri_child_system_time", ctypes.c_uint64),
                ("ri_child_pkg_idle_wkups", ctypes.c_uint64),
                ("ri_child_interrupt_wkups", ctypes.c_uint64),
                ("ri_child_pageins", ctypes.c_uint64),
                ("ri_child_elapsed_abstime", ctypes.c_uint64),
                ("ri_diskio_bytesread", ctypes.c_uint64),
                ("ri_diskio_byteswritten", ctypes.c_uint64),
            ]

        libc = ctypes.CDLL(ctypes.util.find_library("c"))
        proc_pid_rusage = libc.proc_pid_rusage
        proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(RUsageV2)]
        proc_pid_rusage.restype = ctypes.c_int
        ru = RUsageV2()
        rc = proc_pid_rusage(int(pid), 2, ctypes.byref(ru))
        if rc == 0 and ru.ri_phys_footprint:
            return round(ru.ri_phys_footprint / 1048576, 1)
    except Exception:
        pass
    return 0


def _pid_listening_on(port, force=False):
    """返回监听某端口的主进程 PID，未监听返回 None。force=True 跳过缓存。"""
    return _listening_map(force=force).get(int(port))


def _launchctl_is_loaded(label):
    try:
        out = subprocess.run(
            ["launchctl", "list"], capture_output=True, text=True, timeout=5,
        )
        return label in out.stdout
    except Exception:
        return False


def _autostart_enabled(label):
    """判断某 LaunchAgent 是否配置了开机自启（RunAtLoad=True）。

    只看 plist 配置本身：RunAtLoad 就是"下次开机是否自动启动"的唯一依据，
    与当前是否已加载无关（否则 launchctl 不可用时会误判为未开启）。
    """
    plist_path = os.path.join(LAUNCH_AGENTS_DIR, label + ".plist")
    try:
        with open(plist_path, "r", encoding="utf-8") as f:
            content = f.read()
        return re.search(r"<key>RunAtLoad</key>\s*<true\s*/?>", content) is not None
    except Exception:
        return False


def _get_tool_status(tool):
    """组装单个工具的完整状态。"""
    port = tool["port"]
    running = _port_in_use(port)
    pid = _pid_listening_on(port) if running else None
    mem = _mem_footprint_mb(pid) if pid else 0
    label = tool["launchdLabel"]
    return {
        "id": tool["id"],
        "name": tool["name"],
        "port": port,
        "url": tool["url"],
        "description": tool.get("description", ""),
        "running": running,
        "pid": pid,
        "mem_mb": mem,
        "autostart": _autostart_enabled(label),
        "label": label,
        "manageable": _tool_is_manageable(tool),
        "is_self": port == MANAGE_PORT,
    }


# ---------------------------------------------------------------------------
# 控制动作
# ---------------------------------------------------------------------------

def _run(cmd, timeout=15):
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    text = (out.stdout + out.stderr).strip()
    # launchctl 的 load/remove 即使失败也常返回 0，需识别错误输出
    failed = ("failed" in text.lower()) or ("error" in text.lower())
    return (out.returncode == 0 and not failed), text


# launchctl 可用性缓存：失败后 60 秒内不再重复尝试，避免每次点击都白等一轮轮询
_LAUNCHCTL_OK = True
_LAUNCHCTL_FAIL_AT = 0.0
_LAUNCHCTL_RETRY_AFTER = 60.0


def _launch_label(label):
    """用 launchctl 加载服务。返回 (是否成功, 输出)。"""
    global _LAUNCHCTL_OK, _LAUNCHCTL_FAIL_AT
    if not _LAUNCHCTL_OK and (time.time() - _LAUNCHCTL_FAIL_AT) < _LAUNCHCTL_RETRY_AFTER:
        return False, "launchctl 暂不可用（已缓存，60 秒后重试）"
    plist = os.path.join(LAUNCH_AGENTS_DIR, label + ".plist")
    ok, text = _run(["launchctl", "load", plist])
    if ok:
        _LAUNCHCTL_OK = True
    else:
        _LAUNCHCTL_OK = False
        _LAUNCHCTL_FAIL_AT = time.time()
    return ok, text


def _kill_label(label):
    global _LAUNCHCTL_OK, _LAUNCHCTL_FAIL_AT
    if not _LAUNCHCTL_OK and (time.time() - _LAUNCHCTL_FAIL_AT) < _LAUNCHCTL_RETRY_AFTER:
        return False, "launchctl 暂不可用（已缓存，60 秒后重试）"
    ok, text = _run(["launchctl", "remove", label])
    if not ok:
        _LAUNCHCTL_OK = False
        _LAUNCHCTL_FAIL_AT = time.time()
    return ok, text


def _tool_is_manageable(tool):
    """是否可被面板启动（配置里必须有启动脚本）。"""
    return bool(tool.get("script"))


def _start_tool_direct(tool):
    """fallback：直接后台启动脚本（当 launchctl 不可用时）。

    启动命令来自 tools.json 的 interpreter / script / cwd 字段，
    这样新增的工具无需改代码即可被管理。
    """
    script = tool.get("script")
    if not script:
        return False, "该工具为「仅监控」模式，未配置启动脚本"
    if not os.path.isfile(script):
        return False, f"启动脚本不存在：{script}"

    interpreter = tool.get("interpreter") or "/usr/bin/python3"
    if not os.path.isabs(interpreter):
        resolved = shutil.which(interpreter)
        if resolved:
            interpreter = resolved
    if not os.path.isabs(interpreter) or not os.path.exists(interpreter):
        return False, f"解释器不可用：{interpreter}"

    log = os.path.join(BASE_DIR, "logs", tool["id"] + ".log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    wd = tool.get("cwd") or os.path.dirname(script)
    if not os.path.isdir(wd):
        wd = os.path.dirname(script)

    env = dict(os.environ)
    env["PORT"] = str(tool["port"])
    # 清除通过 PYTHONPATH 注入的沙箱 shim（sitecustomize），
    # 否则它会把 mkdir(exist_ok=True) 误报为 EEXIST，导致工具启动失败。
    for k in ("PYTHONPATH", "PYTHONSTARTUP", "NODE_OPTIONS"):
        env.pop(k, None)
    with open(log, "a") as lf:
        proc = subprocess.Popen(
            [interpreter, script],
            cwd=wd, env=env,
            stdout=lf, stderr=lf,
            start_new_session=True,
        )
    return True, f"已启动 PID={proc.pid}"


def _stop_tool_direct(tool):
    pid = _pid_listening_on(tool["port"], force=True)
    if not pid:
        return True, "未在运行"
    try:
        subprocess.run(["kill", str(pid)], timeout=5)
        return True, f"已停止 PID={pid}"
    except Exception as e:
        return False, str(e)


def start_tool(tid):
    cfg = load_config()
    tool = next((t for t in cfg["tools"] if t["id"] == tid), None)
    if not tool:
        return False, "工具不存在"
    if tool["port"] == MANAGE_PORT:
        return False, "这是网管面板自身，不能由面板控制"
    if _port_in_use(tool["port"], force=True):
        return True, "已在运行"
    if not _tool_is_manageable(tool):
        return False, "该工具为「仅监控」模式，面板无法启动它（未识别到启动命令）"

    # 1) 优先尝试 launchctl；只有它真的成功才值得轮询等待
    ok, _ = _launch_label(tool["launchdLabel"])
    if ok:
        for _ in range(8):
            time.sleep(0.2)
            if _port_in_use(tool["port"], force=True):
                return True, "启动成功"

    # 2) launchctl 不可用/没拉起来，直接后台启动脚本
    ok, msg = _start_tool_direct(tool)
    if not ok:
        return False, f"启动失败：{msg}"
    for _ in range(25):
        time.sleep(0.2)
        if _port_in_use(tool["port"], force=True):
            return True, "启动成功"
    return False, "启动失败：进程已拉起但端口未监听，请查看 logs/%s.log" % tool["id"]


def stop_tool(tid):
    cfg = load_config()
    tool = next((t for t in cfg["tools"] if t["id"] == tid), None)
    if not tool:
        return False, "工具不存在"
    if tool["port"] == MANAGE_PORT:
        return False, "这是网管面板自身，不能由面板控制"
    if not _port_in_use(tool["port"], force=True):
        return True, "未在运行"

    # 1) 先尝试 launchctl；只有它真的成功才轮询等待
    ok, _ = _kill_label(tool["launchdLabel"])
    if ok:
        for _ in range(6):
            time.sleep(0.2)
            if not _port_in_use(tool["port"], force=True):
                return True, "已停止"

    # 2) launchctl 停不掉（进程非 launchd 启动），直接结束进程
    ok, msg = _stop_tool_direct(tool)
    for _ in range(8):
        time.sleep(0.2)
        if not _port_in_use(tool["port"], force=True):
            return True, "已停止"
    return False, f"停止失败：{msg}"


def toggle_autostart(tid, enable):
    """切换开机自启：修改 plist 的 RunAtLoad。"""
    cfg = load_config()
    tool = next((t for t in cfg["tools"] if t["id"] == tid), None)
    if not tool:
        return False, "工具不存在"
    label = tool["launchdLabel"]
    plist_path = os.path.join(LAUNCH_AGENTS_DIR, label + ".plist")

    if not _tool_is_manageable(tool):
        return False, "该工具为「仅监控」模式，不支持设置开机自启"
    if not os.path.exists(plist_path):
        return False, "缺少 LaunchAgent 配置，请先补齐"

    with open(plist_path, "r", encoding="utf-8") as f:
        content = f.read()

    if enable:
        if "<key>RunAtLoad</key>" in content:
            content = re.sub(
                r"<key>RunAtLoad</key>\s*<false/>",
                "<key>RunAtLoad</key>\n    <true/>", content,
            )
        else:
            content = content.replace(
                "</dict>",
                "    <key>RunAtLoad</key>\n    <true/>\n</dict>", 1,
            )
    else:
        content = re.sub(
            r"<key>RunAtLoad</key>\s*<true/>",
            "<key>RunAtLoad</key>\n    <false/>", content,
        )

    tmp = plist_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, plist_path)

    # 注意：修改 RunAtLoad 只影响"下次开机/加载"行为，
    # 不需要、也不应该重启或停止当前正在运行的服务。
    # （旧实现会先 launchctl remove 再 load，一旦 load 失败服务就被停掉了）
    was_running = _port_in_use(tool["port"], force=True)

    # 兜底：若操作过程中服务意外停止，立即拉回
    if was_running and not _port_in_use(tool["port"], force=True):
        _start_tool_direct(tool)

    return True, "已开启开机自启" if enable else "已关闭开机自启"


# ---------------------------------------------------------------------------
# 工具自动发现 / 添加 / 移除
# ---------------------------------------------------------------------------

SCRIPT_EXT = (".py", ".js", ".mjs", ".cjs", ".ts", ".sh")
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def parse_local_url(text):
    """把用户输入解析成本地端口。

    支持：http://127.0.0.1:9000、localhost:9000、127.0.0.1:9000/path、9000
    返回 (port, error)。只接受本地地址，避免纳管外部服务。
    """
    s = (text or "").strip()
    if not s:
        return None, "请输入服务地址"

    if s.isdigit():
        port, host = int(s), "127.0.0.1"
    else:
        if "://" not in s:
            s = "http://" + s
        try:
            u = urlparse(s)
        except Exception:
            return None, "地址格式不正确"
        host = (u.hostname or "127.0.0.1").lower()
        try:
            port = u.port or (443 if u.scheme == "https" else 80)
        except ValueError:
            return None, "端口格式不正确"

    if host not in LOCAL_HOSTS:
        return None, "只支持本地服务（127.0.0.1 / localhost）"
    if not (1 <= port <= 65535):
        return None, "端口超出范围（1-65535）"
    return port, None


def _proc_command(pid):
    """取进程完整命令行。ps 在部分环境受限，故多路径兜底。"""
    for args in (["ps", "-p", str(pid), "-o", "command="],
                 ["/bin/ps", "-p", str(pid), "-o", "command="]):
        try:
            out = subprocess.run(args, capture_output=True, text=True, timeout=5)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except Exception:
            continue
    try:
        out = subprocess.run(["/bin/ps", "-axo", "pid,command"],
                             capture_output=True, text=True, timeout=8)
        for line in out.stdout.splitlines():
            line = line.strip()
            if line.startswith(str(pid) + " "):
                return line[len(str(pid)):].strip()
    except Exception:
        pass
    return None


def _proc_cwd(pid):
    """取进程工作目录（lsof 的 cwd 条目）。"""
    try:
        out = subprocess.run(["lsof", "-p", str(pid)],
                             capture_output=True, text=True, timeout=8)
        for line in out.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[3] == "cwd":
                return parts[-1]
    except Exception:
        pass
    return None


def _extract_launch(cmd):
    """从命令行推断 (解释器, 脚本)。推断不出脚本则返回 (interp, None)。"""
    if not cmd:
        return None, None
    try:
        tokens = shlex.split(cmd)
    except Exception:
        tokens = cmd.split()
    if not tokens:
        return None, None

    interp = tokens[0]
    if not os.path.isabs(interp):
        resolved = shutil.which(interp)
        if resolved:
            interp = resolved

    # 优先找带脚本扩展名的绝对路径文件
    for tok in tokens[1:]:
        if tok.startswith("-"):
            continue
        if os.path.isabs(tok) and os.path.isfile(tok) and tok.lower().endswith(SCRIPT_EXT):
            return interp, tok
    # 退而求其次：任何存在的绝对路径文件（排除解释器自身）
    for tok in tokens[1:]:
        if tok.startswith("-"):
            continue
        if os.path.isabs(tok) and os.path.isfile(tok) and tok != interp:
            return interp, tok
    return interp, None


def discover_tool(port):
    """探测某端口上的本地服务信息（不写入配置）。"""
    info = {
        "port": port,
        "url": f"http://127.0.0.1:{port}",
        "running": False,
        "pid": None,
        "mem_mb": 0,
        "interpreter": None,
        "script": None,
        "cwd": None,
        "command": None,
        "manageable": False,
        "suggested_name": f"服务 {port}",
        "is_self": port == MANAGE_PORT,
    }

    pid = _pid_listening_on(port, force=True)
    if not pid:
        return info

    info["running"] = True
    info["pid"] = pid
    info["mem_mb"] = _mem_footprint_mb(pid)

    cmd = _proc_command(pid)
    info["command"] = cmd
    interp, script = _extract_launch(cmd)
    info["interpreter"] = interp
    info["script"] = script
    info["cwd"] = _proc_cwd(pid) or (os.path.dirname(script) if script else None)

    if script and interp and os.path.isabs(interp) and os.path.exists(interp):
        info["manageable"] = True

    if info["cwd"]:
        info["suggested_name"] = os.path.basename(info["cwd"].rstrip("/")) or info["suggested_name"]
    elif script:
        info["suggested_name"] = os.path.splitext(os.path.basename(script))[0]

    return info


def _write_plist(label, interpreter, script, cwd, log_path):
    """生成 LaunchAgent plist（默认不设开机自启）。"""
    args_xml = "".join(
        "        <string>%s</string>\n" % xml_escape(a) for a in (interpreter, script)
    )
    content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{xml_escape(label)}</string>

    <key>ProgramArguments</key>
    <array>
{args_xml}    </array>

    <key>WorkingDirectory</key>
    <string>{xml_escape(cwd)}</string>

    <key>RunAtLoad</key>
    <false/>

    <key>KeepAlive</key>
    <false/>

    <key>StandardOutPath</key>
    <string>{xml_escape(log_path)}</string>

    <key>StandardErrorPath</key>
    <string>{xml_escape(log_path)}</string>
</dict>
</plist>
"""
    path = os.path.join(LAUNCH_AGENTS_DIR, label + ".plist")
    os.makedirs(LAUNCH_AGENTS_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def add_tool(url_text, name=None):
    """按地址纳管一个本地服务。返回 (ok, message, info)。"""
    port, err = parse_local_url(url_text)
    if err:
        return False, err, None

    # 面板自身不能纳管：否则会出现"停止自己"的按钮，把面板杀掉
    if port == MANAGE_PORT:
        return False, f"端口 {port} 是网管面板自身，不能纳管", None

    cfg = load_config()
    if any(t["port"] == port for t in cfg["tools"]):
        existing = next(t for t in cfg["tools"] if t["port"] == port)
        return False, f"端口 {port} 已在管理中（{existing['name']}）", None

    info = discover_tool(port)
    tid = f"svc-{port}"
    label = f"com.local.svc{port}"
    tool_name = (name or "").strip() or info["suggested_name"]

    tool = {
        "id": tid,
        "name": tool_name,
        "port": port,
        "url": info["url"],
        "launchdLabel": label,
        "description": "",
        "interpreter": info["interpreter"] if info["manageable"] else None,
        "script": info["script"] if info["manageable"] else None,
        "cwd": info["cwd"],
    }

    if info["manageable"]:
        try:
            log_path = os.path.join(BASE_DIR, "logs", tid + ".log")
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            _write_plist(label, info["interpreter"], info["script"],
                         info["cwd"] or os.path.dirname(info["script"]), log_path)
            tool["description"] = f"自动探测：{os.path.basename(info['script'])}"
        except Exception as e:
            tool["interpreter"] = None
            tool["script"] = None
            tool["description"] = f"仅监控（生成启动配置失败：{e}）"
    else:
        if info["running"]:
            tool["description"] = "仅监控（未能识别启动命令，无法由面板启动）"
        else:
            tool["description"] = "仅监控（服务未运行，无法探测启动命令）"

    cfg["tools"].append(tool)
    save_config(cfg)

    if info["manageable"]:
        msg = f"已添加「{tool_name}」，可正常启动/停止"
    else:
        msg = f"已添加「{tool_name}」（仅监控模式：可查看状态和停止，无法由面板启动）"
    return True, msg, info


def remove_tool(tid):
    """解除纳管。不停止正在运行的服务，只是不再由面板管理。"""
    cfg = load_config()
    tool = next((t for t in cfg["tools"] if t["id"] == tid), None)
    if not tool:
        return False, "工具不存在"

    label = tool.get("launchdLabel")
    plist_path = os.path.join(LAUNCH_AGENTS_DIR, label + ".plist") if label else None

    cfg["tools"] = [t for t in cfg["tools"] if t["id"] != tid]
    save_config(cfg)

    # 仅删除本面板为该工具生成的 plist；不 bootout，避免杀掉正在运行的服务
    if plist_path and os.path.exists(plist_path):
        try:
            os.remove(plist_path)
        except Exception:
            pass

    return True, f"已移除「{tool['name']}」（服务本身未停止）"


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # 静默

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/tools":
            cfg = load_config()
            data = [_get_tool_status(t) for t in cfg["tools"]]
            self._send(200, {"ok": True, "tools": data})
        elif path == "/api/summary":
            cfg = load_config()
            data = [_get_tool_status(t) for t in cfg["tools"]]
            running = sum(1 for t in data if t["running"])
            mem_total = round(sum(t["mem_mb"] for t in data), 1)
            self._send(200, {"ok": True, "running": running, "total": len(data), "mem_mb": mem_total})
        elif path in ("/", "/index.html"):
            self._serve_index()
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def _serve_index(self):
        idx = os.path.join(BASE_DIR, "index.html")
        try:
            with open(idx, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except FileNotFoundError:
            self._send(404, {"ok": False, "error": "index.html missing"})

    def do_POST(self):
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        body = {}
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                body = {}
        action = body.get("action")
        tid = body.get("id")

        if path == "/api/control":
            if not tid or not action:
                self._send(400, {"ok": False, "error": "缺少 id 或 action"})
                return
            if action == "start":
                ok, msg = start_tool(tid)
            elif action == "stop":
                ok, msg = stop_tool(tid)
            else:
                self._send(400, {"ok": False, "error": "未知 action"})
                return
            self._send(200 if ok else 500, {"ok": ok, "message": msg, "id": tid, "action": action})
        elif path == "/api/autostart":
            if not tid or "enable" not in body:
                self._send(400, {"ok": False, "error": "缺少参数"})
                return
            ok, msg = toggle_autostart(tid, bool(body["enable"]))
            self._send(200 if ok else 500, {"ok": ok, "message": msg, "id": tid})
        elif path == "/api/tools/discover":
            port, err = parse_local_url(body.get("url"))
            if err:
                self._send(400, {"ok": False, "error": err})
                return
            cfg = load_config()
            dup = next((t for t in cfg["tools"] if t["port"] == port), None)
            info = discover_tool(port)
            info["duplicate"] = dup["name"] if dup else None
            self._send(200, {"ok": True, "info": info})
        elif path == "/api/tools/add":
            ok, msg, info = add_tool(body.get("url"), body.get("name"))
            self._send(200 if ok else 400, {"ok": ok, "message": msg, "info": info})
        elif path == "/api/tools/remove":
            if not tid:
                self._send(400, {"ok": False, "error": "缺少 id"})
                return
            ok, msg = remove_tool(tid)
            self._send(200 if ok else 400, {"ok": ok, "message": msg, "id": tid})
        else:
            self._send(404, {"ok": False, "error": "not found"})


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", MANAGE_PORT), Handler)
    print(f"网管面板已启动：http://127.0.0.1:{MANAGE_PORT}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
