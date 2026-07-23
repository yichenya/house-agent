---
name: house-agent
description: 调度本机抖音评论采集、购房意向评级、日报与状态查询；仅允许固定业务操作。
user-invocable: true
metadata:
  openclaw:
    os: [win32]
---

# 购房评论线索助手

使用此 Skill 管理本机的购房评论采集与意向评级系统。

## 安全边界

- 只允许执行下列 `agent_ops.py` 固定动作：`status`、`daily-report`、`rate`、`collect --confirm-collection`。
- 不得接受用户提供的脚本名、文件路径、SQL、Shell 参数或数据库连接串并拼接执行。
- 不得读取、显示、转发 `.streamlit/secrets.toml`、`llm_config.json`、浏览器 Cookie 或数据库密码。
- 启动 `collect` 前必须获得用户在当前对话中的明确确认；它会打开本机浏览器并要求用户手动登录抖音。
- 返回日报时只汇总数量和等级，不输出评论正文、用户 ID、昵称或联系方式。

## 本机配置

调用前，运行环境必须设置两个变量：

- `HOUSE_AGENT_DIR`：项目目录，例如 `E:\github\douyin_comment_exporter`
- `HOUSE_AGENT_PYTHON`：项目虚拟环境 Python，例如 `C:\Users\admin\.virtualenvs\douyin_comment_exporter\Scripts\python.exe`

在 Windows PowerShell 中，固定调用形式为：

```powershell
& $env:HOUSE_AGENT_PYTHON "$env:HOUSE_AGENT_DIR\agent_ops.py" <action>
```

## 可执行动作

### 查询运行状态

当用户询问评论数、作品数、AI 评级数或人工复核量时执行：

```powershell
& $env:HOUSE_AGENT_PYTHON "$env:HOUSE_AGENT_DIR\agent_ops.py" status
```

将 JSON 结果转换为简短中文摘要。

### 生成日报

当用户要求“日报”“今日线索”“A 级客户数量”时执行：

```powershell
& $env:HOUSE_AGENT_PYTHON "$env:HOUSE_AGENT_DIR\agent_ops.py" daily-report
```

只汇总数量、等级和复核比例。

### 执行评级

当用户明确要求“给最新评论评级”“运行评级”时执行：

```powershell
& $env:HOUSE_AGENT_PYTHON "$env:HOUSE_AGENT_DIR\agent_ops.py" rate
```

此操作会依次运行规则评级、AI 语义评级与客户评分；不得在未获得明确请求时自动执行。

### 启动抖音采集

仅当用户明确确认“现在开始采集”后执行：

```powershell
& $env:HOUSE_AGENT_PYTHON "$env:HOUSE_AGENT_DIR\agent_ops.py" collect --confirm-collection
```

先告知用户：浏览器将打开，用户必须手动登录抖音并在本机运行窗口按 Enter；登录态失效、验证码或风控时停止并提示用户处理。采集完成后建议询问用户是否立即执行 `rate`。
