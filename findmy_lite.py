#!/usr/bin/env python3
"""在小内存设备上记录「查找」配件的位置。

  findmy_lite.py setup    登录 Apple 账户，解锁 iCloud 钥匙串，选择配件
  findmy_lite.py poll     拉取最近的定位并写入本机数据库
  findmy_lite.py serve    打开本机轨迹页

账号、配件密钥和轨迹只写在数据目录里，不要把那个目录放进 git。
"""

from __future__ import annotations

import asyncio
import base64
import getpass
import json
import os
import plistlib
import secrets
import sqlite3
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

try:
    import fcntl
except ImportError:  # 轨迹采集的文件锁只在 Linux 上使用
    fcntl = None

from findmy import (
    AsyncAppleAccount,
    FindMyAccessory,
    LoginState,
    RemoteAnisetteProvider,
    SmsSecondFactorMethod,
    TrustedDeviceSecondFactorMethod,
)
from findmy.icloud import AsyncFindMyClient
from findmy.reports.anisette import DeviceIdentity

# 2026-11 起 Apple 拒绝 Android 模拟的 anisette，也拒绝过旧的 Mac 身份。
# 这里使用远程 Mac anisette，避免在小设备上跑本地模拟器。
IDENTITY = DeviceIdentity(
    model="MacBookPro13,3",
    os_name="Mac OS X",
    os_version="26.6",
    os_build="25F84",
    cfnetwork="811.5.4",
    darwin="16.7.0",
)
DEFAULT_ANISETTE_URL = "https://mac-ani.jkcoxson.com"

DATA = Path("data")
ACCOUNT = DATA / "account.json"
ITEMS = DATA / "items"
DB = DATA / "track.db"
EXPORT = DATA / "track.json"
STATUS = DATA / "status.json"
ANI_LIBS = DATA / "ani_libs.bin"
LOCK = DATA / "poll.lock"
KEEP_DAYS = 30
POLL_PAUSE = 3
LISTEN = "127.0.0.1:8765"
PIN = ""
WEB_FILE = Path(__file__).resolve().parent / "web" / "index.html"

_sessions: set[str] = set()


def load_conf() -> dict[str, str]:
    chosen = os.environ.get("FINDMY_LITE_CONF", "")
    paths = [Path(chosen)] if chosen else []
    paths.extend((Path("/etc/findmy-lite.conf"), Path.cwd() / "findmy-lite.conf"))
    for path in paths:
        if not path.is_file():
            continue
        values: dict[str, str] = {}
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
        return values
    return {}


def apply_config() -> None:
    global DATA, ACCOUNT, ITEMS, DB, EXPORT, STATUS, ANI_LIBS, LOCK
    global KEEP_DAYS, POLL_PAUSE, LISTEN, PIN
    conf = load_conf()
    data = os.environ.get("FINDMY_LITE_DATA") or conf.get("DATA_DIR") or ""
    DATA = Path(data) if data else Path.cwd() / "data"
    ACCOUNT = DATA / "account.json"
    ITEMS = DATA / "items"
    DB = DATA / "track.db"
    EXPORT = DATA / "track.json"
    STATUS = DATA / "status.json"
    ANI_LIBS = DATA / "ani_libs.bin"
    LOCK = DATA / "poll.lock"
    KEEP_DAYS = int(conf.get("KEEP_DAYS") or 30)
    POLL_PAUSE = int(conf.get("POLL_PAUSE") or 3)
    LISTEN = os.environ.get("FINDMY_LITE_LISTEN") or conf.get("LISTEN") or LISTEN
    PIN = os.environ.get("FINDMY_LITE_PIN") or conf.get("PIN") or ""


def anisette_url() -> str:
    conf = load_conf()
    return os.environ.get("ANISETTE_URL") or conf.get("ANISETTE_URL") or DEFAULT_ANISETTE_URL


def anisette_provider():
    return RemoteAnisetteProvider(anisette_url(), timeout=60, identity=IDENTITY)


_remote_get_headers = RemoteAnisetteProvider.get_headers


