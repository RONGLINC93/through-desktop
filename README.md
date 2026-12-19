# 直通桌面（through-desktop）

把飞牛 NAS（fnOS）上的任意程序自定义输出到接好的大屏显示器 / 电视，大屏显示内容可选直通桌面或飞牛 web 主页。无需独立 X11 会话（Weston 仍带 XWayland 兼容层）：Weston 通过 DRM 直出 HDMI/DP，Chromium 全屏呈现一个 Windows 11 风格的桌面（壁纸、桌面快捷方式、任务栏、开始菜单），网页应用与原生程序统一管理，可用遥控器或鼠标操作。

飞牛应用中心的 FPK 安装包，版本 `1.0.0`，仅支持 x86 平台，要求系统版本 ≥ `1.2.1200`。

## 功能

- **自定义程序列表**：网页类型填完整网址，原生类型填 `kodi` 或一条命令；名称、图标、启用状态自由设置，保存后桌面图标、任务栏和开始菜单自动更新；也可在「已安装」里扫描飞牛应用，勾选后批量加入。
- **一键开关大屏**：开启时切到 VT7 显示桌面，关闭后自动回到飞牛文本界面（VT1 + getty）。
- **可遥控的桌面**：桌面有快捷方式图标和任务栏（时钟、托盘、已固定应用），按开始键 / 方向键打开开始菜单，可搜索应用，方向键 + 回车启动；Esc、Backspace、GoBack 收起菜单回到桌面，也支持鼠标。程序在桌面窗口内打开，桌面留在背景。
- **桌面小组件**：任务栏天气（城市 / 经纬度搜索、数日预报、湿度风向）、日历与农历节日、网络信息、系统信息（CPU / 内存 / 磁盘 / 负载）、通知中心，并支持任务栏自动隐藏。
- **回收站与最近使用**：删除的桌面图标 / 程序先入回收站，可还原或清空；开始菜单「推荐的项目」记录最近启动的程序。
- **桌面图标自由排布**：图标支持拖拽、网格吸附、框选与自动排列，位置持久化；另有任务视图与窗口贴靠（左右半屏 / 最大化）。
- **内置多标签浏览器**：桌面「浏览器」图标打开，带书签、地址栏与历史记录。
- **手机 / 电脑远程预览**：管理页「实时预览」可看到大屏实时画面（MJPEG 约 8 FPS）、点击与键盘注入、启动 / 关闭程序、开关大屏，不必走到显示器前。
- **开机自动打开大屏**、**DRM 输出设备**可配置；保存时写回配置、重建 systemd 单元，并按开关启用 / 禁用大屏服务的开机自启；切换显示输出时会同步重建音频并重新应用已保存的声音设置。
- **声音输出独立运行**：root 级 `through-desktop-audio.service` 提供私有 PipeWire 栈，不依赖任何登录用户会话；设置页可选择声卡 profile、默认输出、音量与静音。
- 服务经飞牛统一网关的 Unix socket 暴露（前缀 `/app/through-desktop`），**不占用独立对外 TCP 端口**。

## 截图

> 以下截图均来自真机，分辨率为 1920×1080 HDMI 输出。

### 大屏

| 大屏桌面 | 开始菜单 |
| --- | --- |
| ![大屏桌面](docs/screenshots/desktop.jpg) | ![开始菜单](docs/screenshots/start-menu.jpg) |

### 设置页

设置页左侧共有 7 个菜单，截图如下（实时预览图为避免递归已暂停预览流）：

| 实时预览 | 程序列表 |
| --- | --- |
| ![实时预览](docs/screenshots/settings-preview.jpg) | ![程序列表](docs/screenshots/settings.jpg) |

| 通用 | 显示输出 |
| --- | --- |
| ![通用](docs/screenshots/settings-general.jpg) | ![显示输出](docs/screenshots/settings-display.jpg) |

| 声音输出 | 诊断 |
| --- | --- |
| ![声音输出](docs/screenshots/settings-audio.jpg) | ![诊断](docs/screenshots/settings-diagnostics.jpg) |

