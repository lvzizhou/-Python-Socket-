# SocketLab V3 协议与接口

本文说明真实文件服务的 TCP 应用协议、网页 HTTP API、任务状态及错误处理。它对应 `transfer.py`、`manager.py`、`web.py` 和 `docs/app.js`。独立六场景实验的简化协议位于 `core.py`，不与文件服务混用。

## 1 通信分工

| 链路 | 内容 | 消息边界 |
|---|---|---|
| 浏览器 → HTTP API | 导入文件、创建任务、取消、诊断、服务控制 | HTTP 请求 |
| HTTP API → 浏览器 | 状态快照、任务 ID、错误与诊断结果 | HTTP JSON 响应 |
| Python 客户端 ↔ 文件服务 | `list`、`get`、`put` 及元数据 | 4 字节长度前缀 + UTF-8 JSON |
| 文件服务 → 客户端 | `get` 文件主体 | 元数据规定的 `size - offset` 个原始字节 |
| 客户端 → 文件服务 | `put` 文件主体 | 请求规定的 `size` 个原始字节 |

网页默认监听 `127.0.0.1:8090`，文件服务使用单独的动态端口。浏览器不能直接调用 Python 原始 Socket，HTTP 层负责把操作交给后台任务。

## 2 控制帧

```text
+-------------------------+--------------------------------+
| 4 字节无符号大端长度 N   | N 字节 UTF-8 JSON              |
+-------------------------+--------------------------------+
```

长度是编码后的字节数，不是字符串字符数。收方先精确接收 4 字节，再循环接收 N 字节；一次 `recv` 不保证取到完整消息。`core.send_frame` 使用 `struct.pack("!I", N)`，`recv_frame` 使用 `exact` 循环读取。

文件服务读取请求控制帧的上限为 16 KiB。客户端根据预期响应类型限制控制帧大小。文件正文不适用 JSON 控制帧的长度上限；单个文件最大 512 MiB，以 64 KiB 块流式读写。64 KiB 不是 TCP 报文大小。

## 3 公共字段

文件服务控制请求使用下面的公共字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `version` | 整数 | 当前应用协议为 `1`；与产品版本 V3 不同 |
| `request_id` | 字符串 | 标记请求，响应原样返回；客户端可自动生成 |
| `op` | 字符串 | `list`、`get` 或 `put` |
| `token` | 字符串 | 当前内部会话口令，平台自动生成与管理 |

文件控制协议的 `request_id` 为 1～128 个字符的字符串。HTTP 创建任务的编号另有限制，见第 9 节；网页统一生成符合两者约束的编号。

响应包含 `version` 和 `request_id`。成功响应根据操作返回 `files`、`file`、`offset`、`ready` 或 `verified`。客户端检查协议版本和请求关联，不把不匹配的响应当成当前请求的成功结果。

这里的 `token` 是内部访问限制，不是 TLS，也不是完整用户认证体系。文档示例中的口令是占位符；任务事件、页面快照及导出不应包含真实口令。

## 4 list 获取文件目录

请求示意：

```json
{
  "version": 1,
  "request_id": "list-example-1",
  "op": "list",
  "token": "<internal-session-token>"
}
```

成功响应示意：

```json
{
  "version": 1,
  "request_id": "list-example-1",
  "files": [
    {
      "id": "0123456789abcdef0123456789abcdef",
      "name": "example.pdf",
      "size": 1048576,
      "sha256": "<64 lowercase hexadecimal characters>",
      "created": 1796169600.0
    }
  ]
}
```

以上大小、时间和 ID 仅解释字段，不是实测结果。文件 ID 由服务端生成，磁盘路径不能直接作为请求参数。

## 5 get 下载与偏移恢复

```json
{
  "version": 1,
  "request_id": "get-example-1",
  "op": "get",
  "token": "<internal-session-token>",
  "id": "0123456789abcdef0123456789abcdef",
  "offset": 524288
}
```

服务端验证 `0 <= offset <= size`，返回文件元数据和接受的 `offset`，随后调用 `seek(offset)`，发送剩余原始字节。客户端把接收数据追加到 `.part`，达到完整大小后计算整个文件摘要，一致才通过 `os.replace` 发布成果。

部分文件标识综合命名空间、文件 ID 和源摘要，避免不同文件误用同一个断点。重新导入会得到新文件 ID，因此恢复旧任务应沿用原条目。进程重启后部分文件仍在磁盘，下一次请求可继续；原任务线程不会自动复活。

