# Linux 日志回收台（Flask + Docker Compose）

演示 Linux 下经典的「日志文件已删除但磁盘空间不释放」问题，并提供网页化的回收操作：
两个样例进程持续写同一个日志文件，值班员在页面上轮转、删除旧文件，并对
**仍被持有的已删除日志**发起安全重开，直到确认空间真正释放。

## 背景原理

- Linux 文件只有在「目录项被删除」**且**「所有打开它的 fd 都关闭」后才会真正释放磁盘块。
- 传统做法是 `kill -HUP` 让进程重开日志；本项目把这一过程做成网页操作，并通过
  `/proc/<pid>/fd`、`/proc/<pid>/fdinfo` 实时展示每个被持有 inode 的实际占用与持有进程。
- 写进程一律以 `O_APPEND` 打开，轮转/交错期间多进程写入不会互相覆盖。

## 目录结构

```
.
├── app/
│   ├── procinspect.py   # 扫描 /proc：被持有文件、实际占用字节、全部持有进程
│   ├── writer.py        # 样例写进程（O_APPEND 持续写 + 两阶段安全重开）
│   ├── status.py        # 异步任务状态上报（非阻塞入队 + 失败重试补齐 + 终态保护）
│   ├── control.py       # web 与 writer 之间的控制目录协议（JSON + SIGHUP）
│   └── web.py           # Flask 应用与全部 HTTP 路由
├── templates/index.html # 中文值班页面（五个分区）
├── static/style.css
├── docker/entrypoint.sh # 容器内启动两个 writer + gunicorn
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── tests/
    ├── selftest.py          # 端到端自测（9 个场景）
    ├── test_status.py       # 状态上报单元测试（4 个）
    └── test_procinspect.py  # /proc 扫描单元测试（3 个）
```

