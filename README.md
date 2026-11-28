# 值班告警抑制台

值班员在网页上上报服务故障/恢复，系统按服务依赖表抑制级联告警：服务故障时沿依赖链查找仍在故障的上游，有则暂缓通知，无则立即通知；上游恢复后为仍故障且已无故障上游的服务补发通知。支持整份依赖表的"提交校验 → 待确认 → 确认启用"两阶段换表。

另提供**恢复流量观察**：选中服务并填入所需连续健康秒数，系统对目标及其全部直接/间接上游计时，全部健康满时长后方可确认恢复流量。

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
```

打开 http://localhost:8000

### 本地运行

```bash
pip install -r requirements.txt
python run.py          # 或 gunicorn -b 0.0.0.0:8000 --workers 1 --threads 8 run:app
```

> 状态保存在进程内存中，必须以**单 worker** 运行（可多线程）。

### 运行测试

```bash
pip install pytest
python -m pytest tests/ -q
```

## 功能规则

| 场景 | 行为 |
| --- | --- |
| 服务故障，无故障上游 | 立即通知，进入网页收件箱 |
| 服务故障，存在故障上游（含传递上游） | 暂缓通知（抑制） |
| 上游恢复 | 为所有仍故障且已无故障上游的服务补发通知 |
| 同一服务一次故障 episode | 最多通知一次；恢复后再次故障可重新通知 |
| 提交依赖表 | 先校验（格式、有环则拒绝），通过后进入"待确认" |
| 校验 / 待确认期间 | 告警继续按**原表**处理 |
| 确认换表 | 按**整份新表 + 当时故障状态**计算补发，原子切换 |
| 换表失败（如确认时发现环） | 沿用原表，本次换表不留下任何通知 |

## 恢复流量观察

| 场景 | 行为 |
| --- | --- |
| 开始观察 | 选中服务 + 填入所需连续健康秒数；计时范围为**目标 + 当前启用表下它的全部直接/间接上游** |
| 同一时间 | 只允许一场观察；未结束时可提前取消，取消后可重新开始 |
| 范围内任一服务故障 | 立即打断计时，页面显示故障中的相关服务；全部恢复后**重新计时** |
| 两次页面刷新之间的短故障 | 同样打断计时（按故障/恢复事件维护，不依赖刷新采样） |
| 观察开始前已存在的故障 | 待本轮故障全部恢复后从头计时 |
| 页面刷新 | 不重置计时 |
| 确认启用新表 | 新表下目标的上游集合不变 → 沿用计时；集合变化 → 按新范围从头观察 |
| 确认恢复流量 | 服务端按确认那一刻的状态判定：达标则结束观察，未达标则观察继续 |
| 上报故障/恢复 | 不为观察额外遍历依赖图（仅对观察范围做 O(1) 成员判断 + 线性扫描） |

## 依赖表格式

行格式（`A -> B` 表示 A 依赖 B，即 B 是 A 的上游）：

```
web -> db
web -> cache
db -> disk
standalone        # 单独一行：无依赖服务
# 井号开头为注释
```

或 JSON：`{"dependencies": {"web": ["db"]}}`、`{"edges": [["web", "db"]]}`、`{"web": ["db"]}` 均可。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 网页控制台 |
| GET | `/api/state` | 状态快照（服务/两表/收件箱） |
| POST | `/api/fault` | 上报故障 `{"service": "web"}` |
| POST | `/api/recovery` | 上报恢复 `{"service": "web"}` |
| POST | `/api/table/submit` | 提交并校验依赖表 `{"text": "..."}` |
| POST | `/api/table/confirm` | 确认启用待确认的表 |
| POST | `/api/table/discard` | 放弃待确认的表 |
| POST | `/api/inbox/clear` | 清空收件箱 |
| GET | `/api/watch` | 当前观察快照（无观察时 `{"active": false}`） |
| POST | `/api/watch/start` | 开始观察 `{"service": "web", "seconds": 60}` |
| POST | `/api/watch/confirm` | 确认恢复流量（未达标返回 409，观察继续） |
| POST | `/api/watch/cancel` | 取消当前观察 |
| POST | `/api/reset` | 重置全部状态 |

## 项目结构

```
app/
  alert_core.py   # 核心告警逻辑 + 恢复流量观察（纯 Python，与框架解耦）
  routes.py       # Flask 路由
  templates/index.html
run.py            # 入口，暴露 gunicorn 需要的 app
tests/            # pytest 测试（test_alert_core.py 23 个，test_recovery_watch.py 20 个）
Dockerfile / docker-compose.yml
```
