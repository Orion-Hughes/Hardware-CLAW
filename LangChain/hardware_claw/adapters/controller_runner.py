"""Run a bounded C++ probe against a snapshot, never against live project paths."""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WORKER = "LangChain/hardware_claw/adapters/controller_worker.py"
SOURCE = re.compile(r"(?:src|include)/(?:[A-Za-z0-9_][\w.-]*/)*[A-Za-z0-9_][\w.-]*\.(?:h|hpp|cpp)", re.ASCII)


def sha(text):
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def sources(files):
    return {k: v for k, v in files.items() if SOURCE.fullmatch(k)}


def command():
    if sys.platform == "win32":
        return ["wsl.exe", "-d", os.environ.get("HWCLAW_WSL_DISTRO", "Ubuntu"),
                "--exec", "/usr/bin/python3", "-I", "-B", WORKER]
    if sys.platform == "linux":
        return ["/usr/bin/python3", "-I", "-B", WORKER]
    return None


def worker(payload):
    try:
        if command():
            proc = subprocess.run(command(), cwd=ROOT, input=json.dumps(payload).encode(),
                                  capture_output=True, timeout=26, check=True)
            return json.loads(proc.stdout.decode())
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return {"status": "unavailable", "detail": "需要 Linux/WSL、g++、bubblewrap、libseccomp 和非特权用户命名空间。"}


def capabilities(files):
    names = sorted(sources(files))
    if not any(n.endswith((".hpp", ".h")) for n in names):
        return {"available": False, "reason": "未发现可独立引用的应用头文件。"}
    result = worker({"probe": True})
    return {"available": result["status"] == "ready", "environment": result, "sources": names,
            "scope": "PC C++11 虚拟输入/时间，仅控制逻辑；不证明引脚、调度、画面或实物。"}


def run_controller(files, harness, units=()):
    selected = sources(files)
    if not 0 < len(harness.encode()) <= 32768 or len(selected) > 64 or sum(
            len(v.encode()) for v in selected.values()) > 1024 * 1024:
        raise ValueError("控制测试大小超限：测试32KiB，应用源码64个文件共1MiB。")
    if len(units) > 12 or any(u not in selected or not u.endswith(".cpp") for u in units):
        raise ValueError("units 只能是本版需要额外链接的 src/ 或 include/ 下的 .cpp 路径。")
    if not any(n.endswith((".h", ".hpp")) and re.search(
            r'(?m)^\s*#\s*include\s*[<"]' + re.escape(key) + r'[>"]', harness)
            for n in selected for key in (n, n.split("/", 1)[1])):
        raise ValueError("测试须直接 #include 当前工程的控制头文件；不要重写被测逻辑。")
    started = time.monotonic()
    result = worker({"files": selected, "harness": harness, "units": list(units)})
    return dict(result, elapsed_s=round(time.monotonic() - started, 3), harness_sha256=sha(harness),
                units=list(units), source_sha256={k: sha(v) for k, v in selected.items()})
