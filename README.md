# MiMo API Proxy

mimocode free模型代理给claude code及其他agent使用

Anthropic Messages API ↔ MiMo free API 双向代理服务器，支持完整的工具调用（Tool Use）格式转换。

## 功能特性

- **双协议支持**：同时提供 Anthropic (`/v1/messages`) 和 OpenAI (`/v1/chat/completions`) 两种 API 格式
- **完整 Tool Use 翻译**：自动转换 Anthropic ↔ OpenAI 的工具调用格式
- **流式/非流式响应**：两种模式均完整支持
- **JWT 认证**：自动获取、缓存和刷新 JWT token
- **可选上游代理**：支持通过命令行参数或环境变量配置 HTTP 代理
- **线程安全**：使用 `ThreadingHTTPServer` 处理并发请求
- **CORS 支持**：允许跨域请求
- **自动重试**：遇到 401/403/429 错误时自动刷新 token 并重试

## 快速开始

### 前置条件

- Python 3.7+
- requests 库

```bash
pip install requests
```

### 启动服务

```bash
# 默认启动（监听 0.0.0.0:8081）
python mimo_proxy_v1.py

# 指定端口
python mimo_proxy_v1.py --port=9090

# 使用代理
python mimo_proxy_v1.py --proxy=http://127.0.0.1:7890

# 完整参数
python mimo_proxy_v1.py --host=127.0.0.1 --port=9090 --proxy=http://127.0.0.1:7890
```

### 启动参数

| 参数 | 环境变量 | 默认值 | 说明 |
|------|----------|--------|------|
| `--host` | `MIMO_PROXY_HOST` | `0.0.0.0` | 监听地址 |
| `--port` | `MIMO_PROXY_PORT` | `8081` | 监听端口 |
| `--api-base` | `MIMO_API_BASE` | `https://api.xiaomimimo.com` | MiMo API 地址 |
| `--proxy` | `MIMO_UPSTREAM_PROXY` | 无 | 上游 HTTP 代理，如 `http://127.0.0.1:7890` |

## API 端点

### Anthropic 格式

```
POST /v1/messages
POST /messages
```

请求体遵循 Anthropic Messages API 规范：

```json
{
  "model": "any-model",
  "max_tokens": 4096,
  "system": "You are a helpful assistant.",
  "messages": [
    {"role": "user", "content": "Hello!"}
  ],
  "tools": [...],
  "stream": false
}
```

### OpenAI 格式

```
POST /v1/chat/completions
```

请求体遵循 OpenAI Chat Completions API 规范：

```json
{
  "model": "any-model",
  "messages": [
    {"role": "system", "content": "You are a helpful assistant."},
    {"role": "user", "content": "Hello!"}
  ],
  "tools": [...],
  "stream": false
}
```

### 模型列表

#### 获取所有模型

```
GET /v1/models
```

响应：

```json
{
  "object": "list",
  "data": [
    {
      "id": "mimo-auto",
      "object": "model",
      "created": 1700000000,
      "owned_by": "xiaomi"
    }
  ]
}
```

#### 查询单个模型

```
GET /v1/models/{model_id}
```

响应：

```json
{
  "id": "mimo-auto",
  "object": "model",
  "created": 1700000000,
  "owned_by": "xiaomi"
}
```

#### 示例

```bash
# 获取模型列表
curl http://localhost:8081/v1/models

# 查询单个模型
curl http://localhost:8081/v1/models/mimo-auto
```

## Tool Use 格式转换

代理自动处理两种 API 格式之间的工具调用转换：

### Anthropic → OpenAI

```
Anthropic tool_use block → OpenAI tool_calls 数组
Anthropic tool_result block → OpenAI tool role message
```

### OpenAI → Anthropic

```
OpenAI tool_calls → Anthropic tool_use content blocks
OpenAI tool role message → Anthropic tool_result blocks
```

### 示例：Anthropic 格式工具调用

