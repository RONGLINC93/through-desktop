"""FPK 安装包构建脚本

用法：
    python build.py            构建 <appname>-<version>.fpk
    python build.py --clean    构建并删除根目录中其他旧的 *.fpk

说明：
    - 从 FPK/manifest 读取 appname 与 version 作为输出文件名
    - FPK/app/server、FPK/ui、FPK/config 打包为 app.tgz（排除 __pycache__）
    - 将 app.tgz 的 MD5 写入 manifest 的 checksum 字段
    - 外包包含 app.tgz、manifest、cmd/、config/、wizard/ 与图标
"""
import hashlib
import io
import re
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FPK = ROOT / "FPK"
MANIFEST = FPK / "manifest"
EXPECT_MEMBERS = {"app.tgz", "manifest", "cmd", "config", "wizard", "ICON.PNG", "ICON_256.PNG"}
EXECUTABLES = {"server/server.py", "server/privhelper.py", "server/display-start.sh", "server/audio-start.sh"}


def mode_for(name: str, isdir: bool) -> int:
    return 0o755 if isdir or name.startswith("cmd/") or name in EXECUTABLES else 0o644


def tar_filter(info: tarfile.TarInfo):
    if "__pycache__" in info.name:
        return None
    # Windows 下 Python 的 stat 看不到 Git Bash 模拟的执行位，需显式固定权限
    info.mode = mode_for(info.name, info.isdir())
    return info


# Everything else (including extensionless cmd/ and wizard/ bash scripts) is
# treated as text so its CRLF endings get normalized.
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".pyc",
                   ".gz", ".tgz", ".zip", ".bin", ".so"}


def add_normalized(tf: tarfile.TarFile, path: Path, arcname: str) -> None:
    """Add a file with CRLF normalized to LF (bash on Linux rejects CRLF
    scripts). Non-text files are added verbatim."""
    if path.is_dir():
        info = tar_filter(tf.gettarinfo(str(path), arcname=arcname))
        if info is not None:
            tf.addfile(info)
        return
    info = tar_filter(tf.gettarinfo(str(path), arcname=arcname))
    if info is None:
        return
    if info.isfile() and path.suffix.lower() not in BINARY_SUFFIXES:
        data = path.read_bytes().replace(b"\r\n", b"\n")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    else:
        with path.open("rb") as f:
            tf.addfile(info, f)


def add_tree(tf: tarfile.TarFile, root: Path, arcname: str) -> None:
    """Add a directory tree, normalizing text-file line endings."""
    dinfo = tar_filter(tf.gettarinfo(str(root), arcname=arcname))
    if dinfo is not None:
        tf.addfile(dinfo)
    for child in sorted(root.rglob("*")):
        rel = child.relative_to(root).as_posix()
        add_normalized(tf, child, f"{arcname}/{rel}")


def field(text: str, key: str) -> str:
    m = re.search(rf"(?m)^{key}\s*=\s*(\S+)", text)
    if not m:
        sys.exit(f"[x] manifest 缺少 {key} 字段")
    return m.group(1)


def build_app_tgz(tmp: Path) -> Path:
    out = tmp / "app.tgz"
    with tarfile.open(out, "w:gz", format=tarfile.GNU_FORMAT) as tf:
        add_tree(tf, FPK / "app" / "server", "server")
        add_tree(tf, FPK / "ui", "ui")
        add_tree(tf, FPK / "config", "config")
    return out


def write_manifest(tmp: Path, digest: str) -> Path:
    text = MANIFEST.read_text(encoding="utf-8")
    pattern = r"(?m)^(checksum\s*=\s*).*$"
    if re.search(pattern, text):
        text = re.sub(pattern, lambda m: m.group(1) + digest, text)
    else:
        text = text.rstrip("\n") + "\nchecksum = " + digest + "\n"
    out = tmp / "manifest"
    with out.open("w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return out


def build_fpk(app_tgz: Path, manifest: Path, out: Path) -> None:
    with tarfile.open(out, "w:gz", format=tarfile.GNU_FORMAT) as tf:
        with app_tgz.open("rb") as f:
            tf.addfile(tar_filter(tf.gettarinfo(str(app_tgz), arcname="app.tgz")), f)
        with manifest.open("rb") as f:
            tf.addfile(tar_filter(tf.gettarinfo(str(manifest), arcname="manifest")), f)
        add_tree(tf, FPK / "cmd", "cmd")
        add_tree(tf, FPK / "config", "config")
        add_tree(tf, FPK / "wizard", "wizard")
        tf.add(FPK / "ICON.PNG", arcname="ICON.PNG", filter=tar_filter)
        tf.add(FPK / "ICON_256.PNG", arcname="ICON_256.PNG", filter=tar_filter)


def check_modes(tf: tarfile.TarFile) -> None:
    for m in tf.getmembers():
        if m.mode != mode_for(m.name, m.isdir()):
            sys.exit(f"[x] 权限错误：{m.name} 应为 {oct(mode_for(m.name, m.isdir())):>5}，实际 {oct(m.mode)}")


def verify(out: Path, digest: str) -> None:
    with tarfile.open(out, "r:gz") as tf:
        missing = EXPECT_MEMBERS - set(tf.getnames())
        if missing:
            sys.exit(f"[x] 包内缺少成员：{', '.join(sorted(missing))}")
        check_modes(tf)
        if digest not in tf.extractfile("manifest").read().decode("utf-8"):
            sys.exit("[x] manifest 校验和不一致")
        app = tf.extractfile("app.tgz").read()
        if hashlib.md5(app).hexdigest() != digest:
            sys.exit("[x] app.tgz 校验和不一致")
        with tarfile.open(fileobj=io.BytesIO(app), mode="r:gz") as at:
            check_modes(at)


def countdown(seconds: int = 5):
    """结束后倒计时，让双击运行的用户看清结果，按 Ctrl+C 可立即退出。"""
    try:
        for i in range(seconds, 0, -1):
            print(f"\r{i} 秒后退出...", end="", flush=True)
            time.sleep(1)
        print("\r" + " " * 20, end="\r", flush=True)
    except KeyboardInterrupt:
        pass


def main() -> None:
    text = MANIFEST.read_text(encoding="utf-8")
    out = ROOT / f"{field(text, 'appname')}-{field(text, 'version')}.fpk"
    with tempfile.TemporaryDirectory(dir=ROOT) as td:
        tmp = Path(td)
        app_tgz = build_app_tgz(tmp)
        digest = hashlib.md5(app_tgz.read_bytes()).hexdigest()
        manifest = write_manifest(tmp, digest)
        build_fpk(app_tgz, manifest, out)
        verify(out, digest)
    print(f"[ok] 已生成 {out.name}（{out.stat().st_size} 字节，checksum={digest})")
    if "--clean" in sys.argv[1:]:
        for p in ROOT.glob("*.fpk"):
            if p != out:
                p.unlink()
                print(f"[ok] 已删除旧包 {p.name}")
    countdown()


if __name__ == "__main__":
    main()
