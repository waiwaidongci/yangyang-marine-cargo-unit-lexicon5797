# 海运舱单计量缩写和箱型的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`interpret-cargo-quantity` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-cargo-circular` | `packet`、`accepted`、`rejected` |
| 2 | `show-source-rejections` | `next_position`、`rejected` |
| 3 | `publish-cargo-circular` | `version` |
| 4 | `interpret-cargo-quantity` | `outcome`、`match_ids` |
| 5 | `capture-declaration-query` | `case`、`created` |
| 6 | `flag-evidence` | `incident_sequence` |
| 7 | `interpret-cargo-quantity` | `outcome` |
| 8 | `replay-observation` | `result_changed`、`live_outcome` |
| 9 | `review-observation` | HTTP 409 |
| 10 | `clear-evidence` | `incident_sequence` |
| 11 | `stage-cargo-circular` | `packet`、`accepted`、`rejected` |
| 12 | `publish-cargo-circular` | `version` |
| 13 | `interpret-cargo-quantity` | `outcome`、`match_ids` |
| 14 | `restore-cargo-circular` | `version`、`restored_from` |
| 15 | `interpret-cargo-quantity` | `outcome`、`match_ids` |
| 16 | `review-observation` | `verdict`、`ordinal` |

## 合并两票补正通告

`fixtures/merge-demo.json` 演示两票补正先后到港、改动同一个冷藏箱缩写（先核对的净重因子 1000，后到的 1016）时的合并核对流程。对新库运行 `python3 -m service --db state/merge.sqlite3 demo --scenario fixtures/merge-demo.json`。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-cargo-circular` | `packet`、`accepted`、`rejected` |
| 2 | `publish-cargo-circular` | `version`、`record_count` |
| 3 | `stage-cargo-circular` | `packet`、`accepted`（先核对的一票） |
| 4 | `stage-cargo-circular` | `packet`、`accepted`（后到的一票） |
| 5 | `merge-cargo-circulars` | HTTP 409（冲突行未指定采用来源） |
| 6 | `merge-cargo-circulars` | `version`、`adopted`、`shelved`、`changes`、`created` |
| 7 | `merge-cargo-circulars` | 原样重试：`version` 不变、`created` 为 false |
| 8 | `publication-history` | `live_version`（重试未新增版本） |
| 9 | `interpret-cargo-quantity` | `outcome`、`matches`（`source_packet` 指向采用的通告） |
| 10 | `publish-cargo-circular` | HTTP 409（已合并的票不能逐票发布） |
| 11 | `publish-cargo-circular` | HTTP 409（同上，另一票） |
| 12 | `show-merge-decision` | `packets`、`adopted`、`shelved`、`digest` |
| 13 | `compare-publications` | `difference`（未涉及的旧记录不在其中） |
| 14 | `browse-publication` | `records`（每条记录的当前来源） |
