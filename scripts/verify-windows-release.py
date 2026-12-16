"""从 GitHub 下载并复核 Windows 发行文件。桌面实装另在 Windows runner 完成。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import subprocess
import tempfile
from pathlib import Path

REPO = "pscly/zhiwen-brwo"
FILES = ("zhiwen-client-Windows-x64.exe", "zhiwen-client-Windows-x64-setup.exe")
SUMS = "SHA256SUMS.txt"


def check_pe(path: Path) -> None:
    with path.open("rb") as fh:
        if fh.read(2) != b"MZ":
            raise SystemExit(f"{path.name} 缺少程序文件头")
        fh.seek(60)
        fh.seek(struct.unpack("<I", fh.read(4))[0])
        # Inno 的安装引导程序可能是 x86，安装后的主程序必须是已校验过的 x64 便携版。
        machines = (b"\x64\x86",) if path.name == FILES[0] else (b"\x4c\x01", b"\x64\x86")
        if fh.read(4) != b"PE\0\0" or fh.read(2) not in machines:
            raise SystemExit(f"{path.name} 的程序文件头或架构不符")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--dest", type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"v\d+\.\d+\.\d+", args.tag):
        raise SystemExit("请输入完整的发行版本，如 v0.8.43")
    dest = args.dest or Path("dist") / args.tag
    dest.mkdir(parents=True, exist_ok=True)
    meta = json.loads(subprocess.check_output([
        "gh", "release", "view", args.tag, "-R", REPO, "--json", "assets,tagName,isDraft"]))
    assets = {a["name"]: a for a in meta["assets"]}
    if meta["tagName"] != args.tag or meta["isDraft"] or not set((*FILES, SUMS)) <= set(assets):
        raise SystemExit("发行版本不符或缺少必要附件")
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        source = dest if os.getenv("SKIP_DOWNLOAD") == "1" else Path(tmp)
        if source != dest:
            subprocess.run(["gh", "release", "download", args.tag, "-R", REPO, "-D", tmp,
                            "-p", FILES[0], "-p", FILES[1], "-p", SUMS], check=True)
        digests = {}
        for name in (SUMS, *FILES):
            path = source / name
            with path.open("rb") as stream:
                digests[name] = hashlib.file_digest(stream, "sha256").hexdigest()
            if (assets[name]["size"] != path.stat().st_size
                    or assets[name].get("digest") != "sha256:" + digests[name]):
                raise SystemExit(f"GitHub 摘要或长度校验失败，文件为 {name}")
        # sha256sum 在 Git Bash 下用 * 标记二进制文件。
        lines = [re.sub(r"^([0-9a-f]{64}) \*", r"\1  ", line)
                 for line in (source / SUMS).read_text(encoding="ascii").splitlines()]
        expected = {f"{digests[name]}  {name}" for name in FILES}
        if len(lines) != len(FILES) or set(lines) != expected:
            raise SystemExit("发行清单和下载文件不一致")
        for name in FILES:
            check_pe(source / name)
            print(f"{name}  SHA256 {digests[name]}")
        if source != dest:
            for name in (*FILES, SUMS):
                (source / name).replace(dest / name)
    print(f"{args.tag} 两个 Windows x64 程序的长度、GitHub 摘要和发行清单通过。")


if __name__ == "__main__":
    main()
