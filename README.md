# Douyin Fire Local

在 Windows 上为自己的抖音账号定时给指定好友发一条消息。支持 1 至 3 位好友，按唯一备注匹配。程序在本机运行，需要手动扫码登录。内置 300 条中文短句，默认从本地随机抽取，无需模型服务。

这是非官方工具，依赖抖音网页版及其内部消息接口，平台更新可能导致功能失效。请遵守平台规则，只给愿意接收消息的好友使用。发送成功表示平台确认了消息，火花状态还取决于双方互动及平台规则。

## 首次使用

需要 Windows 10 或 11、Python 3.11 及以上版本（含 py 启动器）和 Google Chrome。在项目根目录打开 PowerShell，依次运行下面的命令。

```powershell
.\install.bat
Copy-Item -LiteralPath .\config.example.json -Destination .\config.json
notepad.exe .\config.json
```

只在首次安装时复制配置。把 friends 里的示例备注替换为对方在抖音聊天中的唯一备注，保留 dry_run 为 true。保存后运行下面两条命令，在打开的 Chrome 中自行扫码。

```powershell
.\login.bat
.\.venv\Scripts\python.exe .\run.py --once --dry-run
```

预演会连接抖音并检查联系人，不发送消息。核对账号、备注和预演结果后，若要正式发送，将 config.json 中的 dry_run 改成 false。下列命令会立即尝试发送。

```powershell
.\.venv\Scripts\python.exe .\run.py --once --send
```

## 每晚运行

在 PowerShell 中执行一次注册命令。时间要与 config.json 中的 send_time 一致，修改时间后重新注册。

```powershell
.\install-task.ps1 -At '20:30'
```

脚本会创建或替换当前计算机上的 DouyinFireLocal 任务，并停用已有的 DouyinFireLocal-HealthCheck 任务。若本机已有另一个副本在运行，请先确认要替换它。每天从设定时间开始，每 15 分钟检查一次，登录 Windows 时也会检查。仅在当天 23:59 前尝试补发，已确认成功的好友会跳过。关机或未登录期间无法运行，次日不补前一天的消息。

要暂停任务，可在任务计划程序中禁用 DouyinFireLocal，或运行以下命令。

```powershell
Disable-ScheduledTask -TaskName 'DouyinFireLocal'
```

## 消息与重试

编辑 messages.json 即可自定义短句，每条最多 100 个字符。每位好友单独去重，排除当天及前 30 个自然日确认发送过的相同原文。候选用完时优先选最久没用的句子。历史文件缺失或损坏会影响去重。重试会保留原文案。

默认关闭 always_send 和 allow_uncertain_retry。前者允许手动运行时重复发送，后者在回执不明确且查不到对应消息时允许重试，可能导致重复。遇到发送状态不明，请先在抖音内核对，保留当天日志。

## 隐私与测试

config.json 含好友备注，profile/ 保存浏览器登录状态，logs/、screenshots/ 和 daily_messages/ 可能含联系人或会话信息。请将它们留在本机。提交问题前请检查文字和图片，避免上传浏览器资料、网络抓包、真实配置或完整日志。

下面的命令运行离线检查和本地测试。测试使用模拟数据和本地网页，不需要登录。

```powershell
.\.venv\Scripts\python.exe .\run.py --health-check
.\.venv\Scripts\python.exe -m pytest -q
```

## 许可

项目许可见 [LICENSE](LICENSE)。聊天页面选择器和交互方式参考了 [ScriptCat-Douyin-Fire-Helper](https://github.com/dr-190/ScriptCat-Douyin-Fire-Helper)，原许可见 [第三方声明](THIRD_PARTY_NOTICES.md)。
