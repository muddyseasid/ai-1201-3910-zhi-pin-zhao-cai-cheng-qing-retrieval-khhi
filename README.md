> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 织品招采澄清检索

采购答疑窗口在处理投标人追问的织物验收、色差与补遗条款时，需要获得附公开补遗文号的投标澄清便笺。本服务包含样本登记、变更发布、查询裁决和运行回执，适合在本地进行班次重放。

## 运行演示

使用 Python 3.11。从项目根目录运行以下命令。

```sh
export PYTHONPATH=src
python3 -m tenderloom demo
python3 -m tenderloom demo --degraded
python3 -m unittest
```

第二条演示发布迟到修订、隔离坏行和撤回旧条目，输出前后决定、采用的版本和退化原因。演示使用临时目录。若环境已预置 pytest，可再运行 `pytest -q`。日常操作可用 `publish`、`hold`、`rollback`、`outcome` 和 `answer-tender` 子命令，参数接受 JSON 文件或标准输入。

## HTTP

```sh
docker compose up -d --build
curl -fsS http://127.0.0.1:18209/healthz
curl -fsS -H 'Content-Type: application/json' --data-binary @sample_data/register.json http://127.0.0.1:18209/releases
curl -fsS -H 'Content-Type: application/json' --data-binary @sample_data/request.json http://127.0.0.1:18209/answer-tender
```

`GET /routes` 列出入口。发布目录使用带锁的原子 JSON，回执使用 WAL 模式的 SQLite，容器将状态写入专用数据卷；宿主机端口仅监听本机。HTTP 面向受信任的运营调用方，角色声明由受信任的调用方提供，服务部署在受保护的本地网络中。调用方需先核验用户身份再传入相应角色。`GET /activity` 可查看代际和当天最近的决定编号。
`POST /citation` 在当前可见权限下检查引文版本和修订号并回切原文。

### 条款反馈闭环

`POST /outcomes` 的误答反馈可携带 `clause`/`clauses` 指认便笺中的具体引文（直接回传 `answer-tender` 返回的 citation 对象即可）。被指认片段在同一问题的后续裁决中不再进入 `citations` 与 `answer`，同篇其他片段和其他文档照常返回；响应的 `blocked_clauses` 列出被拦条款与 `FEEDBACK_BLOCKED` 原因，`feedback_markers` 说明标记在新版补遗上的解析状态。补遗换版时按片段正文摘要继承：原文未改仍拦截（`carried_across_revision:true`），文字已变则旧标记不继承（`TEXT_CHANGED`）。反馈重试与同请求重试均幂等，不新增标记；`GET /blocks` 查看全部标记。

```sh
curl -fsS -H 'Content-Type: application/json' --data-binary @sample_data/clause_feedback.json http://127.0.0.1:18209/outcomes
curl -fsS http://127.0.0.1:18209/blocks
```

CLI 同样可用：`python3 -m tenderloom outcome sample_data/clause_feedback.json` 后再用 `answer-tender` 重放 `sample_data/request.json`（更换 `request_id` 表示同一问题的新裁决），`python3 -m tenderloom blocks` 查看标记。`python3 -m tenderloom demo` 的输出新增 `clause_feedback` 段，现场演示“反馈→同问重查拦截→兄弟片段保留”。


- [接口契约](docs/SPEC.md)
- [模块与故障回归](docs/DEPTH.md)
