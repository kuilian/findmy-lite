# findmy-lite

在内存很小的 WiFi 棒、开发板上记录 Apple「查找」配件的轨迹。适合 AirTag，以及在「查找其他物品」里出现的第三方配件。

不使用 Docker，也不在板子上跑 anisette 模拟器。登录状态、配件密钥和轨迹只留在本机数据目录。

English: a small-device Find My history recorder. No Docker, no on-device anisette emulator, and no account data in this repository.

## 适合什么样的设备

在大约 512MB 内存、ARM64、Debian 一类的棒子上验证过这套做法：

- 系统自带的 Python 往往太旧。安装现成的 Python 3.11+，不要在板上编译。
- 本地 anisette 模拟会占内存，也可能把电源拖重启。只使用远程 Mac anisette。
- 一次拉所有配件容易把 CPU 和电流顶满。程序按配件逐个拉取，中间默认停 3 秒。
- 定时任务限制在大约 30% CPU，开机 20 分钟后才第一次运行，之后每 30 分钟一次。
- 地名由打开页面的浏览器查询，不在板子上查询。

## 安装

下面假设程序放在 `/opt/findmy-lite`，数据放在 `/var/lib/findmy-lite`。请换成你自己的路径。

```bash
sudo useradd --system --create-home --home-dir /var/lib/findmy-lite findmy
sudo install -d -o findmy -g findmy -m 700 /var/lib/findmy-lite
sudo cp findmy-lite.conf.example /etc/findmy-lite.conf
sudo chown root:findmy /etc/findmy-lite.conf
sudo chmod 640 /etc/findmy-lite.conf
```

编辑 `/etc/findmy-lite.conf`：要在局域网打开页面时，把 `LISTEN` 改成 `0.0.0.0:8765`，并设置 `PIN`。

```bash
python3 -m venv /opt/findmy-lite/venv
/opt/findmy-lite/venv/bin/pip install --no-cache-dir -r requirements.txt
```

国内网络若拉不到 GitHub，可以用源码包安装同一个提交：

```bash
curl -L -o findmy-src.tar.gz https://codeload.github.com/parawanderer/FindMy.py/tar.gz/7969003ca785658369b650f75d9e7ca519566bf6
tar xzf findmy-src.tar.gz
/opt/findmy-lite/venv/bin/pip install --no-cache-dir ./FindMy.py-7969003ca785658369b650f75d9e7ca519566bf6
```

Debian 11 这类旧系统可以安装 [python-build-standalone](https://github.com/astral-sh/python-build-standalone) 的 aarch64 CPython 3.13，再用它创建上面的 venv。

## 使用

初始化必须在设备上交互进行。密码和锁屏密码只出现在这一次输入里，程序不把它们写进配置文件。

```bash
sudo runuser -u findmy -- /opt/findmy-lite/venv/bin/python3 /opt/findmy-lite/findmy_lite.py setup
```

按提示输入 Apple 账户、双重认证验证码、一台设备的序列号和锁屏密码，然后选择要记录的配件。小设备上建议先只选一两件。

手动记一次：

```bash
sudo runuser -u findmy -- /opt/findmy-lite/venv/bin/python3 /opt/findmy-lite/findmy_lite.py poll
```

打开轨迹页：

```bash
sudo runuser -u findmy -- /opt/findmy-lite/venv/bin/python3 /opt/findmy-lite/findmy_lite.py serve
```

默认只监听 `127.0.0.1:8765`。页面可以按配件、按日期查看，并显示地点、误差和相对上一条移动了多远。

安装定时任务和页面服务：

```bash
sudo cp contrib/findmy-lite.service contrib/findmy-lite.timer contrib/findmy-lite-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now findmy-lite.timer findmy-lite-web.service
```

## 上传到 GitHub

这个仓库可以公开。下面这些东西只能留在设备上，不能进提交，也不能打进发布包：

- 数据目录，例如 `/var/lib/findmy-lite` 或 `./data`
- `account.json`、`items/`、`ani_libs.bin`：登录状态和配件密钥
- `track.db`、`track.json`、`status.json`：轨迹
- 填过访问密码的 `findmy-lite.conf`

上传前在仓库根目录运行：

```bash
python3 scripts/check_leak.py
git status
```

`git status` 里如果出现上面那些文件，先停下来，不要 `git add`。确认只有程序、页面、示例配置和说明之后再提交：

```bash
git add .
git status
git commit -m "Record Find My accessory locations on small devices."
gh repo create findmy-lite --public --source=. --remote=origin --push
```

没有 GitHub 命令行时，在网页上新建一个空仓库，不要勾选自动生成 README，然后：

```bash
git remote add origin git@github.com:你的用户名/findmy-lite.git
git push -u origin main
```

推送前再看一次 `git status` 和 `git ls-files`。列表里只应有源码、`web/index.html`、`contrib/`、示例配置、`README.md` 和 `LICENSE`。

## 隐私

轨迹页如果监听局域网地址，请设置 `PIN`。地图底图和地名查询由浏览器分别向地图服务、地名服务发出，坐标会离开你的浏览器，但不会因此写进本仓库。

Find My 能力来自 [parawanderer/FindMy.py](https://github.com/parawanderer/FindMy.py) 的 `7969003`。那个项目使用它自己的许可证。

## 许可

本仓库采用 MIT 许可证，见 `LICENSE`。