为了验证异常，`get` 可携带受控的 `fault: "corrupt"`。它改变本次发送的文件字节，保持源摘要不变，不修改用户原始文件或发送副本。接收端应检测不一致并拒绝发布。该模式用于完整性验证，不属于真实链路误码模拟。

## 6 put 上传

`put` 请求携带 `name`、`size`、`sha256`。服务端完成参数验证后返回 `ready: true`；客户端发送恰好 `size` 个原始字节；服务端计算摘要，一致才发布并返回 `verified: true`。

底层 `push` / `put` 由源码和测试支持。当前网页的“选择真实文件”通过 HTTP 导入发送目录，网页主线使用 `get` 接收，不能将浏览器导入说成已经演示了 TCP `put`。

## 7 错误与重试

结构化错误响应示意：

```json
{
  "version": 1,
  "request_id": "get-example-1",
  "error": "续传偏移无效",
  "code": "INVALID_OFFSET",
  "retryable": false,
  "stage": "request"
}
```

客户端异常保留错误码、是否可重试及阶段。连接失败、超时等情况可能发生在收到服务端响应之前，因此部分错误由客户端本地生成。

| 类别 | 处理原则 |
|---|---|
| 连接失败、读取超时、连接提前关闭 | 保留可信断点；允许有界重试 |
| 受控接收中断 | 保留断点；自动模式后续尝试恢复正常接收 |
| 用户取消 | 保留部分文件，停止自动恢复 |
| 口令、协议、参数、文件身份问题 | 停止，显示具体阶段和错误 |
| 整文件 SHA 不一致 | 删除不可信部分文件，拒绝发布，不自动重试 |
| 本地磁盘读写问题 | 停止，提示检查本地存储 |

主要错误码如下。它们用于稳定判断，中文错误说明供页面阅读；本地客户端与服务端都可以产生错误。

| 错误码 | 主要含义 | 自动重试 |
|---|---|---|
| `CONNECT_FAILED` | 未建立文件服务连接 | 可重试 |
| `TIMEOUT` | Socket 等待超时 | 可重试 |
| `CONNECTION_CLOSED` | 连接提前关闭或被重置 | 可重试 |
| `DEMO_INTERRUPTED` | 按设置主动中断一次接收 | 可重试 |
| `CANCELLED` | 用户取消 | 否 |
| `VERSION_UNSUPPORTED` | 不支持的应用协议版本 | 否 |
| `AUTH_FAILED` | 内部口令不符 | 否 |
| `FILE_NOT_FOUND` | 文件目录中不存在对应条目 | 否 |
| `INVALID_OFFSET` | 偏移超出合法范围 | 否 |
| `SOURCE_CHANGED` | 元数据或偏移响应与预期不符 | 否 |
| `INTEGRITY_FAILED` | 接收内容与源摘要不一致 | 否 |
| `FAULT_NOT_APPLICABLE` | 内容异常模式没有剩余字节可修改 | 否 |
| `UNKNOWN_OPERATION` | 不支持的控制操作 | 否 |
| `PROTOCOL_ERROR` | JSON、响应关联或控制参数无效 | 否 |
| `IO_ERROR` | 文件读写或存储异常 | 否 |

`get` 的结构化错误帧在进入下载正文之前返回。下载正文流已经开始后，服务端发生异常会关闭连接，接收端按字节不足识别错误；不会把 JSON 错误文本追加到下载正文中。`put` 的最终成功或校验错误则位于上传正文之后，由客户端继续读取控制帧。

自动恢复最多三次，等待间隔为 1、2、4 秒。等待期间仍可取消。该策略重建应用连接并从磁盘断点继续，不改变操作系统 TCP 自身的重传与拥塞控制。

## 8 HTTP API

HTTP API 仅服务控制页面，使用 JSON 请求时设置 `Content-Type: application/json`。接口检查 Host / Origin；文件上传是二进制请求体，不是 JSON。

| 方法 | 路径 | 请求内容 | 主要响应 |
|---|---|---|---|
| GET | `/api/status` | 无 | 文件服务、文件、任务、接收成果的快照 |
| POST | `/api/import/<encoded-name>` | 原始文件字节 | 导入文件元数据 |
| POST | `/api/demo` | `{}` | 准备 8 MiB 演示文件 |
| POST | `/api/jobs` | 任务参数与 `request_id` | `job_id`，重复请求返回原任务 |
| POST | `/api/cancel` | `{"id":"任务ID"}` | 取消请求已登记 |
| POST | `/api/diagnose` | `{"id":"任务ID"}` | 当前检查与历史证据组成的诊断 |
| POST | `/api/service` | `{"action":"stop"}` 或 `start` | 文件服务状态 |
| GET | `/api/history` | 无 | 最近终态历史 |
| GET | `/api/download/<encoded-name>` | 无 | 已发布接收文件的字节 |