| 关于 |
| --- |
| ![关于](docs/screenshots/settings-about.jpg) |

## 环境要求与安装

1. x86 设备，已用 HDMI/DP 接好显示器或电视。
2. 首次安装需联网下载 `chromium` + `weston`（约 150MB，1–3 分钟），安装回调会自动完成，也可在应用页面点「安装浏览器/合成器」重装。
3. 在飞牛应用中心安装 `through-desktop-1.0.0.fpk`。安装向导有两项：
   - **显示输出设备（DRM 节点）**：默认 `card2`，需与实际接显示器的显卡节点一致。
   - **开机自动打开大屏**：默认关闭。

应用专属用户 `through-desktop` 由飞牛应用中心创建，安装回调再把它加入 `video render audio input` 组、写入受限 sudoers 白名单 `/etc/sudoers.d/through-desktop`、生成 `config.json`、写入 `through-desktop.service` 与 `through-desktop-audio.service` systemd 单元。音频由 root 私有 PipeWire 栈提供，不会修改其它登录用户的 `audio` 组或 `loginctl` linger 设置；在应用中心停用应用会一并停止这两个服务。卸载时应用中心会弹出选项，可选择是否同时删除程序列表、天气、最近使用等数据（默认保留，便于重装恢复）；仅卸载应用本身不会移除 chromium / weston 系统组件。

## 使用

在应用中心打开「直通桌面」进入管理页：

1. 首次使用点「安装浏览器/合成器」，完成后在「实时预览」里点「打开大屏」，显示器切到 Windows 风格桌面。
2. 在「程序列表」里 `+ 添加`，填图标、名称、类型、目标，点「保存程序列表」。
3. 桌面左上角有应用快捷方式，底部任务栏有开始按钮和已固定应用；按开始键 / 方向键或点开始按钮展开开始菜单，搜索或选择应用后回车启动。按 Esc 或点「关闭窗口 · 返回桌面」收起窗口回到桌面。
4. 在管理页「实时预览」里查看并遥控大屏画面（点击 / 键盘注入、窗口最大化 / 最小化、启停程序）。
5. 在「实时预览」里点「关闭大屏」回到飞牛文本界面。

「显示输出」区的 DRM 设备与「显示状态」区的「开机自动打开大屏」也可在管理页修改，保存时写回配置并重建 systemd 单元；开关会按配置 enable / disable `through-desktop.service` 的开机自启，切换 DRM 设备会依次关闭/启动大屏与私有音频栈，并重新应用已保存的声卡 profile 和默认输出。「声音输出」区可查看声卡列表、切换 profile / 默认输出、调节音量与静音。

## 工作原理

```
飞牛网关 (/app/through-desktop, Unix socket app.sock)
        │
        ▼  server.py（以应用专属用户经 setpriv 降权运行）
        ├── 静态页：index.html 设置页（含实时预览） / menu.html 桌面 + 开始菜单 / browser.html 内置浏览器
        ├── 127.0.0.1:8899  仅本机，供 kiosk 桌面页面访问（同一 Handler，完整 API 也在此监听）
        ├── CDP 9222        控制 Chromium 开关窗口、截图、注入输入
        └── sudo -n privhelper.py <action>   （sudoers 白名单，仅此脚本）
                 │
                 ├─ through-desktop.service (root)
                 │  display-start.sh
                 │  ├── weston --backend=drm --drm-device=cardN --xwayland
                 │  └── chromium --kiosk --ozone-platform=wayland --remote-debugging-port=9222
                 │
                 └─ through-desktop-audio.service (root)
                    audio-start.sh
                    ├── pipewire
                    ├── pipewire-pulse  → /run/through-desktop-xdg/pulse/native
                    └── wireplumber
```

