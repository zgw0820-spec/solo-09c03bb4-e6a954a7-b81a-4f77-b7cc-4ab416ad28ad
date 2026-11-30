# QinQ 双线共用上联演练台

两台客户专线的流量共用一个 802.1ad 上联，内层 802.1Q VLAN **允许重号**。
网管页面可以给接入口改绑“内层 VLAN → 外层 VLAN”组合，从接入口或上联注入
十六进制以太帧，立即看到**出口、输出帧或丢弃原因**。

- 上行（接入口 → 上联）：压入 802.1ad 外层 S-VID，内层保留客户 802.1Q C-VID
- 下行（上联 → 接入口）：凭 **双标签 (S-VID, C-VID)** 选出接入口，剥掉外层
- 内层 VLAN 重号靠“组合”区分：`(100,10)` 与 `(200,10)` 是两条不同的专线

## 运行（Docker Compose）

```bash
docker compose up --build        # 打开 http://localhost:8000
```

可选环境变量：

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `QINQ_PORT` | `8000` | 宿主机映射端口 |
| `QINQ_RETENTION_SECONDS` | `30` | 换绑后旧组合的默认保留期（秒） |

不用 Docker 也可以直接跑（Python 3.11+）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 页面怎么用

1. 左上拓扑点击接入口 → 表单自动填入当前组合（示例已预置 `P1=(100,10)`、`P2=(200,10)`，
   两条专线内层 VLAN 都是 10）。
2. “网管操作”里改 S-VID / C-VID / 保留期后提交。改绑后：
   - 上行**立刻**用新组合；
   - 旧组合进入保留期，显示为紫色 `保留 (S,C) 12s` 标签，期间旧组合的下行仍回原端口；
   - 保留期到点未重新分配 → 带该组合的下行帧丢弃，原因 `OLD_PAIR_EXPIRED`。
   - 紫色标签可点击，或点“提前取回旧组合”，原端口可提前收回该组合；**原定期限作废**，
     之后照常收发。
3. “帧注入”：入口选 `uplink` 走上联（下行），选接入口走上行。可用预设按钮生成
   上行客户帧 / 下行双标签帧 / 缺标签帧，也可以直接粘贴任意十六进制。
4. 其他端口申请**正在使用或保留中**的组合时，返回 `409 pair_conflict`，
   申请端拒绝改绑、维持原转发（事件里记 `conflict`）。

## 转发与保留模型的要点

- 绑定键是 `(svid, cvid)` 组合，一个组合同一时刻只属于一个端口（active 或 retained）。
- 上行校验：接入口帧可无标签（按绑定补内层）或带 802.1Q 标签且 C-VID 必须等于绑定值，
  否则 `CVID_MISMATCH`（不静默改写客户标签）。
- 下行校验：必须 802.1ad + 802.1Q 双标签，外层 TPID 必须是 `0x88a8`，否则
  `BAD_OUTER_TPID` / `MISSING_QINQ_TAGS`。
- 到期判定用单调时钟，每次操作前惰性清扫，也可以调 `POST /api/sweep` 主动清扫。
- 取回（reclaim）会取消该组合的保留期限；被它挤下去的当前组合按默认保留期继续下行排空。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 端口、绑定、保留剩余时间 |
| POST | `/api/bind` | `{port, svid, cvid, retention_seconds?, keep_old?}` |
| POST | `/api/reclaim` | `{port, svid?, cvid?}` 提前取回保留组合 |
| POST | `/api/release` | `{port, svid, cvid}` 提前释放保留（不进服务） |
| POST | `/api/unbind` | `{port, release_retention?}` |
| POST | `/api/forward` | `{ingress, frame}`，`ingress` 为 `uplink` 或端口名 |
| POST | `/api/retention` | `{seconds}` 设置默认保留期 |
| POST | `/api/sweep` | 主动清扫到期保留 |
| POST | `/api/reset` | 重置演练 |
| GET | `/api/events?limit=N` | 最近事件（bind/rebind/reclaim/conflict/drop/…） |

## 测试

```bash
python3 -m pytest tests/ -q          # 50 项单元 + HTTP 测试
python3 scripts/drill.py --base http://127.0.0.1:8000   # 对运行中的服务做 27 项端到端演练
```

`scripts/drill.py` 覆盖：内层重号、上行压标签、下行选口剥标签、换绑立即生效、
旧组合保留期内下行、冲突拒绝且原转发不变、到期丢弃、到期后可重新分配、
提前取回后原期限作废、事件计数。
