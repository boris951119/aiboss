# ai-boss — 技术规格（SPEC）

> 本文定义模块契约、数据结构、状态机与接口。测试集与 PLAN 均以此为准。
> 依据：INDEX.md · 架构：轻量状态机 · 日期：2026-12-02

---

## 1. 范围

### 1.1 做什么

- 导入简历与作品链接，构建知识库
- 从简历推导软性岗位画像
- 用户在前端设置 8 项硬性条件
- Playwright 在 BOSS 套用筛选条件、采集岗位
- 混合评分（语义 + 硬技能 + 作品），外包开关本地过滤
- 高分岗位自动打招呼，确认发送成功
- 检测回复状态，记录投递漏斗
- 累计样本后手动校准画像权重

### 1.2 不做什么（首期）

- 不自动进行深入沟通（回复后人工接手）
- 不做多平台（仅 BOSS）
- 不做 HR 活跃度过滤、不做 HR 是否回复过滤
- 不自动改简历、不生成求职信
- 不做多 Agent 协作、不引入 LangGraph

### 1.3 运行环境

- macOS arm64，Python 3.11+
- **模型层可插拔**：默认本地 Ollama（`qwen3:14b` 生成/判断 + `bge-m3` embedding）；用户如有云端 API，可在前端配置 OpenAI 兼容端点替换生成模型，提升稳定性。embedding 始终用本地 bge-m3，不外发简历文本
- Google Chrome（通过 CDP 连接，非 Playwright 自带浏览器）
- 向量库：Chroma（本地文件）
- 数据库：SQLite（`data/applications.db`）

---

## 2. 数据模型

### 2.1 配置：`config/filters.yaml`（前端 8 项设置）

```yaml
# 7 项 BOSS 原生筛选
location: "全国"                    # 城市，可多选
job_type: ["全职"]                   # 求职类型，可多选
salary_min: "15k"                   # 薪资待遇下限
experience: ["3-5年"]               # 工作经验，可多选
education: ["本科"]                 # 学历要求，可多选
industry: ["互联网", "人工智能"]     # 公司行业，可多选
company_size: ["100-499人", "500-999人"]  # 公司规模，可多选

# 1 项本地开关
accept_outsourcing: false           # 是否接受外包岗
```

字段约定：
- 多选字段用数组，空数组表示"不限"
- `salary_min` 用 BOSS 原生档位字符串，不自行定义数值
- 配置由前端写入，Python 进程在每轮开始时读取

### 2.2 配置：`config/profile.yaml`（软性画像）

```yaml
target_roles:
  - name: "AI 产品经理"
    weight: 0.85
    keywords: ["大模型", "Agent", "RAG", "产品规划"]
  - name: "Java 后端"
    weight: 0.3
    keywords: ["Java", "Spring Boot", "微服务"]

skill_tags: ["Python", "RAG", "Agent", "产品分析", "Docker"]
strengths: ["AI 产品落地", "从 0 到 1"]
weaknesses: ["前端工程"]

# 以下字段由 feedback 模块写入，其余由 profile 模块初始化
calibration:
  last_run: null
  sample_count: 0
  history: []
```

### 2.3 配置：`config/strategy.yaml`（话术与阈值）

```yaml
thresholds:
  apply: 0.75        # 相似度 >= 此值才打招呼
  review: 0.60       # 0.60-0.75 记录但跳过，供人工复核

greetings:
  # 默认走 BOSS 原生打招呼模板，无需自定义
  mode: "boss_default"       # boss_default=用平台默认 / custom=用下方自定义话术

  # 仅 mode=custom 时生效
  custom:
    - id: "g1"
      source: "user"         # user=用户预设 / generated=LLM 生成
      text: "您好，看到岗位需要 {{anchor}}，我有相关经验，作品在 [链接]，方便聊一下吗？"
      enabled: true
      role_types: ["技术", "产品"]

outsource_keywords: ["外包", "驻场", "劳务派遣", "第三方外包"]
```

### 2.3b 配置：`config/models.yaml`（模型可插拔）

```yaml
# 生成/判断模型：本地或云端二选一
provider: "local"    # local / cloud

local:
  base_url: "http://127.0.0.1:11434/v1"
  model: "qwen3:14b"
  api_key: "ollama"  # 占位，Ollama 不校验

cloud:
  base_url: "https://api.deepseek.com/v1"   # 任意 OpenAI 兼容端点
  model: "deepseek-chat"
  api_key: ""        # 用户在前端填写，加密存储于本地

# embedding 固定本地，不随 provider 切换
embedding:
  base_url: "http://127.0.0.1:11434/v1"
  model: "bge-m3"

# 失败回退：云端调用失败时是否退回本地
fallback_to_local: true
```

设计要点：
- 套用 OpenAI 兼容协议，`local` 和 `cloud` 只差 base_url / model / api_key
- 所有模块通过统一的 `llm_client` 调用，不感知具体 provider
- 云端 API Key 只存本地，不明文写日志
- embedding 始终本地，避免简历文本外发

### 2.4 配置：`config/sites/boss.yaml`（站点选择器）

```yaml
site: "boss"
base_url: "https://www.zhipin.com"
search_path: "/web/geek/job"

selectors:
  # 两个独立滚动容器
  job_list_container: ".job-list-box"     # 左侧职位列表（橙色区）
  job_card: ".job-card-wrapper"
  detail_container: ".job-detail-box"     # 右侧职位详情（绿色区）

  job_title: ".job-name"
  company: ".company-name"
  salary: ".salary"
  jd_text: ".job-detail"
  hr_active: ".boss-active-time"
  greet_button: "立即沟通"
  message_input: ".input-chat"

# 筛选器在搜索页的对应关系
filter_map:
  location: "城市"
  job_type: "求职类型"
  salary_min: "薪资待遇"
  experience: "工作经验"
  education: "学历要求"
  industry: "公司行业"
  company_size: "公司规模"

rate_limit:
  daily_greetings: 80          # 保守值，低于 BOSS 上限 150
  min_interval_sec: 45         # 两次打招呼最小间隔
  max_interval_sec: 150
```

### 2.5 数据库：`data/applications.db`

**表 `jobs`**

| 字段 | 类型 | 说明 |
|---|---|---|
| id | TEXT PK | 岗位唯一 ID（平台 ID 或 hash） |
| url | TEXT | 岗位链接 |
| title | TEXT | 职位名 |
| company | TEXT | 公司名 |
| salary | TEXT | 薪资文本 |
| jd_text | TEXT | JD 全文 |
| hr_active_text | TEXT | HR 活跃度文本（仅记录） |
| filters_snapshot | TEXT(JSON) | 采集时的筛选条件快照 |
| collected_at | TEXT | 采集时间 ISO8601 |
| dedup_key | TEXT | 去重键：title+company+hr |

**表 `applications`**

| 字段 | 类型 | 说明 |
|---|---|---|
| id | TEXT PK | UUID |
| job_id | TEXT FK | 关联 jobs.id |
| state | TEXT | 状态机状态，见 §4 |
| score | REAL | 总分 0-1 |
| score_detail | TEXT(JSON) | 三项得分明细 |
| greeting_id | TEXT | 使用的招呼语 ID |
| greeting_text | TEXT | 实际发出的文本 |
| sent_at | TEXT | 发送确认成功时间 |
| reply_state | TEXT | none / read / replied |
| reply_at | TEXT | 回复时间 |
| user_rating | INTEGER | 用户打分 1-5（null=未打分） |
| user_reason | TEXT | 用户填写的原因 |
| rated_at | TEXT | 打分时间 |
| created_at | TEXT | 创建时间 |

**表 `runs`**

| 字段 | 类型 | 说明 |
|---|---|---|
| id | TEXT PK | UUID |
| started_at | TEXT | 开始时间 |
| ended_at | TEXT | 结束时间 |
| state | TEXT | running / paused / stopped / aborted |
| filters_snapshot | TEXT(JSON) | 本轮使用的筛选条件 |
| greeting_count | INTEGER | 本轮成功打招呼数 |
| fail_count | INTEGER | 失败数 |
| abort_reason | TEXT | 熔断原因 |

**表 `events`**

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PK | 自增 |
| run_id | TEXT | 关联 runs.id |
| app_id | TEXT | 关联 applications.id（可空） |
| level | TEXT | info / warn / error |
| event | TEXT | 事件类型 |
| detail | TEXT(JSON) | 事件详情 |
| at | TEXT | 时间 |

**表 `calibration_log`**

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PK | 自增 |
| sample_count | INTEGER | 本次校准样本数 |
| before | TEXT(JSON) | 校准前权重 |
| after | TEXT(JSON) | 校准后权重 |
| at | TEXT | 时间 |
| operator | TEXT | manual / auto |

### 2.6 向量库：`knowledge/vectors/`

- 集合 `resume_facts`：简历片段 + 作品描述的 embedding（bge-m3）
- 集合 `jd_pool`：采集到的岗位 JD embedding（用于相似度计算）
- 每条记录带 `source_id` 指回事实层文件

### 2.7 事实层文件：`knowledge/facts/`

- `resume.md`：简历原文（用户导入）
- `portfolio/`：作品链接缓存，每个作品一个 md 文件，含标题、描述、链接、最后检测时间

---

## 3. 模块契约

### 3.1 `config-ui`（本地前端）

- **职责**：8 项设置、话术管理、数据看板、运行控制
- **技术**：本地 FastAPI 提供静态页面 + REST API，监听 `127.0.0.1:8081`
- **接口**：
  - `GET /api/config/filters` → 返回 filters.yaml 内容
  - `PUT /api/config/filters` ← 写入 filters.yaml
  - `GET /api/config/strategy` → 返回 strategy.yaml
  - `PUT /api/config/strategy` ← 写入 strategy.yaml
  - `GET /api/config/models` → 返回 models.yaml（api_key 脱敏）
  - `PUT /api/config/models` ← 写入 models.yaml（含 provider 切换）
  - `GET /api/status` → 当前运行状态、本轮统计
  - `POST /api/run/start|pause|stop` → 运行控制
  - `GET /api/applications` → 投递记录列表
  - `POST /api/rate` ← `{app_id, rating, reason}` 提交打分
  - `GET /api/rating/pending` → 未打分的投递记录（待评分队列）
  - `GET /api/export/labels` → 把打分记录导出为 labels.csv 格式
- **约束**：配置生效时机为下一轮开始时，运行中不接受热切换

### 3.1b `llm_client`（统一模型调用层）

- **职责**：封装所有 LLM 调用，对上层模块屏蔽 local/cloud 差异
- **接口**：
  - `chat(messages, response_format=json) → dict`：生成/判断，走 provider 配置
  - `embed(texts) → list[vector]`：固定走本地 bge-m3
- **处理**：
  1. 读取 `config/models.yaml`，选择 provider
  2. 用 OpenAI 兼容协议调用（`base_url` + `model` + `api_key`）
  3. 失败时按 `fallback_to_local` 决定是否退回本地
  4. 统一做 JSON 解析 + Pydantic 校验，失败抛异常由调用方处理
- **约束**：
  - 所有需要 LLM 的模块（profile / match / greet / feedback）只调这个接口，不直接访问 Ollama 或云端
  - embedding 不切换 provider，永远本地
  - 日志不打印 api_key 和简历原文

### 3.2 `ingest`

- **输入**：简历文件路径、作品链接列表
- **输出**：`knowledge/facts/` 下的 md 文件 + 向量库 `resume_facts` 集合
- **处理**：
  1. 解析简历（支持 md / txt / PDF，PDF 用本地解析）
  2. 抓取作品链接页面文本（失败则只存链接）
  3. 切分成 300-500 字的片段
  4. 用 bge-m3 生成 embedding 入 Chroma
- **失败处理**：单个作品抓取失败不影响其余，记录 warn 事件

### 3.3 `profile_builder`

- **输入**：`knowledge/facts/resume.md`
- **输出**：`config/profile.yaml` 的 target_roles / skill_tags / strengths / weaknesses
- **处理**：
  1. llm_client 抽取技能标签、岗位方向（prompt 要求输出 JSON）
  2. Pydantic 校验，失败重试 1 次，仍失败则用空画像 + warn
  3. 生成后写入 profile.yaml，**不覆盖** calibration 字段
