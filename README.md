# aiboss

[![ci](https://github.com/boris951119/aiboss/actions/workflows/ci.yml/badge.svg)](https://github.com/boris951119/aiboss/actions/workflows/ci.yml)

一个跑在本地、用真实浏览器会话工作的求职助手。翻岗位、读 HR 消息、判断"这岗是不是我的方向"，必要时替你回一句。

**它不发群发，不刷招呼，不在后台偷偷跑。** 所有动作都发生在你已经登录的那个 Chrome 里，看得见，停得下。

> 产品故事与实测数字见 **[aiboss魔法对轰.md](./aiboss魔法对轰.md)**

---

## 它长什么样

```
探针(只读) → SPEC(契约) → PLAN(判据) → 实现 → INDEX(快照)
```

每一刀都要先写"怎么算做对了"，再写代码。所以仓库里文档比代码啰嗦得多：

| 文件 | 作用 |
|---|---|
| `SPEC.md` | 契约：什么情况下必须做什么、什么情况下**不许**做什么 |
| `PLAN.md` | 判据：每刀的五要素（谁/何时/哪批样本/卡哪个数/谁核） |
| `INDEX.md` | 快照：当前到哪一刀、哪些验过、哪些还没验 |
| `TESTPLAN.md` / `VISUAL.md` | 测试计划与视觉自动化方案 |

## 目录

```
agents/reply/    回复侧：读消息 → 分流 A/B → 判匹配 → 出草稿 → （可选）发送
src/             驱动层：CDP 封装、去重、模型客户端、配置读写
config/          策略、筛选、画像（profile.yaml 不入库，用 example 复制）
docs/            使用手册
cdp_run.py       投递主流程
```

## 快速开始

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp config/profile.example.yaml config/profile.yaml   # 然后填自己的

# 模型：本地 ollama（免费、不出本机）或云端 API
ollama pull qwen3:14b && ollama pull bge-m3

# 启动带调试端口的 Chrome（登录一次 BOSS 直聘，之后复用这个会话）
./start-chrome-debug.command
```

跑之前先看清楚它会做什么：

```bash
# 只读：读一遍会话，出草稿，一步都不点
.venv/bin/python -m agents.reply.draft

# 把草稿导成一页 HTML 核对
.venv/bin/python -m agents.reply.review_page
open data/reply/review/draft_review.html
```

## 定时看新回复（只读、不发）

```bash
.venv/bin/python -m agents.reply.watch --status        # 只看状态
.venv/bin/python -m agents.reply.watch --once          # 跑一拍
.venv/bin/python -m agents.reply.watch --interval 900  # 常驻，15 分钟一拍
```

每拍：读「消息」角标 → 读列表顶部几屏 → 和快照比指纹（对方最后说话 + 内容变了）
→ **只打开这几条**出草稿。首次运行只建基线，不开任何会话。
为什么不能"全量重扫"、红点为什么算 1 条，见 `SPEC.md` 14。

## 发送（默认不发）

```bash
# 只检查，不输入不点
.venv/bin/python -m agents.reply.send --file data/reply/drafts/xxx.jsonl

# 真发，最多 1 条
.venv/bin/python -m agents.reply.send --file ... --commit --max 1
```

六道闸、幂等台账、`pending → confirmed` 两段写在 `SPEC.md` 12.5。

## 数据不进版本库

`data/`（HR 姓名、手机号、对话原文）、`knowledge/`、`.venv/`、`config/profile.yaml` 全部被 `.gitignore` 排除。
浏览器配置目录尤其不能提交——里面是登录 Cookie。

## 免责声明

本项目仅供个人求职自用：单账号、拟人节奏、复用本人的已登录会话。
自动化操作可能违反平台用户协议，账号风险与合规责任由使用者自担。
请勿用于批量注册、数据抓取、商业转售。

## License

[MIT](./LICENSE)。代码可自由使用、修改、商用，保留版权声明即可。

CI 里有一道「隐私与密钥守门」（`.github/workflows/ci.yml`）：只要有人把手机号、token、`data/`
或浏览器登录态提交上来，构建会直接失败。这不是防外人，是防未来的自己手滑。
