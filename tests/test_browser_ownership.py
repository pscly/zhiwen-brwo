"""相同根目录、相同端口、相同 PID 均不足以证明窗口归属。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from zw_core.services import engines


@pytest.mark.parametrize("case", ["sibling", "suffix", "renderer", "url", "unknown", "other_port"])
def test_wait_ready_accepts_only_matching_profile(tmp_path, monkeypatch, case):
    udd = tmp_path / "带 空格" / "udd"
    port = 21111
    ws = f"ws://127.0.0.1:{port}/devtools/browser/test"
    if case == "other_port":
        ws = ws.replace("21111", "21112")
    monkeypatch.setattr(engines.httpx, "get", lambda *a, **kw: SimpleNamespace(
        status_code=200, json=lambda: {"webSocketDebuggerUrl": ws}))
    args = {
        "sibling": f'chrome "--user-data-dir={tmp_path / "another" / "udd"}"',
        "suffix": f'chrome "--user-data-dir={udd}-backup"',
        "renderer": f'chrome --type=renderer "--user-data-dir={udd}"',
        "url": f'chrome "--user-data-dir={tmp_path}/other" "https://example.test/?name={udd}"',
        "unknown": "",
        "other_port": f'chrome "--user-data-dir={udd}"',
    }
    monkeypatch.setattr(engines, "port_owner_pid", lambda p: 1 if case != "unknown" else 0)
    monkeypatch.setattr(engines, "browser_cmdline", lambda p: args[case])
    with pytest.raises(engines.EngineError) as err:
        engines.wait_ready(port, timeout=1, udd=udd)
    assert err.value.code == "PORT_MISMATCH"
    monkeypatch.setattr(engines, "port_owner_pid", lambda p: 1)
    monkeypatch.setattr(engines, "browser_cmdline", lambda p: f'chrome "--user-data-dir={udd}"')
    ws = f"ws://127.0.0.1:{port}/devtools/browser/test"
    assert engines.wait_ready(port, timeout=1, udd=udd)[0] == ws


@pytest.mark.asyncio
async def test_stale_gateway_refuses_reused_listener(tmp_path, monkeypatch):
    from zw_core import gateway

    router = gateway.Router()
    monkeypatch.setattr(gateway, "ROUTER", router)
    monkeypatch.setattr(engines, "port_owner_pid", lambda port: 4321)
    router.register("profile-one", 21002, process_id=1234)
    monkeypatch.setattr(gateway.httpx, "AsyncClient", lambda **kw: pytest.fail("不应访问其他环境"))
    status, _, _ = await gateway.proxy_http("profile-one", "/json/list", "http://localhost", "")
    assert status == 503
