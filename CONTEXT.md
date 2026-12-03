# API Client MCP Server

面向 AI Agent 的通用 API 联调与请求执行上下文，覆盖 HTTP/HTTPS 无状态请求、可选内存鉴权会话、SSE 事件流订阅与 WebSocket 全双工通信。

## Language

**ApiSession**:
由调用方按名称创建并复用的一组内存 HTTP 上下文，包含基础地址、默认请求头、Cookie 容器与默认网络选项。
_Avoid_: Session Context, Auth Profile, Env Profile, Cookie Session

**SseSubscription**:
受服务端连接池托管的持久化 Server-Sent Events（SSE）单向事件流订阅，拥有全局唯一的 `sse_id` 标识与内置游标状态。
_Avoid_: SSE Connection, Stream Session, Event Channel

**WsConnection**:
受服务端连接池托管的持久化 WebSocket 全双工长连接通道，拥有全局唯一的 `ws_id` 标识与消息收发缓冲。
_Avoid_: WS Session, Socket Instance, WebSocket Channel
