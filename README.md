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
| `QINQ_LONG_FRAME_BYTES` | `128` | 达到该字节数即视为“长帧”，可被解码/组帧闸门驻留 |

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

## 长帧不阻塞短帧 / 换绑：四阶段流水线

网管在一个窗口排查长帧时，另一个窗口还要能试发短帧或换绑。`POST /api/forward`
沿用原接口，内部拆成四个阶段：

1. **解码 decode（锁外）**：十六进制与 VLAN 标签解析，不持引擎锁；
2. **决策 decide（锁内，临界区很短）**：选定出口，快照当时生效的 `Binding`/`Retention`
   对象，并在此时记录转发事件（端口 + 双标签）；
3. **组帧 assemble（锁外）**：按决策快照构造输出帧，不持引擎锁；
4. **输出完成 finish（锁内）**：按输出完成时刻重新校验原对象是否仍有效——
   - 仍有效：按完成时刻更新该端口的最近收发时间（`last_frame_at` / `last_frame_wall`）；
   - 已因换绑、保留到期、取回、释放或解绑而失效：输出帧与原转发事件保持不变，
     但**不更新**最近收发时间；即使同一端口又拿到相同标签，新对象也不等于原对象，
     该帧只保留原转发事件。

决策结果中新增 `decided_at`、`completed_at`、`entry_valid_at_completion` 三个字段，
页面“各帧结果”卡片会直接展示完成时刻校验结论。

### 阶段闸门（并发验证）

只有长帧（默认 ≥ 128 字节，可用 `QINQ_LONG_FRAME_BYTES` 调整）会被闸门驻留，
短帧始终直通。页面“并发验证 · 长帧阶段闸门”可分别暂停/恢复解码与组帧，并实时显示
`驻留 / 放行` 计数。典型流程：

1. 暂停 **组帧**，从接入口送入一帧长帧 → 该帧驻留在组帧阶段；
2. 在另一窗口（或同一页面再次提交）试发短帧、提交换绑 → 两者立即完成；
3. 恢复组帧 → 长帧按决策时快照输出；若期间原绑定已换绑，卡片标记
   “原项已失效 · 仅记原事件”，且该端口最近收发时间不变。

页面其余能力：并发试帧的结果按提交顺序逐条追加（互不覆盖）、事件流、各端口
最近收发时间（墙钟时间）。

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
| POST | `/api/reset` | 重置演练（同时复位阶段闸门） |
| GET | `/api/debug/gate` | 闸门状态：`paused` / `parked` / `released` |
| POST | `/api/debug/gate/pause` | `{stage: "decode"|"assemble"}` 暂停该阶段（仅长帧驻留） |
| POST | `/api/debug/gate/resume` | `{stage}` 恢复该阶段并放行驻留长帧 |
| GET | `/api/events?limit=N` | 最近事件（bind/rebind/reclaim/conflict/drop/forward/…） |

`/api/forward` 的决策对象在原字段之外附带：

| 字段 | 含义 |
| --- | --- |
| `decided_at` | 选口决策时刻（单调时钟），转发事件在此刻记录 |
| `completed_at` | 输出完成时刻；原项仍有效时端口最近收发时间取该时刻 |
| `entry_valid_at_completion` | 完成时刻原绑定/保留项是否仍为同一对象（`true`/`false`，丢弃帧为 `null`） |

## 测试

```bash
python3 -m pytest tests/ -q          # 71 项单元 + HTTP + 并发流水线测试
python3 scripts/drill.py --base http://127.0.0.1:8000   # 对运行中的服务做 46 项端到端演练
```

`scripts/drill.py` 在原有场景之外新增并发段落：

- 长帧停在**解码**阶段时，短帧与换绑先完成，长帧恢复后按恢复后的绑定表判定；
- 长帧停在**组帧**阶段时，转发事件已按决策时端口与双标签记录；恢复后输出保持
  决策快照；期间发生换绑则 `entry_valid_at_completion=false` 且端口时间不更新；
- 保留项在组帧期间到期：帧仍按原决策输出，但只保留原转发事件、不更新端口时间。
