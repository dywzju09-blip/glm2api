"""查询智谱 CodingPlan 官方用量/额度（/api/monitor/usage/*）。"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlencode


def _monitor_base(base_url: str) -> str:
    """从账号的 base_url 提取平台根地址（scheme + host）。"""
    base = (base_url or "").strip() or "https://open.bigmodel.cn"
    if "://" not in base:
        base = "https://" + base
    return base.split("/")[0] + "//" + base.split("/")[2] if len(base.split("/")) > 2 else base


def _get_json(url: str, api_key: str, timeout: int = 15) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={
        "Authorization": api_key,
        "Accept-Language": "zh-CN,zh",
        "Content-Type": "application/json",
    })
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _window_label(item: dict[str, Any]) -> str:
    unit, number = item.get("unit"), item.get("number")
    if unit == 3 and number == 5:
        return "5h"
    if unit == 6:
        return "月" if number == 1 else f"{number}月"
    if unit == 2:
        return f"{number}天"
    return f"{number}周期"


def fetch_plan_quota(api_key: str, base_url: str = "") -> dict[str, Any]:
    """拉取 CodingPlan 额度。成功返回 {level, windows[], updated_at}；失败抛异常。

    注意：该接口故障时会返回 HTTP 200 但业务失败（success=false / 空 windows），
    此时必须抛异常而非返回空数据——调用方据此保留最后一次有效数据。
    """
    base = _monitor_base(base_url)
    data = _get_json(f"{base}/api/monitor/usage/quota/limit", api_key)
    if data.get("success") is False or (data.get("code") not in (None, 200) and not data.get("data")):
        raise RuntimeError(f"智谱额度接口业务失败: {data.get('msg') or data.get('code')}")
    payload = data.get("data") or {}
    windows = []
    for item in payload.get("limits", []):
        if not isinstance(item, dict):
            continue
        reset_ms = item.get("nextResetTime")
        windows.append({
            "label": _window_label(item),
            "used": int(item.get("currentValue") or 0),
            "total": int(item.get("usage") or 0),
            "remaining": int(item.get("remaining") or 0),
            "percent": float(item.get("percentage") or 0),
            "reset_at": round(reset_ms / 1000, 0) if reset_ms else None,
        })
    if not windows:
        raise RuntimeError("智谱额度接口返回空数据（可能故障中）")
    windows.sort(key=lambda w: 0 if w["label"] == "5h" else 1)
    return {"level": payload.get("level") or "", "windows": windows, "updated_at": time.time()}


def classify_quota(data: dict[str, Any]) -> tuple[str, str]:
    """把 fetch_plan_quota 的成功结果分类为 (state, note)。

    state: "ok" | "exhausted"；note 为耗尽说明（哪些窗口耗尽、何时重置），正常时为空。
    耗尽口径与调度器 AccountPool.quota_exhausted 一致：
    remaining<=0 或 percent>=100 视为该窗口已耗尽。
    """
    exhausted = [w for w in data.get("windows", [])
                 if ((w.get("remaining") is not None and w["remaining"] <= 0)
                     or (w.get("percent") or 0) >= 100)]
    if not exhausted:
        return "ok", ""
    import datetime as _dt
    parts = []
    for w in exhausted:
        reset_at = w.get("reset_at")
        when = ""
        if reset_at:
            try:
                when = f"，{_dt.datetime.fromtimestamp(reset_at).strftime('%m-%d %H:%M')} 重置"
            except (ValueError, OSError, OverflowError):
                pass
        parts.append(f"{w.get('label')} 窗口已耗尽{when}")
    return "exhausted", "；".join(parts)


def classify_quota_error(exc: Exception) -> tuple[str, str]:
    """把 fetch_plan_quota 的失败分类为 (state, note)。

    state: "no_plan"（账号侧不可用：Key 无权限/无套餐/欠费 → 置灰并退出调度）
           "error"  （接口侧异常：网络/超时/接口故障 → 不置灰，保留最后有效数据）
    """
    import urllib.error as _urlerror
    if isinstance(exc, _urlerror.HTTPError) and exc.code in (401, 403):
        return "no_plan", f"API Key 无效或无权限（HTTP {exc.code}）"
    message = str(exc)
    if "业务失败" in message:
        # 接口明确拒绝：无套餐 / 欠费 / 未开通 CodingPlan
        return "no_plan", message[:120]
    # 网络错误、超时、"返回空数据（可能故障中）"等接口侧问题：不归罪账号
    return "error", message[:120]


def fetch_model_usage(api_key: str, base_url: str = "", hours: int = 24) -> dict[str, Any] | None:
    """拉取近 N 小时逐小时用量（best-effort，失败返回 None）。"""
    from datetime import datetime, timedelta
    try:
        base = _monitor_base(base_url)
        now = datetime.now()
        params = urlencode({
            "startTime": (now - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S"),
            "endTime": now.strftime("%Y-%m-%d %H:%M:%S"),
        })
        data = _get_json(f"{base}/api/monitor/usage/model-usage?{params}", api_key)
        return data.get("data") or None
    except Exception:  # noqa: BLE001
        return None
