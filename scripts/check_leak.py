#!/usr/bin/env python3
"""上传前检查：仓库里不能出现账号、密钥、轨迹数据库。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_NAMES = {
    "account.json",
    "track.json",
    "track.db",
    "status.json",
    "ani_libs.bin",
    "findmy-lite.conf",
    ".env",
    "id_rsa",
    "id_ed25519",
}
FORBIDDEN_SUFFIXES = {".pem", ".pin", ".db"}
MARKERS = (
    "-----BEGIN ",
    '"idms_token":',
    "X-Apple-I-MD=",
)


def tracked_files() -> list[Path]:
    try:
        out = subprocess.check_output(
            ["git", "ls-files", "-z"], cwd=ROOT, stderr=subprocess.DEVNULL
        )
    except (OSError, subprocess.CalledProcessError):
        out = b""
    files = [ROOT / name.decode() for name in out.split(b"\0") if name]
    if files:
        return files
    skipped = {".git", ".venv", "venv", "data", "__pycache__"}
    found = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or any(part in skipped for part in path.parts):
            continue
        found.append(path)
    return found


def main() -> int:
    problems = []
    for path in tracked_files():
        rel = path.relative_to(ROOT).as_posix()
        if path.name in FORBIDDEN_NAMES or path.suffix in FORBIDDEN_SUFFIXES:
            problems.append(f"不允许提交：{rel}")
            continue
        if not path.is_file():
            continue
        size = path.stat().st_size
        if size > 200_000:
            problems.append(f"文件过大，可能夹带了数据：{rel} ({size} 字节)")
            continue
        text = path.read_bytes()
        for marker in MARKERS:
            if marker.encode() in text and path.name != "check_leak.py":
                problems.append(f"{rel} 含有 {marker.strip()}")
                break
    if problems:
        print("检查未通过：")
        for item in problems:
            print(" -", item)
        return 1
    print("检查通过：没有发现账号文件、密钥或轨迹数据库。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