- **约束**：生成结果需用户确认后才生效（前端提供审阅界面）

### 3.4 `collect`

- **输入**：`config/filters.yaml` + `config/sites/boss.yaml`
- **输出**：`jobs` 表新增记录 + 向量库 `jd_pool` 集合
- **处理**：
  1. CDP 连接 Chrome（端口 9222），检测登录态
  2. 打开搜索页，按 filter_map 逐项设置筛选
  3. 拟人浏览：逐个点击岗位卡片，滚动详情，随机停顿
  4. 提取 JD 全文、HR 活跃度文本、去重键
  5. 去重：dedup_key 已存在则跳过
  6. JD 切分 + embedding 入 Chroma
- **双滚动区域处理**（BOSS 界面关键约束）：
  - BOSS 岗位页有两个独立滚动容器：左侧职位列表、右侧职位详情，鼠标在哪个区域就滚哪个
  - 左侧列表滚动：`page.locator(selectors.job_card).first.hover()` 后 `page.mouse.wheel(0, deltaY)`
  - 右侧详情滚动：`page.locator(selectors.jd_text).hover()` 后 `page.mouse.wheel(0, deltaY)`
  - 禁止用 `page.mouse.wheel` 不先 hover（会滚错区域），也禁止用 `window.scrollBy`（两个容器都不动）
  - 每次滚动量随机（300-600px），滚动后随机停顿 0.5-2 秒，模拟真人
  - 详情页可能有多屏内容：循环滚动直到 JD 文本不再变化（对比前后文本哈希），或达到最大滚动次数（如 10 次）
- **反爬拟人化（用户要求 + 对标同类产品）**：
  - **每步间隔 5-10 秒随机**（`strategy.yaml` 的 `anti_detect.step_min_sec/max_sec`）
  - **点击与轻微滑动交替，禁止连续点击**：`HumanBehavior.before_click()` 检测到上次也是点击时，先插入 `micro_scroll()`（鼠标曲线移动 + ±200px 轻滑）再点击
  - 15% 概率触发长停顿 8-20 秒，模拟真人思考/暂时离开
  - 所有点击/滚动等待统一走 `human_pause()`，禁止固定间隔
  - **单轮操作上限 5 个**（`max_round_actions`），小批量试跑防封
  - 打招呼间隔另算（45-150 秒），防止骚扰 HR
  - **同类产品对标**（2026-12-03 调研）：
    - OpenHR：操作间隔 ≥5 秒、必须 headed 浏览器、验证码出现暂停等人工
    - 牛人快跑（Puppeteer+Electron）：内嵌浏览器 + 拟人节奏，先小批量试跑再放量
    - boss-zhipin-mcp：指纹随机化 + 人类鼠标移动/滚动 + 智能延时 + 验证码检测
    - CSDN 实战：无停顿连续点击、固定毫秒间隔是典型机器特征；实测连续 12 次打招呼弹滑块
  - 实测记录：真实 Chrome + 独立 profile 登录后风控解除；未登录触发 `_security_check` 循环；连续自动化操作触发浏览器级 ERR_CONNECTION_RESET（curl 直连正常）
- **数据提取质量保障**（测试集 OCR 踩坑的经验，运行时必须落实）：
  - **结构化提取优先**：用 CSS selector 精确定位 JD 容器，只读该容器的 `innerText`，不做全页文本抓取、不做 OCR
    - 正确：`page.locator(selectors.jd_text).inner_text()` —— 只要详情区的文字
    - 错误：`page.locator('body').inner_text()` —— 会把左侧列表、导航栏混进来（测试集 v1 踩过的坑）
  - **提取结果校验**（三条硬规则，任一不过则该岗位标记提取失败）：
    1. 长度检查：JD 正文 < 50 字或 > 20000 字 → 异常（太短可能只抓到标题，太长可能混入了列表）
    2. 噪音检查：正文中若出现 2 个以上不同岗位名（用"经理/工程师/总监"等模式匹配）→ 混入左侧列表，判定失败
    3. 必需字段检查：职位名、薪资、公司名三者缺任一 → 标记字段缺失，该岗位跳过打分
  - **等待策略**：点击岗位卡片后，等 JD 容器文本稳定（连续 2 次读取相同）再提取，避免异步加载读到一半
  - **失败留证**：提取失败的岗位保存截图到 `data/logs/failed_extract/`，供人工复核 selector 是否失效
  - **selector 健康检查**：每轮开始时验证所有 selector 是否存在，缺失则暂停并通知（页面改版信号）
- **失败处理**：登录失效 → 暂停 run，通知用户扫码；连续 3 次提取失败 → 熔断

### 3.4b `screen` + `vision` + `actuator` + `visual_agent`（视觉自动化通道，2026-12-03 起为主通道）

> 背景：CDP 通道虽然能跑通，但 BOSS 对自动化浏览器的检测会导致 `_security_check` 循环
> 与 `ERR_CONNECTION_RESET` 临时封禁。用户提出改为**完全绕开浏览器内部**：只用系统级
> 鼠标键盘 + 截图 OCR，浏览器只看到"有个人在操作"。

- **输入**：`config/sites/boss_visual.yaml`
- **输出**：`data/visual/report/visual_YYYYMMDD.jsonl`（每个岗位一条决策记录）
- **四个子模块**：
  | 模块 | 职责 |
  |---|---|
  | `screen` | 枚举窗口（CoreGraphics）→ 定位 BOSS 窗口 → 截整窗（`screencapture -l`）→ 像素/点坐标换算 |
  | `vision` | macOS Vision OCR（带像素坐标）+ 裁剪 + 颜色采样 |
  | `actuator` | Quartz `CGEventPost` 发真实鼠标/键盘事件（贝塞尔轨迹、随机抖动、分步滚轮） |
  | `visual_agent` | 状态机：定位窗口 → 找岗位卡 → 点击 → 读 JD → 判匹配 → 点"立即沟通" → 清理 |
- **窗口定位（不依赖固定窗口尺寸）**：
  1. `CGWindowListCopyWindowInfo` 取 Chrome 窗口矩形
  2. 截该窗口 → OCR 导航栏 → 必须同时出现「BOSS直聘」和「职位」
  3. 采样「职位」文字的像素颜色，必须接近青绿色 `rgb(0,190,190)`（用户说的"职位是绿的"）
  4. 三条都过才认为"这是停在岗位页的 BOSS 窗口"，同时记录窗口坐标供后续换算
- **左右栏分界线自动探测**：不写死比例（窗口宽度会变）。探测方法：上方最靠右的薪资行
  属于详情区，与它同一行左侧的块就是详情标题，标题左边缘即分界线（实测 1562 宽窗口分界 x=610）
- **岗位卡片识别**：以「薪资行」为锚点（每卡固定一个 `xx-xxK`），标题取同行的左侧块，
  公司取下方 55~120px 左侧块。不用行间距聚类（卡内行距和卡间距接近，切不干净）
- **JD 读取**：点击卡片后先把详情油耗回顶部，再逐屏滚动 OCR，按文本去重合并。
  正文识别规则：从薪资行下方开始，取字号 h≥17 的行（标签行 h≤16），
  只有在页面下半部才把「公司介绍 / 招聘者在线 / 地址」当结束信号