## 启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8080
```

容器内运行三个进程：`writer-a`、`writer-b`（持续写同一 `app.log`）和 Web 服务。
日志目录 `/var/log/recycler` 与控制目录 `/var/run/log-recycler` 使用独立命名卷。

## 页面分区

1. **当前日志**：inode、逻辑大小、实际占用、持有进程；一键轮转（重命名 + 新建空文件，
   重开进行中也可以点）。
2. **磁盘上的旧轮转文件**：逐个删除（防路径穿越，禁止删当前日志）。
3. **已删除但仍被持有的日志（核心回收区）**：按文件（inode）列出原路径、逻辑大小、
   **实际占用字节/块数**、全部持有进程（pid、进程名、fd、打开标志、命令行）；
   可填两个延迟后发起一路重开，可做「打开失败」故障注入，可做释放确认。
4. **其他仍被持有的活文件**：目录项仍在的被持有日志。
5. **重开任务**：每个 writer 的接单状态（holding → switched → done / failed / skipped / noop）。

## 重开的安全语义（对应需求）

对选中的已删除 inode 发起重开后，每个持有它的 writer：

1. **holding 阶段**（`delay_before_open` 秒）：继续持有所选旧文件、继续写它；
   此期间网页照常可以再次轮转。
2. 打开「**当时的当前日志**」：
   - 打开成功且是新 inode → 先把写入切到新 fd（`switched` 阶段，可选
     `delay_after_open` 秒内仍持有旧文件），再关闭旧 fd，报 `done`；
   - 打开失败 → **旧 fd 不动，继续写原文件**，报 `failed` 并写明错误；
   - 若当前日志与所持文件是同一 inode（没人轮转）→ 无需切换，报 `noop`；
   - 本进程不持有目标 inode → 报 `skipped`。
3. **释放确认**：页面/API 重新扫描 `/proc`，确认该 inode 已无任何持有者才报「已释放」，
   否则逐个列出剩余进程。

### 任务状态落盘与日志追加解耦

每个 writer 有一条独立的状态上报线程（`app/status.py`），写线程只做一次非阻塞入队：

- **状态写入变慢**：写线程不再在全局锁内同步 `fsync`，日志追加和 `holding → switched
  → 关闭旧 fd` 的时序都不受影响，旧 fd 仍按设置的延迟关闭。
- **状态写入暂时失败**：上报线程保留该条目、退避重试；恢复后把各任务的**实际终态**
  补齐。补报只重写状态文件，不会重新执行重开动作。
- **积压进度过时**：同一任务一旦产生终态，之后积压的 `in_progress` 进度直接略过；
  页面已显示的 `done / failed / skipped / noop` 结论不会被回退覆盖。
- 状态文件字段与原格式一致（`writer_id`、`pid`、`state`、`phase`、`message` 及各阶段的
  inode 字段），页面和 `control.read_task` 无需改动。

复现用的故障注入环境变量（默认关闭）：

| 变量 | 含义 |
| --- | --- |
| `STATUS_WRITE_DELAY` | 每次状态落盘前的人为延迟（秒），模拟慢盘 |
| `STATUS_FAIL_ATTEMPTS` | 启动后前 N 次状态写入失败，模拟暂时写入失败 |
| `STATUS_FAIL_WINDOW` | 启动后前 N 秒内的状态写入失败 |

### 复现「重开期间再次轮转」的交错

在分区③对旧 inode 发起重开，把「打开前延迟」填 10 秒；提交后到分区①再点一次轮转。
writer 会在延迟结束时打开那一刻的当前日志（第二次轮转产生的新 inode），而不是请求
发起时的文件。`tests/selftest.py::test_b_...` 自动化复现了这条时序。

## HTTP 接口（便于脚本化）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 值班页面 |
| GET | `/api/state` | 全量 JSON 快照 |
| POST | `/rotate` | 轮转当前日志（`Accept: application/json` 返回 JSON） |
| POST | `/delete` | 表单字段 `name`，删除日志目录内旧文件 |
| POST | `/reopen` | 表单字段 `inode`、`delay_before_open`、`delay_after_open`、`simulate_fail` |
| GET | `/api/release-check?inode=N` | 释放确认，未释放时返回剩余持有者 |
| GET | `/api/tasks` | 重开任务及各 writer 状态 |
| POST | `/tasks/dismiss` | 清除任务记录 |
| GET | `/healthz` | 健康检查 |

## 本地自测（不依赖 Docker）

writer 只使用标准库；Web 需要 Flask：

```bash
python3 -m unittest tests.test_procinspect -v          # 单元测试（3 个）
python3 -m unittest tests.test_status -v               # 状态上报单元测试（4 个）
python3 -m unittest tests.selftest -v                  # 端到端（9 个场景）
# 若 Flask 装在自定义目录：PYTHONPATH=<site-dir> python3 -m unittest tests.selftest -v
```

端到端场景：

- A：两进程共用一份旧日志 → 删除 → 带延迟一路重开 → 确认释放并接上当前日志；
- B：重开延迟窗口内再次轮转，验证重开接上的是「当时的当前日志」；
- C：故障注入，打开失败后两个 writer 继续写原文件、释放检查如实拒绝；
- D：释放确认在仍有持有者时列出剩余进程；
- E：全程 writer 不崩溃、日志持续追加；
- F：对同一 inode 并发/重复发起重开，后到的请求 skipped，进程不崩溃、最终一致释放；
- G：无人轮转时对当前 inode 重开，报 noop 且 fd 不变；
- H：`STATUS_WRITE_DELAY` 模拟慢上报，日志仍持续增长、旧 fd 按延迟释放、终态补齐；
- I：`STATUS_FAIL_ATTEMPTS` 模拟暂时写入失败，重开仍完成、恢复后补齐实际终态。

## 控制目录协议

```
/var/run/log-recycler/
├── requests/<req_id>.json            # web 原子下发，随后向 writer 发 SIGHUP
├── status/<req_id>__<writer_id>.json # writer 原子 rename 回报；1s 轮询为兜底
└── writer-<writer_id>.pid
```

## 已知边界

- 页面按 inode 标识一份被删除的日志（删除后原路径已不可用），同 inode 多进程聚合展示。
- 重开请求面向当前所有持有目标 inode 的 writer；writer 重启后不再处理重启前的请求
  （控制目录里会留下无报告的任务记录，可在分区⑤手动清除）。若重启前该任务在本进程
  已留下终态，重启后也不会覆盖该结论。
- 演示用途，未加登录认证；所有文件操作被限制在配置的日志目录内。