async def _server_bound_headers(self, user_id, device_id, serial=None, with_client_info=False):
    # 远程 Mac anisette 的凭证绑定在服务器自己的设备标识上。
    headers = await _remote_get_headers(self, user_id, device_id, serial, with_client_info)
    data = self._anisette_data or {}
    for key in ("X-Mme-Device-Id", "X-Apple-I-MD-LU"):
        if data.get(key):
            headers[key] = data[key]
    return headers


RemoteAnisetteProvider.get_headers = _server_bound_headers


async def _akd_2fa_request(self, method, url, data=None, headers=None):
    # Apple 会丢掉自称 Xcode 的双重认证请求，这里改用 akd 身份，并读出拒绝原因。
    identity_token = base64.b64encode(
        f"{self._login_state_data['adsid']}:{self._login_state_data['idms_token']}".encode()
    ).decode()
    headers = dict(headers or {})
    headers.update(await self.get_anisette_headers(with_client_info=True))
    headers.pop("X-Xcode-Version", None)
    headers.update({
        "User-Agent": self._anisette.akd_user_agent,
        "Accept-Language": "zh-cn",
        "X-Apple-Identity-Token": identity_token,
        "X-Mme-Client-Info": self._anisette.client_akd,
    })
    response = await self._http.request(method, url, json=data, headers=headers)
    text = response.text()
    if not response.ok:
        raise RuntimeError(f"双重认证请求失败：HTTP {response.status_code}")
    if text.lstrip().startswith("<?xml"):
        plist = plistlib.loads(text.encode())
        status = plist.get("Response", {}).get("Status") or plist.get("Status") or {}
        if status.get("ec", 0) != 0:
            raise RuntimeError(f"Apple 拒绝了验证码：{status.get('em')}（{status.get('ec')}）")
    return text


AsyncAppleAccount._sms_2fa_request = _akd_2fa_request


def write_private(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)


def save_account(account: AsyncAppleAccount) -> None:
    write_private(ACCOUNT, json.dumps(account.to_json()))


def save_item(accessory: FindMyAccessory) -> None:
    ITEMS.mkdir(mode=0o700, exist_ok=True)
    write_private(ITEMS / f"{accessory.identifier}.json", json.dumps(accessory.to_json()))


def load_items() -> list[FindMyAccessory]:
    if not ITEMS.is_dir():
        return []
    return [FindMyAccessory.from_json(str(path)) for path in sorted(ITEMS.glob("*.json"))]


def write_status(ok: bool, message: str, **extra) -> None:
    write_private(STATUS, json.dumps({
        "ok": ok,
        "message": message,
        "time": int(time.time()),
        **extra,
    }, ensure_ascii=False))


def open_db() -> sqlite3.Connection:
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(DB)
    os.chmod(DB, 0o600)
    db.execute(
        "CREATE TABLE IF NOT EXISTS reports ("
        " item TEXT NOT NULL, ts INTEGER NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,"
        " accuracy INTEGER, confidence INTEGER, PRIMARY KEY (item, ts))"
    )
    return db


def export(db: sqlite3.Connection, items: list[FindMyAccessory]) -> None:
    since = int(time.time()) - KEEP_DAYS * 86400
    out = []
    for accessory in items:
        rows = db.execute(
            "SELECT ts, lat, lon, accuracy FROM reports WHERE item = ? AND ts >= ? ORDER BY ts",
            (accessory.identifier, since),
        ).fetchall()
        out.append({
            "id": accessory.identifier,
            "name": accessory.name or "未命名",
            "model": accessory.model,
            "points": [list(row) for row in rows],
        })
    write_private(EXPORT, json.dumps({
        "updated": int(time.time()),
        "days": KEEP_DAYS,
        "items": out,
    }, ensure_ascii=False))


def be_nice() -> None:
    try:
        os.nice(19)
    except (AttributeError, OSError):
        return


