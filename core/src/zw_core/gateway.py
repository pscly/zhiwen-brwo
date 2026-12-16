"""CDP 网关：把只监听 127.0.0.1 的浏览器调试端口，安全地暴露到局域网。

## 为什么需要它

Chrome 的 DevTools 协议是**两段式**：

```
① GET /json/version  →  {"webSocketDebuggerUrl": "ws://127.0.0.1:21001/devtools/browser/<GUID>"}
② 连那个 ws
```

`webSocketDebuggerUrl` 里写死了 `127.0.0.1:<端口>`。跨机时客户端拿到它去连，
连的是**它自己**的回环地址，必然失败。

所以网关的核心职责**不是转发，是重写**：把响应里的地址换成网关自己的地址（并带上短期令牌）。

## 为什么每次连接都要令牌

CDP 等于浏览器的全部权限（能读所有 cookie、能注入任意脚本）。所以：
- 令牌是短期的（默认 15 分钟）、单环境的；
- 令牌只存 `sha256`，泄露数据库也不等于泄露令牌；
- 令牌里不含任何密钥派生信息。

## 0.2.0 修的两处

1. **`/json/new` 需要 PUT**。新版 Chromium 只接受 `PUT /json/new?url=…`，
   以前网关只会 GET，于是"用网关新建标签页"这条能力实际不可用。
2. **`/json/close/{id}` 与 `/json/activate/{id}`** 一并放行。
   另外响应里的 `devtoolsFrontendUrl` 现在是**指向真实上游的相对路径**，
   不再是拼错的网关地址——以前它会被改写成 `http://gw/cdp/<id>/devtools/...`，
   而网关并不提供 DevTools 前端页面，点开就是 404。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
import websockets
from starlette.websockets import WebSocket, WebSocketDisconnect

logger = logging.getLogger("zw.gateway")

# 直连上游时的超时（秒）
HTTP_TIMEOUT = 20.0
WS_PING_INTERVAL = 25
WS_PING_TIMEOUT = 60

# 需要重写地址的字段
_WS_FIELDS = ("webSocketDebuggerUrl",)
_URL_FIELDS = ("devtoolsFrontendUrl",)


@dataclass
class Route:
    profile_id: str
    port: int
    name: str = ""
    process_id: int | None = None

    def owned(self) -> bool:
        if self.process_id is None:
            return True
        from .services import engines, manager

        return bool(engines.owner_for(self.port, manager.udd_path(self.profile_id), self.process_id))


class Router:
    """网关路由表。进程内内存态，core 重启后由 manager 重建。"""

    def __init__(self) -> None:
        self._routes: dict[str, Route] = {}
        self._conns: dict[str, int] = {}

    def register(self, profile_id: str, port: int, name: str = "", *, process_id: int | None = None) -> None:
        # `ZW_GATEWAY_ENABLED=false` 时**不登记路由**。
        # 这个开关以前只在配置里有定义、全项目没人读（设了等于没设）。
        # 语义：关掉之后 `/cdp/<id>` 一律 404，只能本机直连 127.0.0.1:<port> ——
        # 适合"这台机器根本不对外提供 CDP"的部署，少一层暴露面。
        from .config import get_settings

        if not get_settings().gateway_enabled:
            logger.info("网关已关闭（ZW_GATEWAY_ENABLED=false），不登记路由 profile=%s", profile_id)
            return
        self._routes[profile_id] = Route(profile_id=profile_id, port=port, name=name, process_id=process_id)
        logger.info("网关登记路由 profile=%s port=%s", profile_id, port)

    def unregister(self, profile_id: str) -> None:
        if self._routes.pop(profile_id, None):
            logger.info("网关撤销路由 profile=%s", profile_id)
        self._conns.pop(profile_id, None)

    def get(self, profile_id: str) -> Route | None:
        return self._routes.get(profile_id)

    def connections(self, profile_id: str) -> int:
        return self._conns.get(profile_id, 0)

    def all(self) -> list[dict[str, Any]]:
        return [
            {"profile_id": r.profile_id, "port": r.port, "name": r.name, "connections": self._conns.get(r.profile_id, 0)}
            for r in self._routes.values()
        ]

    def add_conn(self, profile_id: str, limit: int) -> bool:
        cur = self._conns.get(profile_id, 0)
        if cur >= limit:
            return False
        self._conns[profile_id] = cur + 1
        return True

    def drop_conn(self, profile_id: str) -> None:
        cur = self._conns.get(profile_id, 0)
        if cur <= 1:
            self._conns.pop(profile_id, None)
        else:
            self._conns[profile_id] = cur - 1


ROUTER = Router()


# ── 地址重写 ──────────────────────────────────────────────
def rewrite_payload(payload: Any, profile_id: str, port: int, public_base: str, token: str, udd_tail: str = "") -> Any:
    """把 CDP 发现接口里的回环地址改写成网关地址。

    public_base 形如 `http://192.168.3.6:8730`，websocket 时换成 ws://。
    """
    http_base = public_base.rstrip("/") + f"/cdp/{profile_id}"
    ws_base = http_base.replace("http://", "ws://").replace("https://", "wss://")
    q = f"?token={token}" if token else ""
    upstream_hosts = (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}", f"0.0.0.0:{port}")

    def fix_ws(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        idx = value.find("/devtools/")
        tail = value[idx:] if idx >= 0 else ""
        return f"{ws_base}{tail}{q}"

    def fix_url(value: Any) -> Any:
        """devtoolsFrontendUrl 指向的是 DevTools 前端资源，网关不提供它。

        保留相对路径（`/devtools/inspector.html?...`）并去掉回环主机名即可：
        前端页面由浏览器自己托管，客户端如果真要用可以走 ptrace 之外的方式取。
        不改成网关地址，避免给出一个必然 404 的链接。
        """
        if not isinstance(value, str):
            return value
        for host in upstream_hosts:
            value = value.replace(f"http://{host}", "")
            value = value.replace(host, "")
        if value.startswith("http"):
            # 兜底：把任何残留的回环绝对地址降级为相对路径
            for scheme in ("http://", "https://"):
                if value.startswith(scheme):
                    rest = value[len(scheme):]
                    slash = rest.find("/")
                    value = rest[slash:] if slash >= 0 else "/"
        if value.startswith("/devtools/"):
            return f"{value}{'&' if '?' in value else '?'}ws={quote(ws_base, safe='')}{q.replace('?', '')}"
        return value

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, val in list(node.items()):
                if key in _WS_FIELDS:
                    node[key] = fix_ws(val)
                elif key in _URL_FIELDS:
                    node[key] = fix_url(val)
                else:
                    walk(val)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    # 兜底：任何漏网的裸回环地址（只替换 host:port，别动 token 里的内容）
    text = json.dumps(payload, ensure_ascii=False)
    gw_host = public_base.split("://", 1)[-1].rstrip("/")
    for host in upstream_hosts:
        text = text.replace(host, gw_host)
    if udd_tail:
        text = text.replace(udd_tail, "")
    return json.loads(text)


# ── HTTP 发现接口 ─────────────────────────────────────────
async def proxy_http(
    profile_id: str,
    path: str,
    public_base: str,
    token: str,
    method: str = "GET",
) -> tuple[int, bytes, dict[str, str]]:
    route = ROUTER.get(profile_id)
    if route is None or not await asyncio.to_thread(route.owned) or ROUTER.get(profile_id) is not route:
        return (
            503,
            json.dumps(
                {"ok": False, "code": "ROUTE_NOT_FOUND", "message": f"网关没有 {profile_id} 的路由（环境未启动？）"},
                ensure_ascii=False,
            ).encode(),
            {"content-type": "application/json; charset=utf-8"},
        )

    url = f"http://127.0.0.1:{route.port}{path}"
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, trust_env=False) as client:
            resp = await client.request(method, url)
    except httpx.HTTPError as exc:
        return (
            502,
            json.dumps({"ok": False, "code": "UPSTREAM_ERROR", "message": f"连不上浏览器调试端口：{exc}"}, ensure_ascii=False).encode(),
            {"content-type": "application/json; charset=utf-8"},
        )

    body = resp.content
    headers = {"content-type": resp.headers.get("content-type", "application/json")}
    if "json" in headers["content-type"]:
        try:
            payload = json.loads(body)
            payload = rewrite_payload(payload, profile_id, route.port, public_base, token)
            body = json.dumps(payload, ensure_ascii=False).encode()
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
    return resp.status_code, body, headers


# ── WebSocket 反向代理 ────────────────────────────────────
async def proxy_ws(websocket: WebSocket, profile_id: str, path: str, limit: int) -> None:
    route = ROUTER.get(profile_id)
    if route is None or not await asyncio.to_thread(route.owned) or ROUTER.get(profile_id) is not route:
        await websocket.close(code=1013, reason="route-not-found")
        return

    if not ROUTER.add_conn(profile_id, limit):
        await websocket.accept()
        await websocket.close(code=1013, reason="too-many-connections")
        return

    await websocket.accept()

    # 把这次连接算作"环境在用"，空闲回收不会误杀
    try:
        from .services import manager as mgr

        mgr.touch(profile_id)
    except Exception:
        pass

    upstream_url = f"ws://127.0.0.1:{route.port}{path}"
    peer = f"{websocket.client.host}:{websocket.client.port}" if websocket.client else "?"
    logger.info("CDP 接入 profile=%s peer=%s path=%s", profile_id, peer, path)
    started = time.time()
    try:
        async with websockets.connect(
            upstream_url,
            max_size=256 * 1024 * 1024,
            ping_interval=WS_PING_INTERVAL,
            ping_timeout=WS_PING_TIMEOUT,
            open_timeout=15,
        ) as upstream:

            async def client_to_upstream() -> None:
                while True:
                    msg = await websocket.receive()
                    if msg["type"] == "websocket.disconnect":
                        raise WebSocketDisconnect(msg.get("code", 1000))
                    if msg.get("text") is not None:
                        await upstream.send(msg["text"])
                    elif msg.get("bytes") is not None:
                        await upstream.send(msg["bytes"])

            async def upstream_to_client() -> None:
                async for data in upstream:
                    if isinstance(data, str):
                        await websocket.send_text(data)
                    else:
                        await websocket.send_bytes(data)

            tasks = [asyncio.create_task(client_to_upstream()), asyncio.create_task(upstream_to_client())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, websockets.ConnectionClosed)):
                    logger.warning("CDP 转发异常 profile=%s: %s", profile_id, exc)
    except websockets.InvalidURI:
        await websocket.close(code=1011, reason="bad-upstream-url")
    except (OSError, websockets.WebSocketException) as exc:
        logger.warning("CDP 上游连接失败 profile=%s: %s", profile_id, exc)
        try:
            await websocket.close(code=1011, reason="upstream-unavailable")
        except Exception:
            pass
    finally:
        ROUTER.drop_conn(profile_id)
        logger.info(
            "CDP 断开 profile=%s peer=%s 时长=%.1fs 当前连接=%s",
            profile_id, peer, time.time() - started, ROUTER.connections(profile_id),
        )
        try:
            await websocket.close()
        except Exception:
            pass
