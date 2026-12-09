# 历史校区界册的号段和单双号招生范围的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`check-catchment-parity-coverage` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-catchment-register` | `accepted`、`rejected` |
| 2 | `source-rejections` | `rejected` |
| 3 | `publish-catchment-register` | `generation`、`applied` |
| 4 | `find-historical-catchment` | `outcome`、`scope`、`generation` |
| 5 | `check-catchment-parity-coverage` | `status`、`violations`、`generation` |
| 6 | `record-school-address-lookup` | `outcome` |
| 7 | `open-repair-case` | `created` |
| 8 | `resolve-repair-case` | HTTP 409 |
| 9 | `stage-catchment-register` | `accepted`、`rejected` |
| 10 | `publish-catchment-register` | `generation`、`applied` |
| 11 | `check-catchment-parity-coverage` | `status`、`violations`、`generation` |
| 12 | `find-historical-catchment` | `outcome`、`scope`、`generation` |
| 13 | `replay-reading-trace` | `changed`、`outcome` |
| 14 | `resolve-repair-case` | `status`、`report` |
| 15 | `review-reading-trace` | `review_sequence` |