```json
{
  "model": "any-model",
  "max_tokens": 1024,
  "messages": [
    {
      "role": "user",
      "content": "What's the weather in Beijing?"
    }
  ],
  "tools": [
    {
      "name": "get_weather",
      "description": "Get weather for a location",
      "input_schema": {
        "type": "object",
        "properties": {
          "location": {"type": "string"}
        }
      }
    }
  ]
}
```

### 示例：OpenAI 格式工具调用

```json
{
  "model": "any-model",
  "messages": [
    {"role": "user", "content": "What's the weather in Beijing?"}
  ],
  "tools": [
    {
      "type": "function",
      "function": {
        "name": "get_weather",
        "description": "Get weather for a location",
        "parameters": {
          "type": "object",
          "properties": {
            "location": {"type": "string"}
          }
        }
      }
    }
  ]
}
```

## 使用示例

### Python (Anthropic SDK)

```python
import anthropic

client = anthropic.Anthropic(
    base_url="http://localhost:8081",
    api_key="not-needed"  # 代理处理认证
)

message = client.messages.create(
    model="any-model",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello!"}]
)
print(message.content[0].text)
```

### Python (OpenAI SDK)

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8081/v1",
    api_key="not-needed"
)

response = client.chat.completions.create(
    model="any-model",
    messages=[{"role": "user", "content": "Hello!"}]
)
print(response.choices[0].message.content)
```

### curl

```bash
# Anthropic 格式
curl -X POST http://localhost:8081/v1/messages \
  -H "Content-Type: application/json" \
  -H "anthropic-version: 2023-06-01" \
  -d '{
    "model": "any-model",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "Hello!"}]
  }'

# OpenAI 格式
curl -X POST http://localhost:8081/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "any-model",
    "messages": [{"role": "user", "content": "Hello!"}]
  }'
```

## 错误处理

代理会将上游错误转换为标准格式返回：

| HTTP 状态码 | 说明 |
|------------|------|
| 400 | 无效的 JSON 请求体 |
| 404 | 未知的 API 端点 |
| 502 | 上游 API 错误或连接失败 |
| 504 | 上游 API 超时 |

错误响应格式：

```json
{
  "type": "error",
  "error": {
    "type": "invalid_request_error",
    "message": "error description"
  }
}
```

## 架构说明

```
┌─────────────────┐     ┌──────────────────┐     ┌─────────────────┐
│  Client          │────▶│  MiMo Proxy      │────▶│  MiMo API       │
│  (Anthropic/OAI) │◀────│  (Port 8081)     │◀────│  (xiaomimimo)   │
└─────────────────┘     └──────────────────┘     └─────────────────┘
                               │
                               │ Tool Use
                               │ Translation
                               ▼
                        ┌──────────────────┐
                        │  Format Convert  │
                        │  Anthropic ↔ OAI │
                        └──────────────────┘
```

### 核心流程

1. **请求接收**：HTTP Handler 解析请求，识别 API 格式
2. **格式转换**：将 Anthropic/OpenAI 格式转换为 MiMo 内部格式
3. **JWT 认证**：自动获取和管理 JWT token
4. **转发请求**：向 MiMo API 发送请求
5. **响应转换**：将 MiMo 响应转换回请求方的格式
6. **流式处理**：对于流式请求，实时转换 SSE 事件格式

## 环境变量

| 变量名 | 说明 | 默认值 |
|--------|------|--------|
| `MIMO_PROXY_HOST` | 监听地址 | `0.0.0.0` |
| `MIMO_PROXY_PORT` | 监听端口 | `8081` |
| `MIMO_API_BASE` | MiMo API 地址 | `https://api.xiaomimimo.com` |
| `MIMO_UPSTREAM_PROXY` | 上游代理地址 | 无 |
| `MIMO_CLIENT_ID` | 自定义客户端标识 | 自动生成 |

## 许可证

MIT