async def login(account: AsyncAppleAccount) -> None:
    email = ""
    while not email:
        email = input("Apple 账户邮箱或手机号 > ").strip()
    if email.isdigit() and len(email) == 11 and email.startswith("1"):
        email = "+86" + email
        print("已按中国大陆手机号处理。")
    password = ""
    while not password:
        password = getpass.getpass("Apple 账户密码（输入时不显示，输完按回车）> ")
        if not password:
            print("没有读到密码。粘贴不进去的话，请手动输入。")
    state = await account.login(email, password)
    del password

    if state == LoginState.REQUIRE_2FA:
        methods = await account.get_2fa_methods()
        for index, method in enumerate(methods):
            if isinstance(method, TrustedDeviceSecondFactorMethod):
                print(f"  {index} - 受信任设备弹窗")
            elif isinstance(method, SmsSecondFactorMethod):
                print(f"  {index} - 短信 ({method.phone_number})")
        method = methods[int(input("选择双重认证方式编号 > "))]
        await method.request()
        await method.submit(input("验证码 > ").strip())


async def setup() -> int:
    fresh = not ACCOUNT.exists()
    if fresh:
        account = AsyncAppleAccount(anisette_provider())
    else:
        account = AsyncAppleAccount.from_json(str(ACCOUNT), anisette_libs_path=str(ANI_LIBS))
        print("沿用已保存的登录状态。要换账户，先删除", ACCOUNT)

    try:
        if fresh:
            await login(account)
            save_account(account)

        async with await AsyncFindMyClient.open(account) as client:
            options = await client.recovery_options()
            if not options.recoverable:
                print("这个账户现在没有可用来解锁钥匙串的设备记录，稍后再试。")
                return 1

            print("\n可以用下面这些设备的锁屏密码解锁 iCloud 钥匙串：")
            for record in options.recoverable:
                print(f"  {record.describe()}")
            serial = input("\n输入要用的设备序列号（SERIAL）> ").strip()
            chosen = next((record for record in options.recoverable if record.serial == serial), None)
            if chosen is None:
                print("没有这个序列号。")
                return 1

            passcode = getpass.getpass("这台设备的锁屏密码（不回显，不保存）> ")
            try:
                await client.unlock(chosen, passcode)
            finally:
                del passcode
            accessories = await client.accessories()

        if not accessories:
            print("账户里没有找到配件。")
            return 1

        print("\n账户里的配件：")
        for number, accessory in enumerate(accessories, start=1):
            print(f"  {number}. {accessory.name or '未命名'} ({accessory.model})")
        typed = input("\n要记录哪些？输入编号，用空格分隔，直接回车表示全部 > ").strip()
        if typed:
            picked = []
            for part in typed.split():
                if part.isdigit() and 1 <= int(part) <= len(accessories):
                    picked.append(accessories[int(part) - 1])
        else:
            picked = accessories
        if not picked:
            print("没有选中配件。")
            return 1

        ITEMS.mkdir(mode=0o700, exist_ok=True)
        for old in ITEMS.glob("*.json"):
            old.unlink()
        for accessory in picked:
            save_item(accessory)
        save_account(account)
        print(f"\n已保存 {len(picked)} 个配件。")
        print("小设备上建议一次只跟少数配件。定时任务默认每 30 分钟记录一次，并限制 CPU。")
        return 0
    finally:
        await account.close()


def store_reports(db: sqlite3.Connection, history) -> int:
    added = 0
    with db:
        for accessory, reports in history.items():
            for report in reports:
                cursor = db.execute(
                    "INSERT OR IGNORE INTO reports VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        accessory.identifier,
                        int(report.timestamp.timestamp()),
                        report.latitude,
                        report.longitude,
                        report.horizontal_accuracy,
                        report.confidence,
                    ),
                )
                added += cursor.rowcount
    return added


