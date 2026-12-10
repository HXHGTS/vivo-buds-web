# 本地 RFCOMM 桥

为什么需要它：Chrome 117+ 的 Web Serial 声称支持自定义 RFCOMM 服务，但在部分 Windows 机器上，
`requestPort({ allowedBluetoothServiceClassIds: ['00000837-…'] })` 的选择框直接显示
「我找不到任何兼容设备」。而 Windows 映射出来的 COM 口是标准 SPP（0x1101），
GAIA 命令发过去永远不会有回包 —— 于是页面表现为「端口开了但没收到 GAIA 应答」。

这个桥绕过浏览器，直接用 Winsock `AF_BTH` / `BTHPROTO_RFCOMM` 连到耳机已配对服务
`00000837-d102-11e1-9b23-00025b00a5a5`，再通过本机 WebSocket 转发给网页。
纯 Python 标准库，零依赖。

## 安装（推荐）

1. 下载 `vivo-bridge.zip`（本目录，或控制台页面「连接信息」里的下载链接），解压到任意目录。
   包里自带 `vivo-bridge.exe`，**目标电脑不需要安装 Python**。
2. 进入 `vivo-buds-web\bridge\`，双击 `install.cmd`。
3. 安装完成后桥会**立刻在后台启动**（不用等下次登录）；然后打开线上控制台
   <https://ikunattackerz.uk/vivo-buds-web/>，点顶部 **「本地桥连接」**。
   本地桥只提供 `127.0.0.1:8765` 的 WebSocket/RFCOMM 通道，不再自带页面。
   只想安装、不立即启动就用 `install.cmd -NoStart`。

安装位置 `%LOCALAPPDATA%\vivo-buds-bridge`，会创建桌面 + 开始菜单快捷方式，并**默认加入开机自启**。
包内自带 `vivo-bridge.exe`，**目标电脑不需要 Python**；快捷方式通过隐藏的 VBS 启动它，
**没有控制台窗口，也不会出现在任务栏**。日志写到安装目录的 `bridge.log`（超过 2MB 自动轮转）。
不需要自启就运行 `install.cmd -NoAutostart`。

停止后台桥：双击 `stop.cmd`，或运行 `run.cmd --stop`。想看前台日志就用 `run.cmd`
（会开一个控制台窗口）。卸载运行 `uninstall.cmd`（停进程，删快捷方式与自启项）。

> 如果系统里找不到 `pythonw.exe`，安装器会退回“最小化控制台”模式（会出现在任务栏）。

安装器会自动找 Python 3（py / python / python.org 安装目录 / mise uv-python），
找不到会明确报错，不会静默失败。

## 免安装用法（仓库开发）

仓库里运行：

```bat
bridge\start.cmd
```

然后打开 <https://ikunattackerz.uk/vivo-buds-web/>（或仓库里的 `index.html`），点 **「本地桥连接」**。

需要指定耳机地址时：

```bat
bridge\start.cmd --mac D8:4A:83:D5:1F:AB
```

默认自动从注册表 `HKLM\SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters\Devices`
里挑名称含 `vivo` / `iQOO` 的已配对设备。

## 端点

| 路径 | 说明 |
|---|---|
| `/` | 302 跳转到线上控制台（安装目录里有 `index.html` 时直接提供本地页面） |
| `/ws` | WebSocket，二进制帧 = GAIA 原始字节流 |
| `/bridge/health` | 返回 `{ok, mac, service, pid}` |

## 注意

- 只监听 `127.0.0.1`，不对外网开放。
- 耳机被手机「vivo耳机」App 独占时，RFCOMM 连接会失败或没有回包；先在手机上划掉它。
- 桥同时会托管 `index.html` / `diagnose.html` / `assets/`，所以从 `http://127.0.0.1:8765/`
  打开时 Web Bluetooth（localhost 安全上下文）也照常可用。
