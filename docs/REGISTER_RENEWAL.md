# 按册续租（Register Lease Renewal）

杨树社区档案服务在既有界册/招生册收录、发布与查阅流程上增加**按册续租**能力：
一次续租单（凭单）从候选册中按租金预算选出要续租的册，使尽可能多的**门牌**在
整个学年内仍保有完整证据——覆盖该门牌的全部界册行与各校招生出处都落在已续租
册中。凭单号可回读续租册清单与保住的门牌台账；未续册在续租单之后晚到的补录
记录按行隔离退回，续租前已收稿的批次仍可正常发布。

## 业务映射

| 业务说法 | 服务概念 |
| --- | --- |
| 册（界册、招生册） | 候选 `register`，与来源行的 `register` 字段同一套名称 |
| 12 册候选 | `candidates`，本次精确求解最多支持 20 个（作业规模为 12） |
| 租金 | 每个候选册的 `rent`（也接受 `cost`/`fee`/`price` 等别名） |
| 预算 | `budget`，硬约束；不填表示不设上限 |
| 门牌与出处束 | `doorplates[].registers`：保住该门牌所需的全部候选册；`schools`/`sources` 保留各校出处 |
| 户数相同 | 每个门牌权重默认 1；也可用 `households`/`weight` 给出门牌户数权重 |
| 凭单号 | `order_no`（也接受 `receipt`/`voucher_no`/`renewal_id` 等）；缺省时服务生成 `RN-时间戳-随机` |
| 保住的门牌 | 其证据束完全包含在续租集合中的门牌 |
| 退回补录 | 续租后 `stage-catchment-register` 中引用未续候选册的行进入 `feed_rejection`，原因 `register_not_renewed` |
| 已收稿仍可发布 | 续租前已 `accepted` 的 `feed_line` 不受门禁影响，照常 `publish-catchment-register` |

## 动作

所有动作同时挂在 CLI 子命令与 `POST /v1/actions/{action}` 上；动作名对
`_`/大小写/连字符变体宽容（如 `renew_register_leases`）。

| 动作（首选名） | 用途 | 主要别名 |
| --- | --- | --- |
| `renew-register-leases` | 求解并提交续租单，返回凭单与台账 | `renew-registers`、`renew-register`、`register-renewal`、`submit-register-renewal`、`create-renewal-order`、`renew-volumes`、`renew` 等 |
| `plan-register-renewal` | 只试算不落库（`status:"planned"`） | `plan-renewal-selection`、`plan-register-leases` |
| `read-register-renewal` | 按凭单号回读续租册与保住的门牌 | `read-renewal-receipt`、`read-renewal-order`、`renewal-receipt`、`get-register-renewal` 等 |
| `list-register-renewals` | 续租单列表（`limit` 1–100，`after` 为序号游标） | `list-renewal-orders`、`renewal-orders` |
| `register-renewal-status` | 当前生效续租单；可带 `register` 查询某册是否在续 | `current-register-renewal`、`show-renewal-status` |

完整别名以 `python3 -m service actions` 为准（40 余个路由名指向同一组处理函数）。

## 求解规则

候选数为 12 时枚举全部 `2^12 = 4096` 个子集（候选 ≤20 时精确枚举），对每个
满足 `总租金 ≤ budget` 的子集计算：

1. **保住门牌数（及户数权重）最大**——门牌的必需册集合是选中集的子集才算保住；
2. 并列时**总租金最低**（馆里省租金）；
3. 再并列时**续租册数最多**（学校希望更多在编册继续收稿）；
4. 最后按候选顺序与掩码确定唯一结果，保证可重复。

响应同时给出 `ranked_plans`（前五名方案）、`optimal:true` 与 `tie_break`，
便于柜台核对。每个保住的门牌在 `preserved_doorplates` 中带回
`registers`/`register_labels`/`schools`/`sources`；未保住的门牌在
`unpreserved_doorplates[].missing_registers` 中列出缺哪几册。

同一 `order_no` 重复提交且输入摘要相同会回读原单；同号不同输入返回
`409 renewal_order_conflict`。凭单号查无此单返回 `404 renewal_order_missing`，
输入非法返回 `422 invalid_action_input`。

## 收稿门禁边界

- 只有存在至少一张已提交续租单后，门禁才生效；此前所有收稿行为与旧版本一致。
- 门禁只拦截**能对应到当前续租单候选册**且该册未续的来源行；引用不在候选清单
  中的旧档/外册（如街道办旧档）仍按原规则校验收录，避免把本次续租范围之外的
  档案误退。
- 被拦行沿用既有行隔离机制：批次照常落库，`accepted`/`rejected` 计数更新，
  可用 `source-rejections` 按位置查看原因 `register_not_renewed`。
- 若一个批次全部行被退回，`accepted=0`，发布时既有 `no_usable_source`(409)
  规则生效；续租前已收录的批次不受影响。

## 命令行示例

```sh
python3 -m service --db state/archive.sqlite3 renew-register-leases --input fixtures/register-renewal.json
```

`fixtures/register-renewal.json` 是端到端场景数组（10 步，含 12 册候选、凭单
回读、续租后重叠门牌查阅、晚到补录退回与空批次发布 409），可用以下命令逐步
校验：

```sh
python3 -m service --db state/renew-demo.sqlite3 demo --scenario fixtures/register-renewal.json
```

HTTP 示例：

```sh
curl -sS http://127.0.0.1:19905/health
curl -sS -X POST http://127.0.0.1:19905/v1/actions/renew-register-leases \
  -H 'Content-Type: application/json' --data @renewal.json
curl -sS -X POST http://127.0.0.1:19905/v1/actions/read-renewal-receipt \
  -H 'Content-Type: application/json' -d '{"receipt":"RR-RENEW-2026-001"}'
```

## 并发与性能

续租求解为纯内存枚举（12 册约 4096 次集合判定），写事务只插入少量凭单/候选/
门牌行；连接启用 `busy_timeout=8000` 与 WAL `synchronous=NORMAL`。在收稿
并发（36–60 个小批次、12–16 线程）压测下，续租分派耗时约 3–10ms，满足
“收稿与续租并发时续租耗时不超过 200 毫秒”的约定（回归见
`tests/test_register_renewal_feature.py::ConcurrencyLatency`）。

## 从既有档案派生候选

除调用方直接给出门牌束外，续租输入可省略 `candidates`，服务会从
`feed_line` 已收录行按单双号车道与学年日期窗口拆分的不重叠格子派生候选册与
门牌单元（与 `check-catchment-parity-coverage` 同一套端点拆分），并用
`rent_by_register`（按册名或规范化键）给出租金；也可显式传
`"derive_from_archive": true` 在显式候选之外合并档案格子。