停止文件服务会关闭文件监听和已接受的文件连接，HTTP 控制台继续运行；启动时尝试恢复原地址。实验室的 TCP / UDP / DNS 服务由 `Lab` 管理，与这个控制独立。

创建文件任务示意：

```json
{
  "kind": "pull",
  "request_id": "request-example-1",
  "file_id": "0123456789abcdef0123456789abcdef",
  "rate_mib": 1,
  "profile": "interrupt",
  "auto_retry": true
}
```

`profile` 为 `normal`、`interrupt` 或 `corrupt`；`rate_mib` 可选 0、1、4、16，0 表示不限速。限速是应用主动等待，不能作为网络链路带宽测量。

创建实验任务携带 `kind: "experiment"`、`scenario` 和 `clients`；`clients` 范围 1～10。实验任务不支持中途取消，会在本轮探测结束后返回结果。

## 9 请求 ID 的两种职责

- **HTTP 创建任务 ID**：客户端为一次点击生成 `request_id`。相同 ID 和参数重复提交，返回原来的 `job_id`；相同 ID 对应不同参数应拒绝，避免一次请求被悄悄解释成另一个任务。
- **TCP 控制请求 ID**：关联控制请求与响应，以及任务事件中的通信过程。文件任务中的多次尝试可以记录各次通信。

任务去重只在当前平台进程内有效，不是永久事务，也不承诺服务崩溃后的“恰好执行一次”。同文件活动任务互斥仍然独立存在，用于避免两条任务同时写同一个部分文件。

HTTP `request_id` 为 1～96 位字母、数字或 `_ . : -`。成功创建返回 `reused: false`；重复请求命中返回 `reused: true`。参数冲突的响应错误文本包含 `REQUEST_CONFLICT`。POST 处理中的参数或任务异常返回状态 400 和 JSON `error`、`code` 字段；没有专用异常码时 `code` 为 `INVALID_REQUEST`。其他拒绝响应可能只含 `error`，客户端应保留兼容性。HTTP 响应不包含 TCP 错误包中的全部阶段与重试字段。

## 10 任务状态与事件

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running
    queued --> cancelled: 执行前已取消
    running --> done: 接收并校验成功
    running --> retry_wait: 可重试异常
    retry_wait --> running: 等待结束重新连接
    running --> error: 不可重试或次数耗尽
    running --> cancelled: 用户取消
    retry_wait --> cancelled: 等待期间取消
    done --> [*]
    error --> [*]
    cancelled --> [*]
```

`queued` 是提交到后台线程后的短暂状态，不代表持久化队列。最多四个活跃任务，`retry_wait` 也占用活跃名额；超出限制时拒绝创建，不无限排队。

事件包含发生时间、相对任务开始的毫秒数、事件类型、阶段和说明，保留有限条数以便页面展示。阶段指标来自 `perf_counter` 等实际计时，JSON 历史保存终态快照；事件不是网络抓包，不能据此列出每个 TCP 包。

## 11 指标读法

| 指标 | 含义 | 不应解释为 |
|---|---|---|
| `connect_ms` | TCP 建立连接耗时 | 纯链路 RTT |
| `metadata_ms` | 获取并处理元数据的耗时 | 正文下载时间 |
| `first_byte_ms` | 当前请求到首个文件正文数据的等待 | 物理网络单向时延 |
| `receive_ms` | 本次正文接收阶段耗时，可能包含接收限速等待 | 不受应用控制的链路速度 |
| `verify_ms` | 整文件摘要计算耗时 | 网络传输耗时 |
| `bytes_received` | 当前尝试新接收的正文计数 | 整个任务累计字节或 TCP 开销 |
| `resumed_bytes` | 本次开始前已有的部分文件字节 | 本次新传输的字节 |
| `total_received_bytes` | 同一任务各次尝试累计新接收的正文计数 | 加上断点后得到的总文件大小 |
| `recovery_ms` | 首次可重试异常到最终接收、校验和发布完成的耗时 | 单独的 TCP 重连耗时 |

页面可能展示当前尝试的阶段计时和任务累计指标，读取时应结合标签和事件。没有样本的指标应与有效的 0 区分。