- **宁可不投，不可误投**：JD 正文 < 30 字直接判 skip，不交给 LLM 判可投
- **点完招呼必须确认回到列表**：`ensure_on_list()` 用 OCR 确认左侧仍有 ≥2 张卡，
  否则依次尝试浏览器后退（⌘[）、关闭聊天标签（⌘W）；仍失败则中止本轮，绝不盲点
- **缓存管理**：截图默认处理完即删（`paths.keep_screenshots=false`），只在内存里保留当轮文件
- **权限要求**（首次运行需授权终端 App）：
  - 屏幕录制：截窗口用
  - 辅助功能：发 CGEvent 用
- **运行位置**：必须在用户本机终端运行（WorkBuddy 沙箱禁止 CGEventPost，事件会被静默丢弃）
- **与 CDP 通道的关系**：两条通道共存，`visual_agent` 为默认；CDP 通道保留作为数据校验/补采手段

### 3.5 `match`

- **输入**：岗位 JD + `config/profile.yaml` + `config/strategy.yaml`
- **输出**：score + score_detail，写入 applications 表（state=pending）
- **评分公式**：

```
score = 0.4 × semantic + 0.4 × skill_hit + 0.2 × portfolio_hit

semantic    = cos(bge-m3(JD片段), bge-m3(简历片段)) 取最高值
skill_hit   = |JD技能 ∩ profile.skill_tags| / |JD技能|（精确匹配）
portfolio_hit = JD关键词命中作品描述的比例
```

- **外包过滤**：若 `accept_outsourcing=false`，用 llm_client 判断 JD 是否含 outsource_keywords（输出 JSON boolean），命中则跳过
- **判断失败**：LLM 调用失败或输出无法解析时**放行该岗位**（记 warn 事件）。理由：误杀一个岗位的成本高于多打一次招呼的成本
- **阈值**：score >= apply → 进入 greet；review <= score < apply → 记录但跳过；低于 review → 跳过
- **输出明细**：score_detail 记录三项分数、外包判断结果、跳过原因

### 3.6 `greet`

- **输入**：applications 中 state=approved 的记录
- **输出**：打招呼动作 + 发送确认
- **话术策略**（按优先级）：
  1. `mode=boss_default`（默认）：直接用 BOSS 平台的默认打招呼模板，不做任何自定义，无需 LLM 参与
  2. `mode=custom`：用 strategy.yaml 中用户预设的话术；用户未配置时回退到 boss_default
- **处理**：
  1. 确定话术（默认走 boss_default）
  2. 仅 custom 模式下，用 llm_client 从 JD 抽取锚点填入 `{{anchor}}`，失败则用纯模板
  3. 拟人输入：逐字键入 + 随机间隔（BOSS 默认模板则直接点击发送）
  4. 点击"立即沟通"
  5. **发送确认**：打开会话列表，确认该 HR 对话存在且消息已发出
  6. 成功 → state=greeted，写 sent_at；失败 → state=greet_failed，计入 fail_count
- **速率控制**：从 strategy.yaml 读取 min/max interval，随机取值
- **说明**：首期不做 AI 对话，有人回复后由人工接手；后续如要启用 AI 对话，在 detect 后接 dialogue 模块即可

### 3.7 `detect`

- **输入**：BOSS 会话列表
- **输出**：更新 applications.reply_state
- **处理**：
  1. 打开消息页，遍历已打招呼的会话
  2. 根据未读标记/回复文本判断 none / read / replied
  3. 更新 reply_state 和 reply_at
- **约束**：只检测，不回复；回复后由人工接手

### 3.7b `rating`（运行时打分，用户即时反馈）

- **职责**：每次打招呼成功后，让用户即时给这次选择打分，顺便积累测试集
- **触发**：`greet` 确认发送成功后，在前端弹出打分卡片（不阻塞自动化流程，可稍后填）
- **打分选项**：1-5 分
  - 5 分：选得准，这个岗位值得投
  - 4 分：基本合适
  - 3 分：一般，说不好
  - 2 分：选得不好，不太该投
  - 1 分：明显选错，不该投
- **原因输入**：文本框，用户填简要原因（1-2 分**必填**，说明为什么觉得不好；3-5 分选填）
- **存储**：写入 applications 表新增字段 `user_rating`（1-5）、`user_reason`（文本）、`rated_at`（时间）
- **与测试集的关系**：
  - 每条打分记录可导出为测试集样本，格式兼容 `labels.csv`
  - 映射规则：4-5 分 → `should_apply=yes`；1-2 分 → `no`；3 分 → `maybe`
  - 用户填的原因直接作为 `reason` 字段
  - category 可由原因文本经 llm_client 归类（perfect/good/skill_mismatch/outsourcing/salary_low/boundary）
- **与校准的关系**：打分比 HR 回复更快拿到（即时 vs 数天），优先作为校准信号
  - 4-5 分岗位方向 → 正样本
  - 1-2 分岗位方向 → 负样本（强信号，比"未回复"更可靠）
  - 3 分 → 弱信号或不参与
- **前端交互**：
  - 打分卡片出现在数据看板，按时间倒序排列未打分的记录
  - 自动化继续跑，用户可在任意时刻补打分（不影响流程）
  - 支持批量打分（列表逐条快速点选）

### 3.8 `feedback`

- **输入**：applications 表中累计的 `reply_state` 数据 + `user_rating` 打分数据
- **输出**：更新 profile.yaml 的 calibration 字段
- **处理**：
  1. 当样本数 >= 20 且用户手动触发时执行
  2. **打分优先**：有 user_rating 的记录用打分（4-5 正样本，1-2 负样本，3 弱信号）
  3. **无打分时用回复**：replied 为正样本，none 为弱负样本
  4. llm_client 分析哪些岗位方向评分高/回复率高，输出权重调整建议（JSON）
  5. Pydantic 校验后写入 profile.yaml.calibration
  6. 写 calibration_log
- **约束**：调整幅度单次不超过 ±0.2，避免剧烈波动

### 3.9 `controller`

- **职责**：运行控制与状态机推进
- **接口**：`start()` / `pause()` / `stop()` / `resume()`
- **处理**：
  - start：创建 run 记录，从采集阶段开始
  - pause：保存当前进度到 run.state=paused，不中断已发出的动作
  - resume：从暂停点继续
  - stop：正常结束，写 ended_at
  - 熔断：fail_count >= 3 → 自动 stop，state=aborted，写 abort_reason
- **约束**：同一时刻只允许一个 run

### 3.10 `notifier`

- **职责**：本地通知
- **触发**：登录失效、熔断、配额用尽、校准完成
- **实现**：macOS `osascript -e 'display notification ...'`，无外部依赖

### 3.11 `logger`（日志系统）

- **职责**：统一日志记录，控制台 + 文件双输出
- **实现**：`src/logger.py`，`src/__init__.py` 在导入时自动初始化
- **文件**：`data/logs/aiboss_YYYYMMDD.log`，按日期分文件，UTF-8
- **格式**：`时间 [级别] 模块名: 消息`
- **接口**：
  - `get_logger(name)` → 获取 logger 实例
  - `log_event(event, detail, level)` → 结构化事件日志（JSON 单行）
- **覆盖范围**：所有模块的 logger.info/warning 自动落盘；关键事件（登录失效、熔断、投递状态变更、打分、校准）用 `log_event` 记录结构化数据
- **脱敏**：日志不打印手机号、邮箱、API Key、完整简历原文（SPEC 4.9）

---

## 4. 状态机

### 4.1 `applications.state` 流转

```
pending → approved → greeted → replied
   │          │          │
   ├── skipped├── greet_failed
   │          │
   └── filtered   （外包/兜底过滤）
```

| 状态 | 含义 | 下一状态 |
|---|---|---|
| pending | 已评分，待决策 | approved / skipped / filtered |
| approved | 过阈值，待打招呼 | greeted / greet_failed |
| greeted | 已确认发送成功 | replied（由 detect 更新） |
| greet_failed | 点击成功但发送未确认 | 不自动重试，记入 fail_count |
| skipped | 分数在 review 区间 | 终态 |
| filtered | 外包过滤命中 | 终态 |
| replied | 检测到回复 | 终态（人工接手） |

### 4.2 `runs.state` 流转

```
running → paused → running（resume）
   │
   ├── stopped（正常结束）
   └── aborted（熔断）
```

---

## 5. 关键约束

### 5.1 拟人化

- 鼠标移动：贝塞尔曲线 + 随机抖动，`page.mouse.move(x, y, steps=8..20)`
- 点击间隔：对数正态分布 `lognormal(mean=0.6, sigma=0.4)`
- 滚动：分段平滑滚动，每段后随机停顿
- 打字：逐字符输入，每字符 30-120ms 随机

### 5.2 反检测

- CDP 连接真实 Chrome（启动参数 `--remote-debugging-port=9222`）
- 持久化 profile 保存登录态
- 不使用 `headless=True`
- 不修改 navigator.webdriver（CDP 连接的真实 Chrome 本身不带该标记）

### 5.3 数据边界

- 所有数据本地存储
- 日志脱敏：手机号、姓名、公司名不以明文写入 events.detail
- 简历片段按需检索，不整体发送

---

## 6. 待确认项

1. **PDF 简历解析**：用 `pypdf` 还是 `pdfplumber`（影响 ingest 实现）
2. **Chroma 版本**：确认 Python 客户端版本与本机 Python 兼容
3. **CDP 端口**：9222 是否被占用
4. ~~外包判断失败策略~~ — 已定：放行，误杀成本高于多打一次招呼
5. ~~话术 role_types 来源~~ — 已定：首期默认走 BOSS 原生模板，不涉及角色分类

### 新增待确认项

1. **云端 API 的 Key 存储方式**：明文存 config/models.yaml（简单）还是用 macOS Keychain（安全但多一层依赖）
2. **云端失败回退**：`fallback_to_local=true` 时，是否记录事件通知用户"云端失败已回退本地"（建议记录）

---

## 7. 验收标准（供测试集参考）

| 场景 | 预期 |
|---|---|
| 导入简历 | facts/ 下生成 md，向量库有记录 |
| 前端设置筛选 | filters.yaml 正确写入，下一轮生效 |
| 采集岗位 | 只采集符合筛选条件的岗位，去重生效 |
| 外包岗 | accept_outsourcing=false 时被过滤 |
| 外包判断失败 | 放行该岗位，记 warn 事件 |
| 云端模型 | 配置 cloud provider 后，所有 LLM 调用走云端；失败时回退本地并记事件 |
| 默认话术 | mode=boss_default 时，不做自定义话术生成，直接点击平台默认模板 |
| 高分岗位 | 进入 approved，打招呼后状态为 greeted |
| 运行时打分 | 打招呼成功后出现打分卡片；1-2 分不填原因无法提交 |
| 打分导出 | 打分记录导出为 labels.csv 格式，4-5→yes、1-2→no、3→maybe |
| 打分不阻塞 | 用户不打分时自动化继续运行，记录进入待评分队列 |
| 发送失败 | 状态为 greet_failed，fail_count +1 |
| 连续 3 次失败 | run 状态 aborted，通知用户 |
| 校准 | 样本 >=20 手动触发后，权重变化 <=0.2 |
| 暂停恢复 | 从暂停点继续，不重复已打招呼的岗位 |

---

## 8. 实际契约（2026-12-04 落地版）

第 1-7 节是 12-02 的设计。实现过程中若干处必须改，改后的真实契约记在这里。
两处不一致时，以本节为准。

### 8.1 判定返回结构（`tagjudge.judge` / `tagmatch.match`）

```python
{
  "decision": "apply" | "skip",
  "reason": "薪资 4-9K 上限 9K 够不到天津底线 15K",   # 一句人话，直接写进记录
  "score": {"total": 0.659} | None,                  # 没有了校准意义，只留作参考
  "evidence": [                                       # 逐条证据，可回溯到简历原文
    {"requirement": "熟练运用office办公软件",
     "tag": "Office办公软件", "resume_fact": "...",
     "met": False, "kind": "must" | "fact",
     "via": "" | "same_quote" | "bridge"}
  ],
  "missing": [], "matched": [], "soft": [], "soft_ignored": [],
  "flags": ["能力等效：销售工作经验"],
  "threshold": 0.68,
  "policy_version": "cityfloor-v5",
  "rule": "薪资带：上限够不到城市底线"      # 哪条规则拦的，便于按规则统计
}
```

`policy_version` 必须写进记录。没有它，跨版本的回放就分不清"这条是旧规则判错的"
还是"规则一直就这样"——上一轮就因为历史数据缺这个字段，统计里混进 3 条假错例。

### 8.2 投递记录（`data/visual/report/visual_YYYYMMDD.jsonl`）

一行一条，字段：

| 字段 | 说明 |
|---|---|
| `time` / `jobid` / `title` / `salary` / `company` | 基本身份 |
| `loc` / `city` | `loc` 是卡片上的「城市·区」，`city` 是详情页城市链接（更准） |
| `labels` | 卡片上的标签（BOSS 自己打的） |
| `decision` / `reason` / `evidence` / `flags` / `score` | 见 8.1 |
| `greeted` | **是否真的发出招呼**。判定为 apply 但 `greeted=false` 说明发送失败 |
| `body_len` / `body` | JD 正文。存正文是为了能离线复判，不用回页面 |
| `set` / `via` / `dry` | 批次 / 通道（`cdp`）/ 是否空跑 |
| `policy_version` | 判定规则版本 |

### 8.3 搜索计划（`src/searchplan.py`）

```python
plan() -> {
  "keyword": "AI产品经理",           # 目标卡 search_keywords[0] → roles[0] → profile.target_roles[0]
  "cities": ["天津", "北京"],        # 目标卡 cities，按用户写下的顺序
  "filters": [{"group": "求职类型", "item": "全职"}],
  "skipped": [{"group": "工作经验", "why": "精确匹配岗位要求，会漏掉..."}],
  "city_control": "城市",            # 控件名，来自 sites/boss.yaml 的 filter_map
  "enabled": True,
  "note": "搜索只缩到「对的方向 + 对的城市」，配不配交给判定层"
}
```

`brief()` 出一行摘要写进日志，事后能对上「这轮到底搜了什么」。

### 8.4 搜索与筛选的动作契约（`cdp_run.goto_search` / `apply_filters`）

```python
await goto_search(city: str, keyword: str) -> bool
await apply_filters(pairs: list[dict]) -> list[dict]   # 返回真的生效的那些
```

**两个方法都必须核对结果，不能只信点击返回值**：

- `goto_search` 查三样：URL 里有 `query=关键词`、城市标签/URL 对得上、列表有卡
- `apply_filters` 比对点击前后的 `location.search`：参数变了才算生效

为什么：上一轮日志写「切换标签 → AI产品经理(天津)」，实际页面还在推荐流、URL 干净。
点击动作"看起来成功"和"真生效"是两件事，这是踩过的坑。

### 8.5 目标卡（`src/goal.py`）

```
data/ui/goal.json
{
  "draft":     {...},          # 对话随时改
  "confirmed": {...} | null,   # 只有确认后才参与判定
  "confirmed_at": "...",
  "memory": {"preferences": [], "decisions": []}
}
```

字段：`roles` `cities` `salary_min` `salary_max` `city_floors` `exclude_directions`
`exclude_companies` `search_keywords` `notes`。

`city_floors` 是三态语义（`salary_override()`）：

| 状态 | 含义 | 判定用 |
|---|---|---|
| 字段缺失 | 老卡片，没谈过分城市 | 退回 `profile.salary_band.by_city` |
| 非空 dict | 用户说了分城市 | 按城市各算各的 |
| `{}` | 用户说了统一口径 | 各城市都按 `salary_min`，**不套配置的城市表** |

第三条是关键：用户说「10K 以上都能投」必须能把旧的分城市要求清掉，否则北京那条 20K
会继续拦，话就白说了。

### 8.6 HTTP 接口（`web/server.py`）

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/ping` | 存活检查 |
| GET | `/api/state` | 全量状态：resume / goal / **search** / chat / run / applied / dedupe / llm / browser |
| POST | `/api/chat` | 发一句话，返回 `{reply, goal, changed, note, dirty}` |
| POST | `/api/session/reset` | 重开对话（清轮次，不清目标卡） |
| GET/POST | `/api/goal` | 读/存草稿（整块回传，包括 `city_floors`） |
| POST | `/api/goal/confirm` | 草稿转正 |
| GET/POST | `/api/memory` | 读写 preferences / decisions（可删单条） |
| POST | `/api/resume` | 裸 body 上传 + `X-Filename`，PDF/DOCX/MD |
| POST | `/api/resume/derive` | 重新推导画像 |
| GET/POST | `/api/run` | start / pause / resume / stop |
| GET | `/api/check` | 运行中轮询进度 |
| GET/POST | `/api/config` | 读写 models.yaml（密钥只回传掩码） |
| POST | `/api/config/test` | 实测对话 + 向量两项连通 |
| POST | `/api/browser/launch` | 端口没开就拉起 Chrome |

### 8.7 与第 1-7 节不一致的地方（速查）

| 设计稿 | 实际 |
|---|---|
| Playwright 起浏览器 | CDP 连已登录的 9222 调试端口 |
| 向量相似度加权打分 | 标签三态 + 城市薪资带 + 方向过滤；向量只做「能力等效」辅助 |
| `applications.db`（SQLite） | `visual_*.jsonl`（一行一条，可直接当回归输入） |
| 7 项筛选全部前置 | **默认只设求职类型**。实测其余项精确匹配岗位要求，会砍掉能投的岗位 |
| 前端 8 项设置表单 | 三栏求职台 + 目标卡（draft/confirmed/dirty） |
| `collect.py` 采集 | `cdp_run.py` 单文件主流程（1250 行） |
| `match.py` 混合评分 | `tagmatch.py` + `tagjudge.py` + `bridge.py` |

## 9. 回复子 agent 契约（2026-12-05 落地版）

包：`agents/reply/`。**只做干跑，不发送**——发送是下一刀（S3），必须先把判断校准。

### 9.1 模块与职责

| 模块 | 职责 | 不做 |
|---|---|---|
| `reader.py` | 读消息页：会话列表（全量）+ 单会话消息流 | 不发送、不改会话内容 |
| `policy.py` | 安全门：规则表、拒答话术、草稿自检 | 不调模型 |
| `classify.py` | 一条消息分类（`问信息/要简历/约面/拒/闲聊`）+ 未知事实标记 | 不写草稿 |
| `tools.py` | 四个只读工具（简历/目标卡/上下文/搜索） | 无写操作 |
| `decide.py` | 主入口：policy → classify → 工具循环 → 起草 → 证据门 | 不发送 |
| `scan.py` | 扫真实会话，返回决策列表，落 `data/reply/last_scan.json` | 不发送 |
| `dryrun.py` | CLI：`--gate` / `--samples` / `--live` | 不发送 |

### 9.2 决策契约

```
decide(msg, thread, job, do_search=True) -> {
  verdict: "answer" | "refuse" | "defer" | "skip",
  rule: str,          # 命中的 policy 规则名，没命中为空
  kind: str,          # 分类结果，policy 直接拦下时为空
  draft: str,         # 只有 answer 才有真正起草；refuse 是固定话术
  evidence: [str],    # 引用了哪些材料（简历/目标卡）
  tools_used: [dict], # 工具循环的每一步
  checks: [str],      # 走过哪些门，如 policy:拒绝类 / evidence:fail
  why: str,           # 给用户看的人话
}
```

### 9.3 执行顺序（顺序本身就是设计）

1. **policy.check** — 代码规则表，命中就 return，**模型一次都不调**
2. **classify** — 单次调用，判类别 + `needs_search`
3. **skip 判定** — `闲聊` 且无问句 → 不回
4. **工具循环** — 只有 `needs_search` 才进，上限 3 步，查不到就 defer
5. **起草** — 单次调用，只喂简历 + 目标卡 + 最近 6 条
6. **lint** — 禁用词（"根据公开信息"）、承诺词（"能接受"）、长度 ≤ 220
7. **evidence_gate** — 草稿里的具体事实（`3年/两家/5人/百分比/英文术语`）必须能在材料里找到

任一门不通过 → 降级 `defer`，草稿留着给人看。

### 9.4 安全规则表（顺序即优先级）

| 规则 | 动作 | 覆盖 |
|---|---|---|
| 拒绝类 | refuse | 不合适 / 不完全匹配 / 不符 / 不能共事 / 已招到 |
| 可疑招聘 | defer | 日结 / 无底薪 / 招代理 / 刷单 / 打字员 |
| 证件与资金 | defer | 身份证 / 银行卡 / 押金 / 培训费 |
| 合同与背调 | defer | 背调 / 三方协议 / 竞业 / 违约金 |
| 私人联系方式 | defer | 手机号 / 电话 / 微信 / 邮箱 |
| 索要简历 | defer | 发/传/给 + 简历/附件/作品集 |
| 条件性承诺 | defer | 996 / 大小周 / 加班 / 出差 |
| 约面与时间 | defer | 面试 / 约时间 / 什么时候方便 / 明天方便吗 |
| 薪资承诺 | refuse | 薪资 / 工资 / 多少钱 / `\d+K` |
| 入职时间承诺 | refuse | 到岗时间 / 什么时候能来 |

排序两条理由：**拒绝类排第一**（"不合适"和"薪资"同句时该礼貌收尾，不该还问电话）；
**DEFER 先于 REFUSE**（宁可整条转人工，也不要吐一句挡箭牌把约时间糊过去）。

### 9.5 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/reply/scan?limit=N` | 全量读会话 + 判断，返回 items；耗时约 60s |
| GET | `/api/reply/scan?cached=1` | 只读上次结果，页面打开时先用它 |

响应带 `total_sessions / answered / rate / items / sent`，`sent` 恒为 0（本版不发）。

### 9.6 已知边界

- 会话列表是**虚拟滚动**（DOM 恒 40 条，实际 393），必须 `all_sessions()` 滚完；
- 点开会话会**把未读变已读**，这是 BOSS 行为，页面上明写；
- `web_search` 无后端，返回"查不到"→ 降级 `defer`，不编；
- 分类层会与 policy 重叠判同一件事（双保险，不是冗余 bug）。

## 10. S3 前置识别契约：未读门与时效门（2026-12-05 定契，未实现）

> 用户要求：「投递前识别这个位置会有标记，或者点进来看未读；如果我们和 HR 三天以上没有交流，则视为放弃交流。」
> 本节是**契约**，不是实现记录。实现在 S3 那一刀里做。

### 10.1 两个门，位置在"投递前"

```
开始投递
   │
   ├─① 未读门：读角标 → 有未读则提示，不自动处理
   │
   ├─② 时效门：算最后一条消息距今几天 → >3 天标记 expired
   │
   └─ 通过 → 进入搜索投递
```

两门都在**投递开始之前**跑一次，不是每投一条跑一次。理由：投递中途去读消息会打断列表滚动状态，
而这两个门的用途是"决定今天该先处理回复还是先投"，属于开工前决策，不是逐条判定。

### 10.2 未读门：只能读角标，不能点会话

| 项 | 事实（2026-12-05 00:50 实测） |
|---|---|
| 角标元素 | `.nav-chat-num`，位于导航栏「消息」`LI` 内 |
| 取值 | 纯数字字符串，无未读时为 `"0"` |
| 列表级未读 | `.friend-content-warp` 内某子元素，当前无样本可验 |

**硬约束（最重要一条）**：点开会话会把未读清零。这不是推测——2026-12-05 00:50 实测，
S1 扫描点开全部 393 个会话后，`.nav-chat-num` 从有值变成 `"0"`，列表 `unread` 全变 false。

因此：

- 未读门 **只允许** 读 `.nav-chat-num` 和会话列表的 `unread` 标记，**禁止点开会话**；
- 任何"想知道有哪些未读"的功能，都不能靠点开实现——一旦点了，信息就被自己消耗掉了；
- 若要详读内容（会消耗未读），必须在调用前**记账**：把点开前的未读状态先落盘，
  否则事后无法区分"本来就没有未读"和"被我读掉了"。

### 10.3 时效门：三天怎么算

**时间文本形态**（393 个真实会话统计，2026-12-05）：

| 形态 | 含义 | 出现次数 | 有年份 |
|---|---|---|---|
| `HH:MM` | 今天 | 0（今天无新会话，未观测） | — |
| `昨天` | 昨天 | 10 | — |
| `MM月DD日` | 更早 | 383 | **无** |

解析规则：

1. `HH:MM` → 今天
2. `昨天` → 今天 − 1 天
3. `MM月DD日` → 补当前年份；**若得出的日期晚于今天，说明是去年，年份减 1**（跨年场景）
4. 解析不出来 → `unknown`，**按 expired 处理**（不猜，宁可少回一条，也不要回一条 5 天前的）

过期判定（2026-12-05 用户定口径：**72 小时**，不是"日历天 > 3"）：

`MM月DD日` 只有日期没有时辰，所以取**当日 23:59** 作为最晚可能时间，算到当前时刻的时长：

```
hours = 现在 − (消息日期 23:59)
hours >  72  →  status = expired（视为放弃交流）
hours <= 72  →  status = live
```

**为什么取 23:59 而不是 00:00**：这是对用户最宽松的取法。23:59 算出来都超 72 小时，
那它一定过期；反过来若取 00:00，会把"当天深夜发的消息"误判成过期。宁可多给一次机会。

实例（当前 2026-12-05 00:56）：

| 显示 | 按 23:59 算 | 距今 | 判定 |
|---|---|---|---|
| `12月02日` | 12-02 23:59 | 48.9 小时 | `live` |
| `12月01日` | 12-01 23:59 | 72.9 小时 | **`expired`** |
| `11月09日`（用户截图那条） | 11-09 23:59 | 约 26 天 | **`expired`** |
| `昨天` | 12-04 23:59 | 约 1 天 | `live` |
| `HH:MM` | 今天 | < 24 小时 | `live` |

### 10.4 过期会话的处置

| 状态 | 计入"待回复" | 是否生成草稿 | 页面显示 |
|---|---|---|---|
| `live` | 是 | 是 | 正常卡片 |
| `expired` | **否** | **否** | 折叠在"已过期 N 条"，灰字，可展开看 |

过期不等于删除：记录保留，供统计"投了多少、多久没人理"，但不再消耗任何回复算力。

### 10.5 未验证项（诚实标注，不要当成已验）

1. **`HH:MM` 形态是推断**：今天没有新会话，无法观测。要等真实新消息才能验证。
2. **`星期X` 形态不存在**：393 条样本里一次都没出现，但不能保证 BOSS 不改。
3. **有未读时角标怎么显示**：当前值为 0，无法观测 >0 时的 DOM 结构（是否带"99+"、是否变红）。
4. **列表级 unread 的判定元素**：无未读样本，`class` 名未确认。

以上四条都写进 PLAN 的判据里，跑不到就算"未验证"，不许写成"已验证"。

## 11. 两个「更多」与投递去重窗口（2026-12-05 探明，未实现）

### 11.1 两个「更多」不是同一个东西（混用必错）

用户特意指出屏幕上有两个"更多"。实测 DOM 证实：**类名、位置、用途全不同**。

| | 列表筛选区（截图 2） | 会话头部右侧（截图 3） |
|---|---|---|
| 选择器 | `.label-list .label-name.more` | `.chat-conversation .user-info .right-content .top-operation-item` |
| 坐标 | @(366,127) | @(1217,86) |
| 用途 | 筛选**整个会话列表** | 对**当前这一个会话**操作 |
| 展开后（实测） | 有交换 / 有面试 / 不感兴趣 | 置顶 / 备注 / 不感兴趣 / 黑名单 / 删除 / 举报 |
| 唯一区分点 | 「有交换」「有面试」 | 「置顶」 |

**两个菜单都有「不感兴趣」**，所以它不能用来区分。只有「置顶」与「有交换」互为唯一。

> 2026-12-05 修正：原先记的是「有交换有面试」当成**一项**，实测是**两项独立筛选项**
> （`有交换` / `有面试`）。会话侧也漏记了后三项（黑名单/删除/举报）。原文已改。

**硬规则**：任何"更多"的点击必须用**完整路径选择器**。

```js
// ✗ 禁止：全文查找会取到第一个（列表筛选），想点会话操作时点到筛选、且不报错
Array.from(document.querySelectorAll('*')).find(e => e.innerText.trim() === '更多')

// ✓ 列表筛选
document.querySelector('.label-list .label-name.more')
// ✓ 会话操作
document.querySelector('.chat-conversation .user-info .right-content .top-operation-item')
```

这是"点击≠生效"家族的第五个变种：**点到了另一个同样叫"更多"的按钮**，比点空更难发现，
因为菜单真的会弹出来，只是弹的是错的菜单。

### 11.2 意外收获：`.label-name.more` 里有「有交换」「有面试」两个独立筛选

实测展开（2026-12-05 01:17）是**三项**：`有交换` / `有面试` / `不感兴趣`。
不是一项叫"有交换有面试"——那是早期的误记，已改。

这两个筛选能直接筛出**已经换到微信/电话**、或**已约面**的会话。对 S4（交换联系方式）
来说这是最硬的终点指标，比"HR 最后发言"精准得多。

但**不能替代**现有判定：它只筛"已交换/已约面"，会漏掉"刚回复但还没交换"的。定位是
**进展分层**（第 3 层：已交换/已面试），不是替代第 1、2 层。

### 11.3 投递去重：三层，两个永久 + 一个 72 小时

> 用户 2026-12-05 定口径：「判重的目的是因为我已投过一次了，这个 HR 没回复我，
> **72 小时频繁投递怕触发风控**。」
>
> 这句话把判重从"内容问题"改成了"**行为节奏问题**"。两者判据不同，必须分层：

| 层 | 键 | 窗口 | 现状 | 本刀 |
|---|---|---|---|---|
| 岗位 | `jobid` | 永久 | 已有 `gate: jobid` | 不变 |
| 岗位 | 公司+标题（归一化） | 永久 | 已有 `gate: pair` | 不变 |
| 人/公司 | 公司名 | 72 小时 | 只有提示，不拦 | **只记账，不拦**（2026-12-05 二次拍板，见 11.3b） |

**为什么岗位层保留永久**：同一岗位投两次没有任何意义——HR 收到两条一模一样的招呼，
这是内容重复，不是风控问题，永久拦是对的。

**为什么公司层要 72 小时而不是永久**：风控看的是"短时间内对同一对象高频行为"。
一家公司 3 个月后重新发岗位，投它是安全的，永久拦会白白丢掉机会。
72 小时正好对应"这个人刚被你打扰过，别再来一次"。

**为什么按公司聚合而不是按 HR**：投递记录里只有 `company`，没有 HR 标识
（列表卡与详情页都拿不到招聘者身份）。按公司是**保守替代**：同一家公司的 HR
共享一个池塘，连投多条同样像脚本。

### 11.3b 口径变更（2026-12-05 01:15，用户二次拍板，覆盖上节「新增硬拦」）

> 用户原话：「如果岗位不同，但是匹配度高，可以不限制。」
> 追问「高」的标准，答：「过 apply 门槛就算高。」

**结论：公司层做硬拦（N=1）取消，改为只记账。** 规则收敛成两条：

| 情况 | 处置 | 判据 |
|---|---|---|
| 同 `jobid`，或同公司 + 岗位名归一化相同 | **永久拦**，`gate=jobid` / `gate=pair` | 同一岗位投两次是可见失礼，与风控无关 |
| 同公司 72 小时内、**岗位不同** | **放行** | 该岗位能走到投递，说明已过 apply 门槛 |
| 同公司 72 小时内累计 ≥ `dense_n`（默认 3） | 仍放行，记录标 `dense` 并计数 | 只记账不拦，事后能看出哪家被投密了 |

**为什么「过 apply 门槛」让实现变简单**：判重发生在 `tagjudge` **之前**
（`cdp_run` 先 `dup_history` 跳过、再判定、再投），那时分数还不知道。
所以只要公司维度不拦，「岗位不同且过高匹配门槛」与「岗位不同」在代码里是**同一个条件**，
不需要调整判定顺序，也不需要把 `score` 传进判重函数。

**回测依据（111 条真实记录）**：真发招呼 24 条、命中 24 家公司、同公司重复 **0 组**。
另外 4 组「同公司 2 岗」逐条查完全是「空跑 + 真投」同一岗位（`_load_seen` 跳过 `dry` 是对的）。
即 N=1 与「不限」在这批数据上都是**多拦 0 条**——放宽无代价。

**必须承认的反直觉**：匹配分高在风控上是**危险**信号而非安全信号——
同类岗位大概率挂同一批 HR 名下，同时收到多条最像脚本。真正安全的是不同职能。
用户接受这个代价，理由是产品意图（不想被公司名挡掉想要的机会），此处如实记录，不再争辩。

**必须承认的能力边界**：投递记录只有 `company`，**没有 HR 身份**
（`time/jobid/title/company/loc/labels/score/...` 无 HR 字段）。所以「是不是同一个 HR 被连投」
判不了。判重只能停在「公司 + 岗位」这一层，这是数据层边界，不是设计选择。

**保留收紧开关**：`config` 新增 `company_72h_max`，默认 `null`（不限）。
用户哪天觉得投密了，把它改成 `1` 即恢复「同公司 72 小时只投 1 条」，不用改代码。
默认值必须是 `null` ——口径已拍板放开，不许在代码里偷偷设成 1。

### 11.4 实现位置（契约，不写代码）

```
src/dedupe.py
  company_recent(records, company, hours=72) -> list[dict]
      # 纯函数：返回该公司近 72h 的投递记录（含 time/title/score）
      # 不读写文件，不改 Index 语义

Index.check(company, title, jobid)     # 不改：仍只判 jobid / pair
```

- 时间源用记录里的 `time`（ISO 格式，已有），不新增字段
- 72 小时按**绝对时刻差**算（记录里有完整时间戳，不存在 `MM月DD日` 的精度问题）
- `same_company()` 保留原样（"提示"语义，别改成"拦截"）
- `dense` 记账落在 `cdp_run` 的投递点：投完一条后查 `company_recent`，超阈值就在该条记录的
  `flags` 里加 `dense:公司名`，**不停发、不跳过**

### 11.5 判重目的决定的事：不再需要 JD 指纹

原计划的 A（标题近似）/ B（JD 文本指纹）**都不做了**。理由：那是为解决"内容重复"，
而用户的目的是防风控，按公司 + 时间窗已经直接命中，不需要文本相似度。

若将来真出现"同一岗位换标题重发、想拦下来"的需求，再单独提，不要在风控这一刀里
顺手加——那就是范围蔓延。

## 12. S3 回复发送：两条流（2026-12-05 用户澄清，未实现）

> 用户原话：「岗位是我们投递的我们需要回复，如果是 HR 打招呼来的，就得看一下他的
> 岗位和我匹配的高不高，不高的话就说抱歉我不适合之类的话。」

这句话把 S3 从"发消息"改成了"**按来源分流**"。之前的理解（也就是 `scan.py` 现在的
行为：只挑"HR 最后说话"）是错的——它把 HR 主动找上来的会话，当成"我投过的岗位的
回复"直接答，而那些岗位**根本没经过匹配判定**。

### 12.1 两条流，判定字段只有一个

| 流 | 判定 | 匹配度状态 | 处置 |
|---|---|---|---|
| **A 我投的** | `msgs[0].side == "self"` | 已过 apply 门槛 | 按第 9 节四态答（answer/refuse/defer/skip） |
| **B HR 来的** | `msgs[0].side == "hr"` | **未知** | 先判匹配 → 不匹配走婉拒，匹配才进四态 |

**判定只能看首条消息的 `side`**（2026-12-05 09:34 实测 4 个会话验证）。

**不能用"公司名在不在投递记录里"判断**——实测 61 条 HR 最后发言的会话中，有 60 条
公司名与投递记录对不上；其中多条首条为 `self`（确实是我投的）。会话里的公司名与
投递记录的写法来自不同抓取路径，字面比对必然错。这条弯路已经走过，不要再试。

### 12.2 岗位信息：卡片给标题，JD 在「查看职位 ›」后面

会话区有 `.chat-position-content`，文本形如：

```
Agent开发工程师 | 25-50K·15薪 | 北京 | 查看职位
```

- **不论谁先发起，这个卡片都在**（实测 60/61 能读到）
- 卡片**本身**只给标题 + 薪资 + 城市，不含 JD 正文
- 但卡片右侧的「查看职位 ›」是**真实入口**：点它开**新标签页**
  `/job_detail/<jobid>.html`，JD 正文在 `.job-sec-text`

**2026-12-05 实测（厂长 / 天津天宇橡塑）**

| 项 | 实测值 |
|---|---|
| URL | `https://www.zhipin.com/job_detail/284d1374bdcd90481XF93N-4ElFR.html?…` |
| jobid | `284d1374bdcd90481XF93N-4ElFR`（在 URL 里，可直接做永久去重键） |
| JD 正文 | `.job-sec-text` 41 字：「全面负责整个相关生产体系的运转，组织各项规章制度的完善及监督执行工作。机械行业优先」 |
| 聊天页 | `location.href` **不变**，未读角标不变，滚动位置不变 |
| 关闭 | CDP `/json/close/<targetId>` 一行即可关掉 |

**本节此前写的是「只能按标题判，不能按 JD 判」——那句是错的。**
错在把「卡片里没有 JD」当成了「拿不到 JD」。详见第 13 节。

### 12.3 入口 B 的匹配判定：标题先跑，JD 只补跑不信标题的那部分

| 方案 | 可行性 | 结论 |
|---|---|---|
| 复跑 `tagmatch.match`（要求 JD 正文 + 标签） | 要先拿到 JD 正文 | 拿到 JD 后可复用 |
| 点「查看职位」抓 JD | **实测可行**（12.2）：新标签页、读完即关、会话状态不受影响 | **采用，作第二层** |
| 标题 + 用户目标方向（roles） | 免费、快、零标签页 | **采用，作第一层** |

**两层顺序（这是本节的硬约束，不许把 JD 层提前）**

```
① 硬规则（城市 / 标题空 / 无关职能）  → 定了就不开标签页
② 模型看标题 → fit / unfit / unsure
③ 只有 model 判出的 unfit 和 unsure 才开「查看职位」拿 JD 复核
④ 拿到 JD → 交模型按 JD 正文重判一次，覆盖 ② 的结论
```

**为什么 unfit 也要复核**：实测最贵的一次判错就是把「1-2w/ai软件工程师」判成了
不匹配（用户打 4 分）。标题层误杀一条，机会直接没了。fit 判错的代价是多聊一次，
unfit 判错的代价是丢掉一个岗位——两者不对等，所以复核额度优先给 unfit。

**成本实测**（当前 33 条 B 流）

| 类 | 条数 | 是否开 JD |
|---|---|---|
| 硬规则拒（城市 4 / 职能 4） | 8 | 否，JD 改不了城市和职能 |
| 模型判 fit | 5 | 否，已够 |
| 模型判 unfit | 12 | **是，复核误杀** |
| 模型判 unsure | 8 | **是，本来就没判出来** |
| 合计开标签页 | **20 次**（约 1 分钟） | 比全量 33 次省 13 次 |

**JD 层取不到时的降级**：标签页没开成 / 正文为空 / 超时 → 保留 ② 的结论，
并在记录里写 `jd: "miss"`。**不许把"没读到 JD"当成"JD 说它不匹配"。**

判定输出仍是三态：

- `fit` → 进第 9 节四态，正经聊
- `unfit` → 走 12.4 婉拒，**不进模型对话**
- `unsure` → 走 `defer`，**不自己猜**，留给人工

**结算口径：`unsure` 是「转人工」，不等于判错。**
只有方向反了才算错——该聊判 `unfit` = 误拒；该跳判 `fit` = 误投。
（2026-12-05 第一版判据把 `unsure` 当错，结论全歪，已改。）

**JD 层的一条防伪硬约束：判 `fit` / `unfit` 必须引用 JD 原文（连续 6 字以上）。**

不加这条，模型完全可能只看标题就下结论，JD 就白抓了。实测要防两个方向：

| 失效方向 | 例子 | 处理 |
|---|---|---|
| 引文是编的 | `quote` 在 JD 里找不到 | 降级 `unsure`，`by=no-quote` |
| 引文跨过分段 | JD 是「…管理工作；\n2. 负责组建…」，模型引用时跳过「2.」 | **逐 8 字窗口比对**，任一窗口命中即通过 |

**JD 层实测价值（8 条已知答案样本）**

| 组 | 标题层 | JD 层 |
|---|---|---|
| A 该聊 3 条 | 误拒 **3** | 误拒 **1**（2 条被纠正） |
| B 该跳 5 条 | 误投 0 | 误投 **0** |

典型一条：`1-2w/ai软件工程师` —— 标题像开发，JD 写「面向零售场景的 AI agent
产品持续打磨、分析用户反馈、痛点转化为可落地方案」，本质是产品工作。
**这就是"看内容不看标题"该有的效果**，也是标题层永远做不到的。

**为什么 `unsure` 单独一态**：标题信息不足时（"AI FDE"、"AI Agent 应用业务负责人
（猎头职位）"），硬判"匹配"会聊错方向，硬判"不匹配"会拒掉好机会。宁可少做一步。

**实现分两层，只有第二层调模型**（`agents/reply/fit.py`）：

| 层 | 判据 | 结果 |
|---|---|---|
| ① 城市 | 城市不在画像 `locations.cities`（按前缀认，「北京·朝阳」算北京） | `unfit`，零模型 |
| ② 标题空 | 读不到岗位名 | `unsure`，零模型 |
| ③ 无关职能 | 标题含销售/制片/客服/直播/合伙人等，**且一个目标方向词都不含** | `unfit`，零模型 |
| ④ 模型 | 标题 + roles 的名称与关键词 | `fit` / `unfit` / `unsure` |

**模型层最容易被调错的一条：AI 相关工程岗判 `unsure`，不是 `fit` 也不是 `unfit`。**

用户的口径是「宁可投错不要漏投」，但实测标注给出了相反的证据：同一批「AI+工程师」
岗位，他自己打的是 **4 / 2 / 2 / 3** 四个不同分（ai软件工程师 4、AI开发与数据分析 2、
北京智能体工程师 2、Agent开发工程师 3）。**光看标题判不出这个粒度**。

所以：

| 岗位类型 | 判定 | 理由 |
|---|---|---|
| AI / Agent / 大模型 / 算法 相关**工程岗** | `unsure` | 他有工程能力，判 unfit 是替他关机会；但偏产品还是偏开发看不出来 |
| 与 AI **无关**的技术岗（Java/前端/运维/测试/云计算） | `unfit` | 不是他的栈 |
| 标题已含合伙人/销售/运营/总经理/店长/招商 | `unfit` | **不许用"信息不足"判成 unsure**，那是招商话术 |
| 其它信息不足（"高级管理岗"） | `unsure` | 看不出职能 |

**「高级管理岗」已由用户裁决（2026-12-05 13:44）：判 `unfit` 是对的，但理由要写对。**

用户原话：「公司作为正规行业内头部公司并且能力要求与我高度符合，就是不符合我的
求职方向而已。」JD 写的是「公司阶段性战略的拆解及团队导入」「50 人团队管理」，
和 AI 产品经理不是一个工种。这条同时说明两件事：

1. **判的是方向，不是能力**。对方公司正规、要求他也够得着，仍然该婉拒——
   所以婉拒话术里那句「和我的**方向**不太匹配」是准确的，不能改成"能力不符"。
2. 标题层因"看不出职能"退 `unsure` 是安全的；JD 层读到正文后判 `unfit` 才是终局。

**薪资不参与判定**。用户口径是"岗位匹配高不高"，指方向不指钱。实测踩过：
「Agent原生产品经理 14-15K」被薪资规则判成不匹配，可它和用户目标完全对口，只差 1K。

**模型层的两条硬规则**（写死进 prompt，优先于"宁可 unsure"）：

- 标题已出现目标方向核心词（产品经理/产品负责人/产品总监/架构师/解决方案）→ 一律 `fit`，
  括号里的修饰语不影响。第一版模型把「产品经理（项目稳定，氛围好 双休）」判成
  "标题未明确职能"，是规则漏写，不是判断分歧。
- 合伙人 / 联合创始人 / 总经理 / 分公司负责人 / 门店店长 / 招商 → 一律 `unfit`。

### 12.4 婉拒话术：固定模板，不许自由发挥

用户口径：「说抱歉我不适合之类的话」。

**只有一条模板**（不是让模型生成——生成容易加戏）：

> 感谢您的关注。我看了这个岗位，和我的方向不太匹配，就不耽误您时间了，祝您招到合适的人选。

**禁用**（会让对方觉得还有机会，或显得在讨价还价）：

| 禁用表达 | 为什么 |
|---|---|
| 「考虑一下」「再看看」「回头联系」 | 留了钩子，对方会追问，反而要再回一轮 |
| 「薪资方面…」「如果是…的话」 | 变成谈判，等于没拒 |
| 长段解释（超过一句理由） | 越解释越像想聊，且容易被抓话柄 |

判定为 `unfit` 后**只发这一条，然后该会话标记 `closed_by_me`**，避免下次扫描又捞出来。

> **2026-12-05 14:00 口径变更：模板保留，但默认不主动发。**
>
> 用户原话：「不发，现在没有发的必要了」。落地后 `close_unfit` 只是**记账标签**，
> 不产生发送动作。理由（我按授权自己判的）：
>
> 1. 全量 19 条 `unfit` 用的是同一句模板，一天内连发就是群发营销特征；
> 2. 这 19 条对象都是群发招呼的销售/Java/客服/短剧岗，不回也不会有后续，
>    回了只把对话留在"已读并拒绝"的状态，对结果零影响；
> 3. 婉拒的真正用处是**留着以后用**——真要拒，等对方追问时再发一次就够了。
>
> 想恢复：`config/strategy.yaml` 加 `reply.send_unfit_template: true`，改一个开关。

### 12.5 发送的六道闸（发送不可撤回，一道都不许跳）

2026-12-05 13:48 用户授权原话：

> 「发的话也不需要我同意，你全作主就行」

所以**不再逐条问用户**。原来第 2 道闸是「逐条确认（人点）」，现改为机器自检——
作主的代价是自己扛风险，人确认换成更硬的机器约束：

| # | 闸 | 卡什么 | 在哪 |
|---|---|---|---|
| 1 | 默认只检查 | 不带 `--commit` 不输入、不点 | `send.py` |
| 2 | 单轮上限 | `--max` 默认 5，硬顶 10，超了拒跑 | `HARD_MAX` |
| 3 | 会话对得上 | 打开后右栏标题必须含目标 HR，防串行发错人 | `send_one` |
| 4 | 球在对方 | 末条必须是对方说的，否则跳过 | `send_one` |
| 5 | 发后校验 | 读回末条必须 `self` 且内容一致，不一致整轮停 | `send_one` |
| 6 | 同句配额 | 同一句话一天最多 8 条，防被判群发 | `SAME_TEXT_PER_DAY` |

另有 `sent.json` 幂等台账：同一个人同一句话不发第二次。
每条按 `pending → confirmed` 两段写：动手前先落 `pending`，发成了才改
`confirmed`；启动时见 `pending` 就整轮停下等人工核对——
**宁可少发一条，不许重复一条**。

输入走 `Input.insertText`（真实输入路径），不直接改 `innerText`：
平台靠 input 事件解禁发送键，绕过它会出现"内容有了、按钮还禁用"的状态。
`btn-send` 空输入时自带 `disabled` 类，正好当免费护栏。

### 12.6 未验证（不许当成已验）

> 2026-12-05 09:57 更新：分流与职位卡已经全量验过，`unfit` 准确率仍**等人核**。

**已验（样本足够）**

- 首条 `side` 分流：**61 条全量**跑过，A 26 / B 33 / 读不出 2，**合计 61 对上**。
  读不出的 2 条是会话本身 0 条消息，不是分流逻辑错。
  系统卡片（"我想要一份您的附件简历，您是否同意"）确实会出现在 `msgs[-1]`，
  被 `policy:索要简历` 拦下转 defer，**没有污染 `msgs[0]`**。
- `.chat-position-content`：**60/61 = 98.4%** 可读（门槛 90%）。读不到的 1 条无公司名。

**仍未验（不许当真）**

- `unfit` 的判定准确率：用户 2026-12-05 11:16 在复盘台 `fitcheck` 集上核完 26 条。
  第一版误判 **3** 条（不过）；调成 v3（AI 工程岗 → unsure）后四格为
  判对 19 / 误拒 0 / 误投 0 / 转人工 8。
  **但规则对着同一批样本调了 3 版，属过拟合**，判据 2 只能算「有条件通过」，
  等新样本进来当留出集再验一次。
- 逐条确认、`max_send`、Ctrl-C 不重复发：发送代码还没写，三条全未做。

**判定分两层，`by` 字段要能看出来源**

| `by` | 含义 | 条数 |
|---|---|---|
| `city` | 城市不在北京/天津，代码判 | 4 |
| `keyword` | 标题明显无关职能（销售/制片/客服/巡单） | 4 |
| `model` | 交模型判（含 fit 与 unfit 的多数） | 25 |
| `empty` | 读不到标题 → unsure | — |

事后发现误判时，看 `by` 就知道该改规则还是该改 prompt。

### 12.7 干跑接上 JD 层后的三条新规矩（2026-12-05 12:20）

`draft.py` 现在会自动给 B 流开 JD（12.3 ③④），20 条实跑下来暴露出三个问题，
都不是"判定准不准"，而是"我看错了消息"：

1. **气泡角标混进正文。** `.message-content` 的 innerText 会带我方的状态角标，
   实测读到 `已读 您好，可以看看我的简历`。后果有两个：判定层以为对方在说话，
   应答层把我自己发的话当成"对方要简历"。处理：`reader._clean` 剥掉行首
   `已读 / 未读 / 送达`。
2. **最后一条是我发的，就不该再接话。** 这条比第 1 条更根本：即使没有角标，
   `msgs[-1].side == "self"` 说明球在对方那边。以前只有"无问句 → skip"，
   现在补一条硬规则：`last_side == "self"` → `skip`，理由写"等对方回"。
   实测 8/61 条属于这一类，之前有 5 条被误判成"对方要简历"。
3. **"要简历"不该只给一句 why。** 附件是不可撤销动作（仍留给本人点），
   但文字回复可以给草稿：`policy:索要简历` 命中且不是「同意/拒绝」卡片时，
   草稿填"好的，我整理一下简历，稍后发您。"，动作仍是 `defer`。

**规矩**：这三条都是"读消息"的规矩，不改 `fit` / `decide` 的四态；
`skill` 里已有的判定顺序一条不动。

### 12.8 对方明确拒绝之后：默认不回，匹配才问一句（2026-12-05 13:50 用户改口径）

原口径是"一律回一句礼貌收尾"。用户改了口径，原话：

> 对方回复里有这种「觉得我不适合这个岗位」的话，我们默认不回复。我在想要不要这样，
> 如果这个岗位和我匹配度高，我们就问问他我哪些点不符合要求。

分流（**默认是不回**，不是默认收尾）：

| 岗位匹配 | 动作 | 草稿 |
|---|---|---|
| `fit` | `answer` | 固定句「好的，谢谢您的反馈。如果方便，想请教一下这次主要是哪方面不太匹配？我想针对性改进。」 |
| `unfit` / `unsure` | `skip` | 无 |

三条硬约束：

1. **追问话术代码写死**，不让模型生成。这类话让模型自由发挥，十有八九写成
   "我有哪些优势、您再考虑一下"，那就从"问差距"变成"纠缠"。
2. **只问一次**。历史里已经有我问过的（含「哪方面 / 什么原因 / 哪里不合适」），
   就不再问，直接 skip。
3. 匹配判定复用标题层 `fit.judge`，结果落 `data/reply/fit_a.json`——
   `fit_b.json` 只有 B 流，A 流（我投的）不在里面。

**实测 24 条被拒**：追问 **11** 条（都是产品岗：AI产品经理 / 产品经理(AI外呼) /
AI Agent 应用业务负责人…），不回 **13** 条（厂长 / Java / FDE / Agent开发工程师，
判 `unfit` 或 `unsure`）。

> **2026-12-05 14:00 再次改口：这 11 条也不发。** 用户原话：
> 「不发，现在没有发的必要了，这个我们没有测试的机会，都是实战。」
>
> 落地：`config/strategy.yaml` 的 `reply.ask_on_reject: false`。分流逻辑**不删**，
> 24 条仍逐条算匹配度并落 `fit_after_reject`（其中 11 条 `fit`），
> 但动作一律 `skip`，标记 `refuse:muted`。
>
> 为什么保留记账：以后想恢复只翻一个开关，历史判定不用重跑；`ASK_LINE`
> 也留着，恢复时不必重新措辞。

### 12.9 自助发送的授权边界（2026-12-05 13:48 用户授权）

用户原话：「发的话也不需要我同意，你全作主就行」，并点明前提——
**「这个我们没有测试的机会，都是实战」**。

这句话等于把"要不要发"的决策权交过来，同时说明一件事：**没有沙箱，发出去就是真发出去了**。
所以授权的落地方式不是"少问一句"，而是把人工确认换成机器自检（见 12.5 六道闸）。

我这边的边界，越权就是失职：

| 我作主 | 我不作主 |
|---|---|
| 这一条发不发 | 改掉用户定的口径（婉拒模板、被拒不回、匹配尺度） |
| 这一批发几条（≤ 5） | 突破 `HARD_MAX=10` |
| 顺序、间隔、先发谁 | 代点「同意/拒绝」附件卡片、代投递简历、代发微信 |
| 判不出来时先不发 | 把 `unsure` 当 `unfit` 发出去（凭空断言不合适） |

两条自守：

1. **单轮 ≤ 5 条**。授权的是判断权，不是批量权；批量是最容易被判营销的动作。
2. **一次只前进一小步，且每步可验证**。发完必须能读回自己那句，
   读不回就停——不允许"发出去了但不知道结果"继续往下跑。

### 12.10 不做什么

- 不做批量发送
- ~~不点「查看职位」抓 JD~~ → **2026-12-05 作废**：已实测可行，改为 12.3 的第二层
- 不在婉拒后继续追问
- 不改 S1/S2 已有的判定逻辑（只加分流，不动 `decide`）

---

## 13. 页面信息入口契约（2026-12-05 用户指出，已探明）

### 13.1 这一节存在的原因

2026-12-05 用户反馈原话：

> 我们分析页面按键的时候会漏。比如这个页面虽然没有岗位介绍，但是点击
> 「查看职位」就可以看到。所以对于这种箭头应该关注一下。

这是对我一个**方法论错误**的纠正：

> 我用 `querySelector` 找 JD 文本 → 找不到 → 断言"拿不到 JD"。

错在**把「当前 DOM 里没有」当成了「页面上没有」**。信息可能藏在
`›`（进入详情）、`▾`（展开）这类入口后面。由此产生两条硬规矩：

1. **不许用「选择器没找到」推断「能力不存在」。** 要说"拿不到"，必须先证明
   所有已知入口都开过了。（12.2 那句"只能按标题判"就是这么错出来的。）
2. **每次说"这个页面没有 X"之前，先跑一遍 `probe_entries`。**

### 13.2 已探明的入口清单

`python -m agents.reply.probe_entries` 可复跑核对。`park=True` 表示看过、
确认无关，不是漏掉。

| 入口 | 定位器 | 背后是什么 | 代价 | 状态 |
|---|---|---|---|---|
| **查看职位 ›** | `.chat-position-content .right-content` | 新标签页 `/job_detail/<jobid>.html`，JD 在 `.job-sec-text` | 一个标签页，读完即关；会话状态不变 | 2026-12-05 实测 |
| 会话「更多」▾ | `.user-info .right-content`（真节点 `.top-operation-item` @(1229,86)） | 置顶 / 备注 / 不感兴趣 / 黑名单 / 删除 / 举报 | 点两次收起 | 2026-12-05 实测 |
| 列表「更多」▾ | `.label-list .label-name.more` | 有交换 / 有面试 / 不感兴趣 | 点两次收起 | 2026-12-05 实测 |
| 岗位卡容器 | `.chat-position-content` | 只有 title/salary/city | — | 已读，无 JD |
| 筛选区容器 | `.label-list` | 全部/未读/新招呼/仅沟通/更多 | — | 容器 |
| 会话信息区容器 | `.user-info-wrap` | HR 名/公司/身份/「更多」 | — | 容器 |
| 导航「在线客服」 | `.user-nav .dropdown-help-and-feedback` | 客服帮助 | — | 与任务无关 |

两个「更多」**必须按定位器区分，不能按文本**——屏幕上两个都叫「更多」，
功能完全不同（第 11 节）。2026-12-05 第一版探针就因此把会话操作误标成列表筛选。

**一处结构修正**：`.chat-conversation .user-info .right-content .top-operation-item`
能 `querySelector` 命中 1 个，但 `elementFromPoint(1217,86)` 落在它的兄弟
`.ui-dropmenu-label` 上，所以 `closest()` 对不上。判定用 `.user-info .right-content`
（覆盖整个操作区）才稳。

### 13.3 什么时候必须开、什么时候不许开

| 场景 | 开不开「查看职位」 | 理由 |
|---|---|---|
| 标题层判 `unfit`（模型判的） | **必须开** | 误杀一条 = 丢一个岗位，代价最贵 |
| 标题层判 `unsure` | **必须开** | 本来就是没判出来 |
| 标题层判 `fit` | 不开 | 已够，省标签页 |
| 硬规则判 `unfit`（城市/无关职能） | 不开 | JD 改不了城市，也改不了"这是销售岗" |
| 已超过 72 小时（时效门 expired） | 不开 | 会话已放弃，不值得花标签页 |

**读 JD 的顺序**：`open → 等 .job-sec-text 出现 → 读 → 关标签页`，四步都要在
`try/finally` 里，**保证异常时也关掉标签页**，否则跑 20 条会堆 20 个标签。

### 13.4 这条路的局限（不许淡化）

- `probe_entries` 只能认出「文本带箭头 / 类名像箭头 / 动作词+图标 / 已知定位器」。
  **「待确认 0」不等于「页面已穷举」**——「查看职位」第一版就扫不出来，
  尖角是 `<i class="iboss-left">` 伪元素画的，DOM 里没有箭头字符。
- 真正的补漏靠人眼。每次新增入口，在 `KNOWN` 里补一条并写 `verified` 日期，
  同时在本节表格加一行。
- **JD 正文可能极短**。厂长那条只有 41 字，靠"机械行业"才能判。JD 短不等于信息够，
  短 JD 判完仍要允许 `unsure`。
- **JD 正文可能与标题完全不符**。实测最典型的一条：
  `1-2w/ai软件工程师` 的 JD 写的是「面向零售场景的 AI agent 产品持续打磨、
  分析用户反馈、识别痛点并转化为可落地方案」——这是产品经理的活，只是标题叫"工程师"。
  反过来也成立：标题写"产品经理"的岗位，JD 可能是数据标注。**所以 JD 必须读，不能省。**

### 13.5 启动时补标签：端口活着 ≠ BOSS 页还在（2026-12-05 15:24 实撞）

用户报的现场：

> 重启了，但是我发现求职台重启了以后 boss 没有跟着默认打开。

原因很直白：`start.command` 以前只问一句「9222 通不通」。用户把 BOSS 标签关掉、
只留求职台那一个页时，端口照样活着，于是打印「✓ BOSS 浏览器已连接」，
而浏览器里没有一个 BOSS 页。**"端口通"和"页在"是两件事，混在一起就是骗自己。**

现在的口径：

| 情况 | 动作 |
|---|---|
| 端口不通 | 拉起 Chrome，开列表页 |
| 端口通、有 zhipin 页 | 什么都不做（幂等，不重复开） |
| 端口通、没有 zhipin 页 | **补开一个列表页** |
| 端口通、没有「消息」页 | 启动器（`--chat`）补开一个消息页 |

**为什么补「消息」页**：盯新回复只读这一页的角标。没人会记得每次启动先点右上角
「消息」，不补它，自动盯消息就等于一直瞎着。

**边界**：补标签只在两个时机——启动器（`start.command`）和用户点「开始投递」时
（`/api/run start` 里的 `browser.ensure`）。**盯消息的线程自己不补**：它只是读，
读不到就报 `no-chat-tab`，不擅自开标签（14.7）。

判据：`python -m src.browser --selftest` 5/5（已有不重开、只剩求职台时补开、
消息页用聊天 URL、零页面不硬开、失败要说出来）。

## 14. 定时看新回复与「每一拍都看消息」（2026-12-05 用户要求，已实现）

### 14.1 这一节存在的原因

用户原话：

> 可以，实现"定时看新回复"：只读、不发、自动出草稿。这一步我们需要在做每一次
> 投递任务的时候都得观察消息两个字的地方有没有出现提示或者红色标题等。

拆开是两件**不同**的事，之前在代码里只有前者的一半（开跑前读一次）：

| 事 | 触发 | 落在哪 |
|---|---|---|
| 投递途中反复看角标 | 每次投递任务 | `cdp_run.observe_unread()`，开跑前 / 每投 5 条 / 收工 |
| 定时看新回复并出草稿 | 常驻或 `--once` | `agents/reply/watch.py` |

### 14.2 读角标的三条口径（10.2 的补充，不是替代）

`SPEC 10.2` 说「只读 `.nav-chat-num`，绝不点开会话」。实测后补三条：

1. **限定在「消息」那一项里**。页面上别处也有徽标（通知中心、招聘者端）。
   实测结构：`<li class="cur"><a>消息</a><span class="nav-chat-num">0</span></li>`。
2. **看不见就是 0，别看文本**。0 未读时 BOSS 写的是
   `style="display:none"`，文本仍然是 `"0"`；只读文本会把隐藏的 0 当真 0，
   看起来对、其实没验过可见性。
3. **只有红点没有数字时算 1**。角标背景色实测 `rgb(254,87,74)`，是红底白字；
   只显示红点、不显示数字的形态存在。旧实现 `parse_badge("") → 0`，
   会把「有新消息」读成「没有」——**这是本节修掉的真 bug**（判据 12-2）。

| 形态 | count | kind |
|---|---|---|
| 元素不存在（不在聊天页/未登录） | 0 | `no-element` |
| 元素在、`display:none` | 0 | `hidden-zero` |
| 可见、文本 `3` / `99+` | 3 / 99 | `number` |
| 可见、文本空（红点） | **1** | `dot-only` |
| 可见、文本 `0`（异常） | 0 | `visible-zero` |

读不到 ≠ 0：`ok=False` 必须让调用方看见；投递侧遇到这种情况只记一笔、不拦流程，
也不把 `unread` 写成 0（`unread.json` 里是 `null`）。

### 14.3 定时看新回复：四步，只有第四步会动未读

| 步 | 动作 | 动未读？ |
|---|---|---|
| ① 看角标 | 读「消息」那一项 | 否 |
| ② 读列表 | 滚到顶、读前两屏条目文本 | 否（滚动不算点开） |
| ③ 挑新的 | 对比上次快照：**对方最后说话 + 指纹变了** | 否 |
| ④ 只开这几条 | `reader.open()` + 出草稿 | **是，仅这几条** |

（① 不再只是"顺手记一笔"，它现在是**闸**：见 14.3A。）

**为什么不能每小时全量重扫**：干跑会点开 61 个「球在对方」的会话，点开即清零且
不可恢复。每小时一次等于每小时把用户未读清一遍——和「看新回复」正好相反。

**指纹**用「列表时间文本 + 最后一句」，**不用 `unread`**：未读会被点开清掉，
拿它当指纹，第一次点开之后就永远判不出「又来了新消息」。

**只读顶部两屏**：BOSS 按时间倒序，新回复必在顶部；全量滚到底 26 秒，且连跑
几轮会被懒加载节流（实测 40/61）。看新回复不必付这个代价。

### 14.3A 判「有没有未读」靠**和上一次比**（2026-12-05 第二刀）

用户原话：

> 不需要（控制台开关），盯消息这个本来就得是自动的。我们需要这一次和大模型的
> 反馈，对比最近的上一次，通过「消息」那个位置的变化，来判断有没有未读消息。

单次读数只回答「现在有几条」，回答不了「是不是刚来的」。所以判定改成**两次相减**，
落在 `agents/reply/unread.py: delta(prev, cur)`（纯函数，判据 13）：

| 上一次 | 这一次 | state | 这一拍做什么 |
|---|---|---|---|
| 没有记录 | 任意 | `baseline` | 只建基准，不开会话 |
| 读不到 / 不在聊天页 | 任意 | `unreadable` | 不判断，什么都不开 |
| 0 | 0 | `quiet` | **连列表都不读** |
| 0 | >0 | `rise` | 有新消息 → 读列表 → 只开这几条 |
| >0 | 0 | `cleared` | 读完了，不动 |
| >0 | 更多 | `rise` | 同上 |
| >0 | 一样多 | `same` | 数量没变，指纹兜底 |
| >0 | 变少但仍 >0 | `fall` | 指纹兜底 |
| 任一侧是红点（无数字） | — | `coarse` | 数量不可比，指纹兜底 |

三条容易写错的：

1. **「读不到」必须单独一档**。把它当 0，下一拍一进聊天页看到 3 条就会判成
   「新来 3 条」，然后去开 3 个会话——其实那是早就躺着没读的。
   同理 `save_badge` 在盲读时**不覆盖**上一次真正的读数。
2. **红点在两侧都有未读时不可比**。`3 → 红点` 不是「变少」也不是「更多」，
   只能说"还有"，所以走指纹兜底。
3. **`same` 不等于没有新消息**。一进一出（读掉一条、又来一条）数量也是一样。
   所以 `same` 不判"新"，但仍要看列表指纹，只是不点开。

**省下来的代价**：`quiet` 的那一拍只做一次 `eval`，不滚列表、不读 40 条指纹。
之前每拍都滚两屏、比 40 条，纯属白跑。

**"自动"落在哪**（没有开关，按用户口径）：

| 入口 | 何时 | 走的是同一个 `delta` |
|---|---|---|
| 求职台进程内线程 | 服务一起就常驻，默认 10 分钟一拍 | `unread.check_sync()` |
| 投递任务 | 开跑前 / 每投 5 条 / 收工 | `cdp_run.observe_unread()` |
| 手动 | `watch --status` / `--once` | 同上 |

线程只在 `rise` / `probe`（same·fall·coarse）时才往下走去看会话；
投递在跑时整拍让路（`skipped: busy`），一个浏览器不能两头抢。

### 14.4 首次运行只建基线（不许把「没见过」当「新回复」）

没有快照时，若把「没见过」判成新，就会把 392 个会话全点开——正是 10.2 要防的事。
所以 **`seen` 为空 → 只记账、不开会话**，返回 `baseline: true`。实测首拍：
记下 40 条基线，`opened=0`。第二次起才真的挑。

一个会话连续 3 次读不出内容（`n_msgs=0`）就标 `failed` 并不再重试，
免得一条坏会话每拍都白跑。

### 14.5 一拍最多开 8 条

`--max-open` 默认 8、上限 20。开多了等于变相全量，而且一次清一堆未读，
用户会以为「未读怎么突然没了」。差分判成 `rise` 时还多一条限制：
**开的条数不超过角标说的条数**（角标 1 条就别开 8 个）。

### 14.6 不发

`watch.py` 不 import `send`，也不出现任何点击发送的动作；
`tests/test_watch.py` 有一条源码断言盯着。草稿只落 `data/reply/drafts/watch_*.jsonl`、
`data/reply/review/watch_latest.html`，外加给人看的一页 `data/reply/inbox.md`（14.8）。

### 14.7 不做什么

- **不注册开机自启**（launchd/systemd）。自动盯消息挂在求职台进程里的一条线程上，
  求职台停它就停；调试时 `--watch-every 0` 关掉。
- 不在 Chrome 没开、消息页没开时偷偷开新标签页：`ChatReader.attach()` 会报
  「当前没有打开消息页」；只读角标那一路会得到 `unreadable`，不猜、不假装成功。
- 不因为角标有未读就停投递（默认 `pause_apply_on_unread: false`）。
  这一刀仍不发消息，停下来也没事做；等真发开闸再改配置。
- 不在 `quiet` 的一拍里读列表（14.3A）。「顺手看一下」就是又一笔白跑，
  而且给了自己「多看一条」的机会。唯一例外是人开口让它看：`--force`（14.9）。

### 14.8 无人值守的三件事（2026-12-05 15:20）

自动线程要跑一整晚，就必须回答三个问题：**看没看见 / 坏了没有 / 出了什么**。

**① 看没看见：只认「消息」那个标签，且不抢前台**

`unread.check()` 改成 `connect(prefer="/web/geek/chat", front=False)`，连上后再核一次
`location.href`。理由都是实撞出来的：

- BOSS 同时开着「职位」标签。按默认 `prefer="zhipin"` 可能连到职位页——
  那里没有 `.nav-chat-num`，会读成 `no-element`（看着像"0 未读"，其实什么都没看见）。
  实测 15:19 用户把消息页关掉后，只剩 `.../web/geek/jobs` 一个标签，旧代码就会连上去。
  现在直说 `kind=no-chat-tab`、`count=None`。
- `front=True` 每拍一次 `Page.bringToFront`。读角标只做一次 `eval`，不需要把
  Chrome 拽到最前；十分钟拽一次窗口，谁用电脑谁烦。

**② 坏了没有：连续三拍才喊**

`data/ui/watch_alert.json` 记 `fails`：读不到一次记 1（`level: info`），
连续第 3 拍（默认 30 分钟）升 `warn`，盯上之后写回 `fails: 0`。
一次失败就喊等于天天喊——切标签、Chrome 重启都会失败一次。
终端只在「第 1 拍」和「到第 3 拍」这两个时刻出声，不刷屏。

**③ 出了什么：`inbox.md` 交接**

出稿的那一拍写 `data/reply/inbox.md`：谁、公司、岗位、她最后一句、建议动作、
草稿首句，一行一条。**只在真出稿时覆盖**——没新稿的拍不动它，
待看清单不该因为"这一拍没消息"被清空。

### 14.9 手动强制看一眼（`--force`，2026-12-05 15:30）

差分判 `quiet` 时整拍收工，是常态下最省的做法。但有两种情况需要「现在就翻一眼」：
用户开口问「有没有该回的」；以及链路自身的演练——角标差分在真页面上造不出来
（同一个账号没有第二个能发消息的人，`0→N` 无法制造），`--force` 让
「读列表 → 挑 → 开 → 出稿」这几步也能在路上跑通。

规矩：`--force` 只跳过 14.3A 那道闸，**不跳过 `seen` 快照，也不跳过 `max_open`**。
没有一条指纹变过，照样一条都不开；角标 0 时按 1 条算，最多开 1 条。
所以它绝不会退化成「全量重扫」。

结果里带 `forced: true`，终端与日志都标 `[强制]`，事后能分清这是「人让它看的」
还是「角标真的涨了」。

**2026-12-05 15:29 整链实跑（第一次）**：伪造一条会话的指纹 →
`--once --force --no-jd` → 列出 40 条｜挑出 1 条｜开 1 条｜出稿 1 条
（`close_unfit`：影视合伙制片人，判职能不符）｜`inbox.md` 第一次在真实数据上写出。
全程角标 0、未发任何消息。这条验的是「挑中之后那一段」，**不是**「角标真的涨了」。

## 15. 一次配 5 个岗位（2026-12-05 用户决定，本刀只做配置与搜索计划）

### 15.1 为什么不是「一个 roles 列表」

旧卡只有一个 `roles: ["AI产品经理"]`，搜索只取第一个词。问题不在词少，在于
**这几个方向的落地条件不一样**：AI 产品经理的岗位在北京，AI 讲师的机会在天津；
一个方向 20K 起投，另一个 15K 就能谈。用一个 `salary_min` 管五个方向，
必然出现「卡上说 20K，那个方向 15K 的岗位全被拦掉」。

所以每个方向升成一张卡，**自己带城市、自己带薪资下限**。

### 15.2 数据结构：`positions` 是真源，`roles` 是派生

```
data/ui/goal.json 的 draft / confirmed
"positions": [
  {
    "name": "AI产品经理",          # 展示名，也是默认搜索词
    "keywords": ["AI产品经理"],     # 搜索用；第一条是主词，其余备选
    "cities": ["北京", "天津"],     # 空 = 用目标卡的 cities
    "salary_min": 20,              # 0/缺 = 用目标卡在该城市的地板
    "source": "profile",           # profile | ai | user
    "why": "",                     # ai 卡必须写：凭简历哪一点推的
    "locked": false                # 用户手改过 = true，AI 不再覆盖
  }
]
```

`roles` 保留但**只读派生**：`roles = [p.name for p in positions]`。

理由和 `city_floors` 一样：两套能改的数据会立刻产生「哪个才是真的」。判定层、
`brief()`、旧页面都还在读 `roles`，所以它不能消失；但它不再接受独立写入——
`normalize()` 里给了 `roles` 就转成 `positions`（`source=user`），再派生回来。

### 15.3 5 个怎么来：2 个预设 + 3 个 AI 精配

| 来源 | 数量 | 谁给 | 规则 |
|---|---|---|---|
| 预设 | 2 | `config/profile.yaml` 的 `target_roles` 按 `weight` 取前 2 | 不看模型。`source=profile` |
| AI 精配 | 3 | 对话模型看简历后给 | 必须带 `why`（引用简历里真实的能力/项目），`source=ai` |
| 手工 | 0-5 | 用户自己写 | `source=user`，`locked=true` |

**上限 5，优先级 `user > profile > ai`**。超了就砍 `ai`，再砍 `profile`；
用户亲手写的任何一张都不许被挤掉。

**不足 5 不硬凑**：只有 2 个预设、AI 那三个没生成（模型失败/被校验拒），
就明说「现在 3 个方向」，页面显示实际张数。凑数等于编岗位。

**AI 卡的五条校验**（`goal.check_ai_position()`，任一不过整张丢）：

1. `name` 非空、≤ 20 字；
2. `why` ≥ 8 字，且不能说空话（「发展前景好」「适合你」这类一律拒）；
3. `name` 不与已有卡重名（模糊也算：含「AI产品」即与「AI产品经理」冲突）；
4. 不命中 `exclude_directions`；
5. `cities` 必须落在目标卡城市里（AI 不许给用户加新城市）。

### 15.4 每张卡的默认填充

新卡缺什么补什么，**补的时候记来源，不假装是用户说的**：

| 字段 | 缺省时用什么 |
|---|---|
| `cities` | 目标卡 `cities`（用户没写就用 `profile.locations.cities`） |
| `salary_min` | 该卡第一个城市在 `city_floors` / `profile.salary_band.by_city` 里的地板；都没有就用 `salary_min` |
| `keywords` | `[name]` |

界面必须把「补出来的」和「你说过的」分开显示（沿用 `said` 的老规矩）——
否则用户会以为「20K」是自己定的，其实是配置默认。

### 15.5 确认与锁定

- 5 张卡都活在 `draft`；`confirmed` 才有资格进搜索（与旧规矩一致，§8.5）。
- `draft` 与 `confirmed` 不一致 → `dirty=true`，页面高亮要求重确认。
  改了任何一张卡的城市/薪资，也算不一致——这是最容易被忽略的一种漂移。
- **至少留 1 张**：删到 0 张时页面禁止确认，`confirm()` 报「先留一个方向」。
- 用户手改过的卡 `locked=true`，AI 补齐时跳过它，不覆盖。

### 15.6 搜索计划怎么展开

`searchplan.plan_all() -> [{position, keyword, cities, filters, salary_min}, ...]`，
一张卡一组，**各搜各的城市，不合并**。

- 关键词：`keywords[0]`（`name` → `search_keywords[0]` 作为兜底顺序沿用 §8.3）。
- 城市：这张卡自己的 `cities`。
- 筛选：仍只用公共那套（求职类型），理由不变（§8.3 的实测结论）。
- 薪资下限**不变成筛选项**，只作为判定层的门槛（档位太粗会漏岗位）。

`plan()` 保持兼容：返回第一组，外加 `positions` 总览，页面不炸。

### 15.7 这一刀不做什么

- **不改投递执行**：`cdp_run` 仍按单关键词跑。5 个方向怎么排队、跨方向去重、
  每方向配额，是下一刀的事。真发链路到现在 0 次实跑，先动执行层风险最大。
- **不自动补齐**：AI 精配要么用户点按钮，要么用户在对话里要，不偷偷调模型。
- **不许 AI 加城市、加薪资上限、改用户锁定的卡**。
- **不把 5 当硬指标**：`len(positions) == 5` 不是验收条件，「有几个是真能投的」才是。
