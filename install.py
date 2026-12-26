"""Install this downloaded source tree into a new, private virtual environment."""
import argparse
import importlib.util
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent


class InstallError(Exception):
    pass


def _directory(raw):
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or path.is_symlink():
        raise InstallError("请指定不含上级引用或符号链接的绝对路径。")
    return path


def _check(args):
    if sys.platform not in ("linux", "darwin") or sys.version_info < (3, 8):
        raise InstallError("需要 macOS 或 Linux 和 Python 3.8 以上版本，建议 Python 3.12。")
    if not all(importlib.util.find_spec(name) for name in ("venv", "ensurepip")):
        raise InstallError("当前 Python 缺少 venv 或 ensurepip，请换用带虚拟环境支持的 Python。")
    target = _directory(args.venv)
    if os.path.lexists(target):
        raise InstallError("安装位置已存在，已保留原目录。请用 --venv 指定全新路径。")
    resolved = target.resolve()
    if resolved == ROOT / "wechat_bridge" or ROOT / "wechat_bridge" in resolved.parents:
        raise InstallError("请把安装目录放在 Python 源码包之外。")
    runtime = os.environ.get("WECHAT_BRIDGE_DIR")
    if runtime:
        base = Path(runtime).resolve()
        if base == resolved or base in resolved.parents or resolved in base.parents:
            raise InstallError("请把虚拟环境和微信数据目录分开。")
    parent = target.parent
    info = parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or not os.access(parent, os.W_OK | os.X_OK)):
        raise InstallError("请选用本人拥有、可写且他人不可写的父目录，如自己的主目录。")
    if args.wheelhouse:
        wheels = _directory(args.wheelhouse)
        if (not wheels.is_dir() or not any(p.is_file() and not p.is_symlink()
                                          for p in wheels.glob("*.whl"))):
            raise InstallError("请为 --wheelhouse 准备本地依赖和构建工具的 wheel 文件。")
    source = ROOT / "wechat_bridge"
    required = [ROOT / name for name in ("pyproject.toml", "setup.cfg", "README.md", "LICENSE")]
    required.extend(source / name for name in ("__init__.py", "__main__.py", "cli.py",
                                             "onboarding.py", "backends/codex.py"))
    if any(not p.is_file() or p.is_symlink() for p in required) or source.is_symlink():
        raise InstallError("本地源码不完整，请重新核对下载的完整版本。")
    return target


def _run(argv, env, cwd, message):
    # No inherited pip targets, shell hooks or credentials. In particular,
    # --isolated alone would still allow a machine-wide pip configuration.
    result = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode:
        raise InstallError(message)


def _install(target, wheels):
    target.mkdir(mode=0o700)
    # Keep build products and metadata out of the user's source tree.
    with tempfile.TemporaryDirectory(prefix=".install-", dir=target) as temp:
        stage = Path(temp) / "source"
        stage.mkdir(mode=0o700)
        for name in ("pyproject.toml", "setup.cfg", "README.md", "LICENSE"):
            shutil.copyfile(ROOT / name, stage / name)
        for path in (ROOT / "wechat_bridge").rglob("*"):
            if path.is_symlink():
                raise InstallError("源码包内存在符号链接，请核对下载内容。")
            if path.suffix == ".py" and path.is_file():
                dest = stage / path.relative_to(ROOT)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
        env = {"HOME": temp, "TMPDIR": temp, "PATH": os.defpath,
               "PIP_CONFIG_FILE": os.devnull, "PYTHONNOUSERSITE": "1"}
        print("正在创建私有虚拟环境…", flush=True)
        _run([sys.executable, "-I", "-B", "-m", "venv", str(target)], env, temp,
             "创建虚拟环境失败，请检查 Python 的 venv、ensurepip 和磁盘空间。")
        python = str(target / "bin/python")
        command = [python, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
                   "--no-input", "--no-cache-dir", "install", "--only-binary=:all:"]
        if wheels:
            command.extend(["--no-index", "--find-links", wheels])
        print("正在安装本地源码和%s…" % ("本地依赖" if wheels else "从 Python 包索引下载的依赖"), flush=True)
        _run(command + [str(stage)], env, temp,
             "安装失败，请检查网络或本机 Python 对应的 wheel 依赖（含 setuptools 和 wheel）。")
        _run([python, "-I", "-B", "-c",
              "from importlib.metadata import version; import wechat_bridge as w; "
              "import qrcode, PIL, Crypto; raise SystemExit(version('wechat-bridge') != w.__version__)"],
             env, temp, "安装后版本或依赖检查失败，请核对 Python 和依赖。")
        _run([str(target / "bin/wechat-bridge"), "--version"], env, temp,
             "命令入口无法使用，请检查安装路径和文件执行权限。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="安装本地 Wbridge 源码，不更改系统 Python 或账号。",
                                     allow_abbrev=False)
    parser.add_argument("--check", action="store_true", help="只检查本地安装条件，不写文件、不联网")
    parser.add_argument("--venv", default=str(Path.home() / ".wbridge-venv"), help="全新虚拟环境绝对路径")
    parser.add_argument("--wheelhouse", help="仅使用此本地目录中的依赖 wheel，不访问包索引")
    args = parser.parse_args(argv)
    try:
        target = _check(args)
        if args.check:
            print("本地安装条件通过。未安装、未联网，依赖可用性待安装时检查。")
            return 0
        _install(target, args.wheelhouse)
    except (InstallError, OSError, subprocess.SubprocessError) as error:
        print(str(error) if isinstance(error, InstallError) else "无法访问安装目录或创建环境，请检查路径和权限。")
        print("不会覆盖已有目录。若留下未完成的环境，请保留并改用新的 --venv 路径。")
        return 1
    print("安装完成。请设置全新的 WECHAT_BRIDGE_DIR，然后运行虚拟环境中的 bin/wechat-bridge setup。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
