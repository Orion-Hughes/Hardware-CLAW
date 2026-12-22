"""Trusted Linux worker. Only the parent supplies arguments. No native fallback."""
import ctypes as ct
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile


def memory_file(data=b""):
    fd = os.memfd_create("hwclaw")
    os.write(fd, data)
    os.lseek(fd, 0, 0)
    return fd


def runtime_filter():
    """Allow ordinary single-threaded C++ computation, not networking or spawning."""
    lib = ct.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ct.c_void_p
    ctx = ct.c_void_p(lib.seccomp_init(0))  # kill disallowed syscall
    if not ctx:
        raise RuntimeError("seccomp init")
    calls = ("read write readv writev close fstat newfstatat lseek openat pread64 access "
             "mmap mprotect munmap mremap brk arch_prctl set_tid_address set_robust_list "
             "rseq prlimit64 getrandom futex madvise rt_sigaction rt_sigprocmask rt_sigreturn "
             "sigaltstack getpid gettid tgkill clock_gettime readlink readlinkat "
             "execve exit exit_group ioctl uname getcwd sched_getaffinity").split()
    for name in calls:
        nr = lib.seccomp_syscall_resolve_name(name.encode())
        if nr >= 0 and lib.seccomp_rule_add(ctx, 0x7fff0000, nr, 0):
            raise RuntimeError("seccomp rule")
    fd = memory_file()
    if lib.seccomp_export_bpf(ctx, fd):
        raise RuntimeError("seccomp export")
    os.lseek(fd, 0, 0)
    return fd


def isolated(args, mounts=(), *, runtime=False):
    local = Path("tools/host-linux/usr/bin/bwrap").resolve()
    cmd = [str(local) if local.is_file() else "/usr/bin/bwrap", "--unshare-all", "--unshare-user",
           "--disable-userns", "--new-session", "--die-with-parent", "--cap-drop", "ALL",
           "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LC_ALL", "C",
           "--ro-bind", "/usr/lib", "/usr/lib", "--symlink", "usr/lib", "/lib"]
    if Path("/usr/lib64").is_dir():
        cmd += ["--ro-bind", "/usr/lib64", "/usr/lib64", "--symlink", "usr/lib64", "/lib64"]
    fds = []
    if runtime:
        fds.append(runtime_filter())
        cmd += ["--as-pid-1", "--seccomp", str(fds[0])]
    else:
        if Path("/usr/libexec/gcc").is_dir():
            cmd += ["--ro-bind", "/usr/libexec/gcc", "/usr/libexec/gcc"]
        cmd += ["--ro-bind", "/usr/bin", "/usr/bin", "--symlink", "usr/bin", "/bin",
                "--ro-bind", "/usr/include", "/usr/include", "--dev", "/dev",
                "--size", "67108864", "--tmpfs", "/tmp"]
    for src, target, writable in mounts:
        if isinstance(src, int):
            fds.append(src)
            cmd += ["--ro-bind-data", str(src), target]
        else:
            cmd += ["--bind" if writable else "--ro-bind", str(src), target]
    cmd += ["--remount-ro", "/", "--", *args]
    log = memory_file()
    def limits():
        for key, limit in ((resource.RLIMIT_CPU, 2 if runtime else 8),
                           (resource.RLIMIT_AS, (192 if runtime else 640) << 20),
                           (resource.RLIMIT_FSIZE, 65536 if runtime else 8 << 20),
                           (resource.RLIMIT_NPROC, 256),
                           (resource.RLIMIT_CORE, 0), (resource.RLIMIT_NOFILE, 128)):
            _, hard = resource.getrlimit(key)
            cap = min(limit, hard) if hard != resource.RLIM_INFINITY else limit
            resource.setrlimit(key, (cap, cap))
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                              env={"PATH": "/usr/bin:/bin"}, pass_fds=fds,
                              preexec_fn=limits, timeout=4 if runtime else 14)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        code = None
    return code, os.pread(log, 12288, 0).decode(errors="replace"), os.fstat(log).st_size > 12288


def main(payload, directory):
    if os.geteuid() == 0:
        raise RuntimeError("use a non-root account")
    code, version, _ = isolated(["/usr/bin/g++", "--version"])
    if code != 0:
        raise RuntimeError(version[:300])
    env = {"compiler": version.splitlines()[0], "target": os.uname().machine, "standard": "c++11"}
    if payload.get("probe"):
        code, error, _ = isolated(["/probe"], [("/usr/bin/true", "/probe", False)], runtime=True)
        if code != 0:
            raise RuntimeError("runtime isolation unavailable: " + error[:200])
        return dict(env, status="ready")
    binary = directory / "probe"
    binary.touch(mode=0o700)
    deps = directory / "dependencies"
    deps.touch(mode=0o600)
    mounts = [(memory_file(text.encode()), "/app/" + name, False) for name, text in payload["files"].items()]
    mounts += [(memory_file(payload["harness"].encode()), "/test.cpp", False),
               (binary, "/probe", True), (deps, "/deps", True)]
    # GCC writes the last translation unit's dependency list to /deps. Keep the probe last.
    cmd = ["/usr/bin/g++", "-std=c++11", "-O0", "-fmax-errors=5", "-I/app", "-I/app/src",
           "-I/app/include", "-MMD", "-MF", "/deps", *("/app/" + u for u in payload["units"]),
           "/test.cpp", "-o", "/probe"]
    code, log, truncated = isolated(cmd, mounts)
    if code != 0:
        return dict(env, status="compile_timeout" if code is None else "compile_error",
                    exit_code=code, output=log, truncated=truncated)
    used = set(deps.read_text(errors="replace").split())
    headers = sorted(f for f in payload["files"] if f.endswith((".h", ".hpp")) and "/app/" + f in used)
    if not headers:
        return dict(env, status="compile_error", output="No application header used by experiment.", truncated=False)
    code, log, truncated = isolated(["/probe"], [(binary, "/probe", False)], runtime=True)
    status = ("timeout" if code in (None, -9, -24, 137, 152) else "completed" if code == 0 else "runtime_error")
    return dict(env, status=status, exit_code=code, output=log, truncated=truncated, headers=headers)


if __name__ == "__main__":
    try:
        Path("temp").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=Path("temp").resolve(), prefix="cpp-") as temp:
            print(json.dumps(main(json.load(sys.stdin), Path(temp))))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "unavailable", "detail": str(exc)[:300]}))
