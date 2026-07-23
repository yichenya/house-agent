# OpenClaw 本机接入说明

本项目把 OpenClaw 定位为受控的运营调度员，不替代采集、评级、Supabase 或 Streamlit。

## 1. 安装 Skill

在已安装 OpenClaw 的 Windows 电脑 PowerShell 中执行：

```powershell
cd E:\github\douyin_comment_exporter
openclaw skills install .\openclaw_skill\house-agent --global
openclaw skills check
```

该 Skill 会被安装为 `house-agent`。不要安装来源不明的同名第三方 Skill。

## 2. 配置运行环境

在 OpenClaw 的运行环境中配置以下变量，不要写入聊天消息或 GitHub：

```text
HOUSE_AGENT_DIR=E:\github\douyin_comment_exporter
HOUSE_AGENT_PYTHON=C:\Users\admin\.virtualenvs\douyin_comment_exporter\Scripts\python.exe
```

保持项目中的 `.streamlit\secrets.toml`，其中的 `DATABASE_URL` 由 Python 程序本地读取；不要将其复制到 Skill 文本或 OpenClaw 提示词中。

## 3. 验证

先在项目目录执行：

```powershell
& "C:\Users\admin\.virtualenvs\douyin_comment_exporter\Scripts\python.exe" agent_ops.py status
```

看到 JSON 统计结果即代表 OpenClaw 调用目标准备完成。

## 4. 推荐使用方式

- “给我当前线索状态” → `status`
- “生成今日购房线索日报” → `daily-report`
- “给最新评论执行评级” → `rate`
- “现在开始采集” → 先确认，再执行 `collect --confirm-collection`

采集需要人工抖音登录，暂不设置为无人值守定时任务。可以在 OpenClaw 中设置定时 `daily-report`；不要设置自动采集或自动发送客户个人信息。
