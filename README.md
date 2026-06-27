# 智能日程提醒插件 (astrbot_plugin_schedule_reminder)

[![AstrBot](https://img.shields.io/badge/AstrBot-v4.25.5-blue)](https://github.com/AstrBotDevs/AstrBot)
[![Python](https://img.shields.io/badge/Python-3.10+-green)](https://www.python.org/)

基于 AstrBot 框架的智能日程管理插件。在 QQ 私聊中以自然语言添加日程，LLM（DeepSeek）自动解析并标定 6 维度优先级权重，结合 AI 预估耗时动态计算提醒时间点。在此基础上，引入 **0/1 背包问题**对规划型任务进行时间约束下的最优调度，采用 GCD 缩放优化 DP 表 30~60×。

---

## 功能

- **自然语言添加**：`#sradd 明天下午3点数学考试` → LLM 全自动解析
- **6 维度权重**：重要性、紧急度、不可逆性、准备成本、他人依赖、弹性
- **智能提醒**：优先级决定次数 + 耗时决定窗口 + sub-linear spacing
- **背包调度**：`#srplan 3h` → 空闲时间最优执行计划
- **动态 Penalty**：距离 ddl 越近越紧迫，自动调整价值
- **自然语言进度**：`#srprogress 大作业规划好了大体思路` → LLM 估算进度
- **撤回机制**：`#srundo` 一键回退误操作
- **GCD 缩放**：DP 表缩小 5~1440×

---

## 指令

| 指令 | 说明 |
|---|---|
| `#sradd <描述>` | 添加日程 |
| `#schedules` | 查看全部待办（按优先级排序） |
| `#top [n]` | 查看前 N 条 |
| `#srvalue` | 任务价值明细 (reward + penalty) |
| `#srplan [1h30m]` | 空闲时间背包调度 |
| `#srdone <描述>` | 标记完成（LLM 匹配） |
| `#srprogress <描述> [分钟]` | 记录进度（支持自然语言） |
| `#srundo` | 撤回上次操作 |
| `#srddl <time>` | 前移任务时间线（测试用） |
| `#srclear [confirm]` | 清除所有待办（测试用） |
| `#schedule_help` | 帮助 |

---

## 安装

1. 将本目录复制到 AstrBot 的 `data/plugins/` 下
2. 目录名必须为 `astrbot_plugin_schedule_reminder`
3. 在 AstrBot WebUI → 插件管理 → 启用
4. 确保已配置 LLM Provider（DeepSeek 等）

---

## 配置

在 WebUI 插件管理中可调整：权重系数（6项）、扫描间隔、静默时段、penalty 衰减模式等 14 项配置。

---

## 架构

```
astrbot_plugin_schedule_reminder/
├── main.py                 # 插件入口（Star 类 + 11 条指令 + 2 个 LLM Tool）
├── metadata.yaml
├── _conf_schema.json
├── requirements.txt
└── src/
    ├── models.py           # Schedule / WeightBreakdown 数据模型
    ├── llm_parser.py       # LLM Prompt + 调用封装
    ├── weight_strategy.py  # 提醒时间点计算（sub-linear spacing）
    ├── knapsack_solver.py  # 0/1 背包 DP + GCD 缩放
    ├── schedule_store.py   # KV 存储 CRUD + 内存缓存
    └── reminder_engine.py  # 定时扫描 + 主动推送
```

---

## 依赖

- AstrBot >= v4.16（推荐 v4.25+）
- Python 3.10+
- 无额外 Python 依赖（仅用 asyncio 标准库）

---

## 许可证

MIT
