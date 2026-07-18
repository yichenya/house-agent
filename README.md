# 抖音评论导出工具

这个工具会打开一个本地浏览器窗口，由你自行完成抖音登录；随后进入“我的”个人主页，加载所有已发布作品，逐个打开并收集评论接口返回的评论，导出为 JSON 和 CSV。

## 安装

在本目录执行：

```powershell
python -m pip install -r requirements.txt
python -m playwright install chromium
```

安装依赖后，可双击 `run_dashboard.bat` 或运行以下命令打开本地看板：

```powershell
python -m streamlit run dashboard.py
```

## 使用

```powershell
python douyin_comment_exporter.py
```

1. 浏览器打开后，手动登录抖音，再回到终端按 Enter。
2. 程序自动点击你的头像进入个人主页，并慢速加载 `data-e2e="user-post-list"` 中的全部视频和图文作品；显示“暂时没有更多了”时记录作品总数。
3. 程序会逐个打开作品、点击评论入口。评论区显示“暂无评论”时立即处理下一个作品；有评论时会以较慢速度持续滚动 `data-e2e="comment-list"`，直到检测到“暂时没有更多评论”。
4. 全部作品处理完成后，结果保存到 `output/`；导出的每条评论都有 `video_id`，可据此区分所属作品。

运行日志会显示个人主页收集到的作品数量，以及每个作品收集到的评论数量。

为降低页面加载过快造成的遗漏风险，作品列表每次仅滚动 220px 并等待 2.2 秒；评论区每次仅滚动 160px 并等待 3 秒，打开每个作品后额外等待 3 秒再开始处理。

## 采集台账与稳定性检查

采集程序会在本目录创建 `state.db` SQLite 台账，以 `video_id + comment_id` 作为唯一键。重复运行同一批评论时，已有记录只更新 `last_seen_at` 和最新字段，不会重复插入；同时保留 `first_seen_at`、`last_seen_at`、首次/最后采集批次。

每次采集还会生成 `output/collection_video_stats_*.csv`，包含每个作品的发现评论数、导出评论数、评论入口跳过原因、重试次数、上次导出数与数量变化。当同一作品较上次变化超过 20% 且绝对变化不少于 3 条时，终端会输出告警。

## 三层购房意向评级

采集完成后，依次执行以下三层：

```powershell
python intention_rater.py
python ai_intention_rater.py
python lead_scorer.py
```

### 第一层：确定性规则特征

`intention_rater.py` 默认读取 `output/` 中最新的评论 JSON，输出 `asks_price`、`asks_viewing`、`mentions_budget`、`mentions_layout`、`asks_location`、`contact_request`、首付/月供等特征。除广告、同行引流、辱骂、空白或纯表情等硬性无效内容外，规则不直接决定最终等级。

如有需要识别的楼盘简称，请编辑 [project_aliases.json](E:\github\douyin_comment_exporter\project_aliases.json)：

```json
{
  "aliases": ["示例花园", "示例府"]
}
```

### 第二层：AI 语义分析

`ai_intention_rater.py` 在规则特征的基础上，要求模型返回意向分、等级、购房阶段、项目、区域、预算区间、户型、首付/月供、联系/看房请求、负面表达及不考虑标记。

### 第三层：客户综合评分

`lead_scorer.py` 使用 `user_id` 聚合同一客户的全部评论，不简单取最高等级。最终分数为：

```text
lead_score = AI最高意向分 × 0.60 + 行为分 × 0.25 + 时效分 × 0.15 - 明确不考虑扣分40
```

行为分根据询价、首付/月供、预算、户型、位置、要求联系、预约看房和连续评论累计；行为分最高按 100 计。最近 7 天有评论时，时效分为 100。广告/同行/无效内容直接为 D。程序导出 `customer_leads_*.csv` 和 `customer_manual_review_queue_*.csv`。

可以指定第一层的输入文件：

```powershell
python intention_rater.py output\douyin_comments_20260715_155709.json
```

等级为：A（强意向）、B（中等意向）、C（弱意向）、D（无意向或无效）、X（无法判断，需人工检查）。规则特征词位于 `intention_rater.py` 的 `FEATURE_KEYWORDS`，可按楼盘或账号的话术补充。

## AI 语义分析与人工复核

第二层使用任意兼容 Chat Completions 的大模型接口进行语义评分；第三层会自动生成仅含待人工检查评论的复核队列。先直接编辑 [llm_config.json](E:\github\douyin_comment_exporter\llm_config.json)，填写你自己的服务地址、密钥和模型名：

```json
{
  "base_url": "https://你的接口地址/v1",
  "api_key": "你的密钥",
  "model": "你的模型名"
}
```

保存后直接运行：

```powershell
python ai_intention_rater.py
```

它默认读取最新的第一层 `intention_rated_*.json`，输出全量 AI 结果与 `manual_review_queue_*.csv`。以下情况会标记 `needs_manual_review=True`：AI 返回 X、模型输出不合法、规则判 A 与 AI 判 D 的反向冲突、可能反讽且无法判断、命中关键楼盘简称但模型缺少项目上下文、AI 评分处于 68～74 的 A 级边界，或销售已标注为误判。

评论短、模型评分 50～70、明确无关的 D 级评论和常见询价词本身不会单独进入人工复核。第三层还会在客户综合分处于 68～74 时，将该客户加入客户级复核队列。

销售可在 [human_feedback.csv](E:\github\douyin_comment_exporter\human_feedback.csv) 添加已确认误判的评论，再重跑第二层：

```csv
comment_id,sales_marked_wrong,corrected_grade,note
123456,true,A,销售确认有明确购买意向
```

第二层会把评论文本发送给你配置的模型服务；请仅使用有权处理这些评论数据的接口，并妥善保管 API 密钥。`llm_config.json` 已加入项目 `.gitignore`，避免密钥被意外提交。

AI 评论级队列与客户级队列均会输出 `review_ratio`。当比例超过 20% 时，程序会记录警告，但按当前策略仍会继续导出并生成复核队列。

## 试点运营工具

- `dashboard.py`：本地看板，查看采集统计、AI 结果、客户线索和人工复核；可提交销售纠正反馈。
- `quality_check.py`：根据 `evaluation_labels.csv` 计算明显询价识别的准确率、召回率和 F1；请将示例替换为至少 100 条人工标注数据。
- `purge_data.py`：按 `data_governance.json` 中的保留期限清理历史输出和台账记录。该命令会删除到期数据，请在执行前完成备份。
- `CLIENT_ACCEPTANCE.md`：客户试点前的授权、数据治理、质量和运维验收清单。

当评论入口连续重试失败时，程序会把页面截图和 HTML 保存到 `output/diagnostics/`，供排查选择器变化。

## 输出与限制

- CSV 使用 UTF-8 with BOM，可直接用 Excel 打开；JSON 使用 UTF-8。
- 登录资料只会保存在本机的 `browser_profile/`，程序不会输出 cookie、密码或令牌。
- “全部评论”受页面可加载范围、账号权限、内容删除、风控和平台展示策略限制。程序只导出当前账号在浏览器中实际获得的评论数据。
- 如需包含楼中楼回复，请在开始采集前，在页面内手动展开相应回复；程序会同时记录浏览器收到的回复数据。
- 终端输入采用异步线程等待；每次导出前会等待已收到的评论接口响应解析完成，避免遗漏最后一批数据。
