"""视频错误摘要与按网关请求 ID 精确核对的上游日志，不保存账号日志。"""

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from genesis_api.billing.models import BillingOperation, UpstreamCharge
from genesis_api.billing.pricing import YyapiPricingService
from genesis_api.billing.service import aware, channel_id, is_yyapi
from genesis_api.core.config import Settings
from genesis_api.media.models import VideoGeneration


def error_summary(value: object, *, secrets: tuple[str, ...] = ()) -> str:
    """只提取错误消息字段，隐藏认证、链接和常见个人标识，限制展示长度。"""
    for _ in range(6):
        if isinstance(value, dict):
            value = next((value[k] for k in ("detail", "error", "message") if value.get(k)), "")
        elif isinstance(value, str):
            raw = value.strip()
            # 控制台错误日志在 JSON 前附带 status_code；不展示其余日志字段。
            if raw.startswith("status_code="):
                raw = raw.partition(",")[2].strip()
            try:
                decoded = json.loads(raw)
            except (ValueError, TypeError):
                value = raw
                break
            if isinstance(decoded, (dict, str)) and decoded != value:
                value = decoded
            else:
                value = raw
                break
        else:
            return ""
    if not isinstance(value, str) or not value or len(value) > 8000 or "<" in value:
        return ""
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[已隐藏]")
    value = re.sub(r"https?://[^\s\"'<>]+", "[链接已隐藏]", value)
    value = re.sub(r"(?i)bearer\s+\S+", "Bearer [已隐藏]", value)
    value = re.sub(
        r"(?i)(api[_-]?key|token|authorization|password|secret|username|user_id|ip)"
        r"[\s\"']*[:=][\s\"']*[^\s,;\"'}]+",
        r"\1=[已隐藏]",
        value,
    )
    value = re.sub(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}|\b(?:\d{1,3}\.){3}\d{1,3}\b", "[已隐藏]", value)
    value = re.sub(r"\b(?:sk-[\w-]+|[\w-]{32,})\b", "[已隐藏]", value)
    return " ".join(value.split())[:500]


def response_error(response: httpx.Response, settings: Settings) -> str:
    """解析结构化响应，不把 HTML 网关页或原始请求内容传到画布。"""
    try:
        payload = response.json()
    except ValueError:
        return ""
    secrets = tuple(
        secret.get_secret_value()
        for secret in (settings.video_api_key, settings.yyapi_access_token)
        if secret
    )
    return error_summary(payload, secrets=secrets) if isinstance(payload, dict) else ""


async def refresh_diagnostic(task: VideoGeneration, session: Session, settings: Settings) -> str:
    """只为本地失败或未知任务查询日志；消费记录不能证明视频已完成。

    Args:
        task: 调用方已验证归属的任务，不修改已完成或正在运行的任务。
        session: 用于精确查找本任务的计费请求 ID，并保存错误摘要。
        settings: 复用现有控制台认证；未配置时使用当前视频令牌日志。

    Returns:
        可直接展示的核对结果；日志缺失、延迟或不可用均保留原任务状态。
    """
    if task.status not in ("failed", "unknown"):
        return ""
    if not is_yyapi(settings.video_api_base_url):
        return "当前视频渠道不支持 YYAPI 日志核对，已保留任务状态。"
    if not settings.video_api_key:
        return "视频渠道尚未配置，无法确认日志归属，已保留任务状态。"
    charge = session.scalar(
        select(UpstreamCharge)
        .join(BillingOperation, BillingOperation.id == UpstreamCharge.operation_id)
        .where(
            BillingOperation.source_id == task.id,
            BillingOperation.user_id == task.owner_id,
            UpstreamCharge.channel == channel_id(settings, "video", "video"),
            UpstreamCharge.request_id.is_not(None),
        )
        .order_by(UpstreamCharge.created_at.desc())
    )
    if charge is None:
        return "未保存可关联的上游请求 ID，无法精确核对日志，已保留任务状态。"
    secrets = tuple(
        secret.get_secret_value()
        for secret in (settings.video_api_key, settings.yyapi_access_token)
        if secret
    )
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
            if settings.yyapi_access_token:
                base, auth, _ = YyapiPricingService.control_request(
                    settings, settings.yyapi_access_token.get_secret_value()
                )
                start = int((aware(charge.created_at) - timedelta(minutes=5)).timestamp())
                end = int(
                    min(datetime.now(UTC), aware(charge.created_at) + timedelta(days=1)).timestamp()
                )
                # 服务端可能忽略 request_id 筛选，所以每页仍须精确匹配；限制扫描量。
                for page in range(1, 6):
                    response = await client.get(
                        base + "/api/log/self",
                        headers=auth,
                        params={
                            "p": page,
                            "page_size": 100,
                            "start_timestamp": start,
                            "end_timestamp": end,
                            "request_id": charge.request_id,
                        },
                    )
                    response.raise_for_status()
                    payload = response.json()
                    if payload.get("success") is not True or not isinstance(
                        payload.get("data"), dict
                    ):
                        raise ValueError("日志响应无效")
                    data = payload["data"]
                    rows = data.get("items")
                    if not isinstance(rows, list):
                        raise ValueError("日志列表无效")
                    result = _match_log(task, charge.request_id, rows, secrets)
                    if result:
                        session.commit()
                        return result
                    if len(rows) < 100 or (
                        isinstance(data.get("total"), int) and page * 100 >= data["total"]
                    ):
                        break
            elif settings.video_api_key:
                parsed = urlsplit(settings.video_api_base_url)
                response = await client.get(
                    f"{parsed.scheme}://{parsed.netloc}/api/log/token",
                    headers={
                        "Authorization": f"Bearer {settings.video_api_key.get_secret_value()}"
                    },
                )
                response.raise_for_status()
                payload = response.json()
                if payload.get("success") is not True or not isinstance(payload.get("data"), list):
                    raise ValueError("日志响应无效")
                result = _match_log(task, charge.request_id, payload["data"], secrets)
                if result:
                    session.commit()
                    return result
            else:
                return "日志查询尚未配置，已保留任务状态。"
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return "上游日志暂不可用，已保留任务状态，请稍后刷新。"
    return "暂未查到匹配的上游日志，可能尚未同步；这不代表生成成功或未扣费。"


def _match_log(
    task: VideoGeneration, request_id: str | None, rows: list[Any], secrets: tuple[str, ...]
) -> str:
    """消费日志只作提示，只有精确命中的错误日志更新错误原因。"""
    matches = [row for row in rows if isinstance(row, dict) and row.get("request_id") == request_id]
    for row in matches:
        if row.get("type") == 5:
            summary = error_summary(row.get("content"), secrets=secrets)
            if summary:
                task.error = summary
            # 未获公开任务标识且已确认创建失败时，可从未知状态收敛为失败。
            if not task.upstream_id:
                task.status = "failed"
            return "已匹配上游错误日志。" if summary else "上游记录了错误，但未提供可展示的原因。"
    if any(row.get("type") == 2 for row in matches):
        return "已匹配上游消费记录，但这不能证明视频已完成；当前生成状态保持不变。"
    return ""
