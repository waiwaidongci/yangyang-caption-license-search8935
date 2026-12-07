# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

电话点片使用三个动作：`hotline-open` 按片名快照候选影片和接通时可领的语种，
`hotline-answer` 逐条记录一次问答（`question`、`language`、`answer`），
`hotline-readback` 回读认出哪部片、以及现在是否还能领字幕。`hotline-answer`
按 `(call_id, question)` 去重：两席先到的一席生效，重试同一答话原样返回且
`recorded` 为 `false`，答话不同则返回 409。