`privhelper.py` 只开放固定动作：`install-deps`、`list-apps`、`write-unit`、`display-on`、`display-off`、`status`、`kodi-on`、`kodi-off`，以及声音相关 `audio-list`、`audio-apply`、`audio-profile`、`audio-sink`、`audio-volume`、`audio-mute`。`write-unit` 会按 `autostart` 配置 enable / disable 显示服务的开机自启；`display-on` 会先启动私有音频栈并等待 socket 就绪，再应用已保存的声音设置，最后启动显示服务。程序列表里的网页类型以桌面内嵌窗口打开（浏览器图标或打开任意网址时才经 CDP 开独立窗口）；`kodi` 走独立 GBM 单元；其他原生命令在 weston 会话内以 `systemd-run --user --scope` 启动。

内部端口：`8899`（仅 127.0.0.1 的桌面页面服务）、`9222`（Chromium DevTools Protocol），均不对公网开放。

## 目录结构

| 路径 | 说明 |
| --- | --- |
| `FPK/manifest` | 包元信息（appname / version / desc / checksum 等） |
| `FPK/app/server/` | `server.py` HTTP 服务、`wsclient.py` CDP 客户端、`privhelper.py` 特权助手、`display-start.sh` kiosk 启动器、`audio-start.sh` 私有音频栈启动器、`static/` 页面（index / menu / browser） |
| `FPK/cmd/` | 应用中心生命周期脚本（install / uninstall / upgrade / config / main） |
| `FPK/config/`，`FPK/wizard/`，`FPK/ui/` | 权限声明、安装向导、桌面入口配置 |
| `build.py` | 构建 `.fpk` 安装包 |
| `push.py`，`pull.py` | GitHub 推送 / 拉取脚本 |

运行时数据：配置在 `/vol1/@appconf/through-desktop/config.json`，日志在 `/vol1/@appdata/through-desktop/`（`server.log`、`install.log`、`app.log`），Chromium profile 在 `/root/through-desktop/`；私有音频 socket 在 `/run/through-desktop-xdg/pulse/native`，由 `through-desktop-audio.service` 创建，切换显示输出时会重建。

## 开发

```bash
# 构建安装包（读 FPK/manifest 的 appname/version，输出 through-desktop-1.0.0.fpk）
python build.py
python build.py --clean   # 构建并删除根目录其他旧 .fpk
```

`build.py` 把 `FPK/app/server`、`FPK/ui`、`FPK/config` 打成 `app.tgz`（排除 `__pycache__`），将 MD5 写入临时 manifest 的 `checksum`，再与 `cmd/`、`config/`、`wizard/`、图标一起打成外层 `.fpk`；构建后校验成员、权限（`cmd/` 与 `server/server.py`、`privhelper.py`、`display-start.sh`、`audio-start.sh` 为 755，其余 644）和校验和。

Git 推拉脚本需要在项目根目录准备 `.env`（已被 `.gitignore` 排除，**切勿提交**）：

```ini
GITHUB_TOKEN=你的_GitHub_令牌
GITHUB_REPO_URL=https://github.com/RONGLINC93/through-desktop.git
```

```bash
python push.py "提交说明"   # add / commit → pull --rebase → push origin main
python pull.py              # 从远端拉取 main 并 rebase 到本地
```

## 常见问题

- **显示器无画面 / weston 起不来**：多半是 DRM 节点不对，在「显示输出」改成实际接显示器的 `cardN`，或查看 `/vol1/@appdata/through-desktop/install.log` 与 `journalctl -u through-desktop.service`。
- **设置页声卡列表为空 / 默认输出变成 Dummy Output**：检查 `through-desktop-audio.service` 是否 active、`/run/through-desktop-xdg/pulse/native` 是否存在；可查看 `journalctl -u through-desktop-audio.service` 与 `/run/through-desktop-xdg/pipewire-pulse.log`。切换显示输出会自动重建音频栈并重新应用已保存的声音设置。
- **提示浏览器未就绪**：首次需联网安装 `chromium` + `weston`，点「安装浏览器/合成器」，等待 1–3 分钟。
- **关闭大屏后屏幕停在黑屏**：正常设计会执行 `chvt 1` 并拉起 `getty@tty1.service`，回到飞牛文本界面；若未恢复可手动检查该服务。
- 应用自身不监听对外 TCP 端口，管理页只能通过飞牛统一网关访问。