async def poll() -> int:
    be_nice()
    items = load_items()
    if not ACCOUNT.exists() or not items:
        write_status(False, "还没有初始化，先运行 findmy_lite.py setup")
        return 1

    account = AsyncAppleAccount.from_json(str(ACCOUNT), anisette_libs_path=str(ANI_LIBS))
    db = open_db()
    added = 0
    errors: list[str] = []
    try:
        for index, accessory in enumerate(items):
            label = accessory.name or "未命名"
            try:
                history = await account.fetch_location_history([accessory])
            except Exception as exc:
                errors.append(f"{label}: {type(exc).__name__}: {exc}")
                continue
            added += store_reports(db, history)
            save_item(accessory)
            export(db, items)
            if index != len(items) - 1 and POLL_PAUSE > 0:
                await asyncio.sleep(POLL_PAUSE)
    except Exception as exc:
        write_status(False, f"拉取定位失败：{type(exc).__name__}: {exc}", added=added)
        raise
    finally:
        save_account(account)
        await account.close()
        db.close()

    if errors:
        write_status(False, "部分配件拉取失败：" + "；".join(errors), added=added)
        return 1
    write_status(True, f"新增 {added} 个定位点", added=added)
    return 0


def read_json(path: Path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def cookie_token(headers: dict[str, str]) -> str:
    raw = headers.get("cookie", "")
    for part in raw.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "findmy_lite" and len(value) == 32:
            return value
    return ""


class TrackHandler(BaseHTTPRequestHandler):
    server_version = "findmy-lite"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt % args))

    def send_bytes(self, code: int, body: bytes, content_type: str, extra: str = "") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex")
        if extra:
            self.send_header("Set-Cookie", extra)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code: int, payload: dict, cookie: str = "") -> None:
        extra = ""
        if cookie:
            extra = cookie
        self.send_bytes(code, json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8", extra)

    def authed(self) -> bool:
        if not PIN:
            return True
        return cookie_token({k.lower(): v for k, v in self.headers.items()}) in _sessions

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/":
            if not WEB_FILE.is_file():
                self.send_bytes(500, b"missing web/index.html", "text/plain; charset=utf-8")
                return
            self.send_bytes(200, WEB_FILE.read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/api/track":
            if not self.authed():
                self.send_json(401, {"ok": False, "message": "请先输入访问密码"})
                return
            self.send_json(200, {
                "ok": True,
                "status": read_json(STATUS),
                "track": read_json(EXPORT),
            })
            return
        self.send_bytes(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if path == "/api/login":
            try:
                body = json.loads(raw.decode() or "{}")
            except json.JSONDecodeError:
                body = {}
            given = str(body.get("pin") or "")
            if not PIN or not secrets.compare_digest(given, PIN):
                self.send_json(401, {"ok": False, "message": "访问密码不对"})
                return
            token = secrets.token_hex(16)
            _sessions.add(token)
            self.send_json(
                200,
                {"ok": True},
                f"findmy_lite={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=1209600",
            )
            return
        if path == "/api/logout":
            token = cookie_token({k.lower(): v for k, v in self.headers.items()})
            _sessions.discard(token)
            self.send_json(200, {"ok": True}, "findmy_lite=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
            return
        self.send_bytes(404, b"not found", "text/plain; charset=utf-8")


def serve() -> int:
    host, _, port = LISTEN.rpartition(":")
    if not host or not port.isdigit():
        print("LISTEN 需要写成 地址:端口，例如 127.0.0.1:8765")
        return 2
    httpd = ThreadingHTTPServer((host, int(port)), TrackHandler)
    print(f"轨迹页 http://{host}:{port}/")
    if host not in ("127.0.0.1", "localhost", "::1") and not PIN:
        print("当前监听不是本机，而且没有设置 PIN。轨迹可以从局域网直接打开。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    return 0


def main() -> int:
    if sys.version_info < (3, 11):
        print("需要 Python 3.11 或更新的版本。小内存设备请安装现成的独立 Python，不要在板上编译。")
        return 2
    apply_config()
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    ITEMS.mkdir(mode=0o700, exist_ok=True)
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "setup":
        return asyncio.run(setup())
    if command == "poll":
        if fcntl is None:
            print("poll 需要 Linux。")
            return 2
        LOCK.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with LOCK.open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            return asyncio.run(poll())
    if command == "serve":
        return serve()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
