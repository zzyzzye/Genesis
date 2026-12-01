"""视频模型、持久化任务与任务范围内的短期素材读取接口。"""

from uuid import UUID

import httpx
import jwt
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy import select

from genesis_api.api.dependencies import CurrentUserDependency, SessionDependency
from genesis_api.core.config import get_settings
from genesis_api.core.uploads import media_filename, media_suffix
from genesis_api.media import catalog, service, video
from genesis_api.media.models import VideoGeneration
from genesis_api.media.video_diagnostics import refresh_diagnostic

router = APIRouter()


@router.get("/video-models")
async def video_models(user: CurrentUserDependency, refresh: bool = False) -> dict[str, object]:
    """返回上游视频目录、简介与单价，未配置时给出明确空态。"""
    settings = get_settings()
    if not settings.video_api_key:
        return {"configured": False, "references_ready": False, "models": []}
    return {
        "configured": True,
        "billing_required": user.role.value != "owner",
        "references_ready": settings.video_public_base_url.startswith("https://"),
        "models": await catalog.generation_models(settings, "video", refresh=refresh),
    }


@router.get("/projects/{project_id}/video-generations")
def video_tasks(
    project_id: UUID,
    node_id: UUID,
    user: CurrentUserDependency,
    session: SessionDependency,
) -> list[dict[str, object]]:
    """刷新或重新打开页面后恢复节点最近任务，不重新创建供应商任务。"""
    service.project_for(session, user.id, project_id)
    rows = session.scalars(
        select(VideoGeneration)
        .where(
            VideoGeneration.project_id == project_id,
            VideoGeneration.owner_id == user.id,
            VideoGeneration.node_id == node_id,
        )
        .order_by(VideoGeneration.created_at.desc(), VideoGeneration.id.desc())
        .limit(10)
    )
    return [video.task_data(row) for row in rows]


@router.get("/projects/{project_id}/video-generations/{task_id}")
def video_task(
    project_id: UUID, task_id: UUID, user: CurrentUserDependency, session: SessionDependency
) -> dict[str, object]:
    """按持久任务标识恢复视频结果，不依赖编辑面板或最近任务列表。

    Raises:
        HTTPException: 作品或任务不属于当前用户时返回 404。
    """
    service.project_for(session, user.id, project_id)
    task = session.get(VideoGeneration, task_id)
    if task is None or task.owner_id != user.id or task.project_id != project_id:
        raise HTTPException(404, "视频任务不存在")
    return video.task_data(task)


@router.post("/projects/{project_id}/video-generations/{task_id}/refresh")
async def refresh_video_task(
    project_id: UUID, task_id: UUID, user: CurrentUserDependency, session: SessionDependency
) -> dict[str, object]:
    """刷新已有任务并核对失败原因，不重提生成或重复扣费。"""
    service.project_for(session, user.id, project_id)
    task = session.scalar(
        select(VideoGeneration)
        .where(
            VideoGeneration.id == task_id,
            VideoGeneration.owner_id == user.id,
            VideoGeneration.project_id == project_id,
        )
        .with_for_update()
    )
    if task is None:
        raise HTTPException(404, "视频任务不存在")
    settings = get_settings()
    try:
        await video.refresh_task(task, session, settings)
    except (httpx.HTTPError, ValueError, HTTPException):
        session.rollback()
        return {
            **video.task_data(task),
            "diagnostic": "视频状态暂不可用，已保留上次结果，请稍后刷新。",
        }
    diagnostic = await refresh_diagnostic(task, session, settings)
    return {**video.task_data(task), "diagnostic": diagnostic}


@router.post("/projects/{project_id}/video-generations", status_code=202)
async def create_video_task(
    project_id: UUID,
    data: video.VideoSubmit,
    user: CurrentUserDependency,
    session: SessionDependency,
    background_tasks: BackgroundTasks,
) -> dict[str, object]:
    """按保存后的节点提交一次视频任务，同标识重试只返回已有记录。

    Args:
        project_id: 当前用户拥有的目标作品。
        data: 本次请求标识、目标节点和未知任务的主动核实状态。
        user: 已认证用户，任务、作品和素材均按其身份隔离。
        session: 在请求结束前持久化本地任务与参数快照的会话。
        background_tasks: 响应返回后执行一次供应商提交，不复用请求会话。

    Returns:
        已持久化的本地任务状态；创建上游任务不阻塞响应。

    Raises:
        HTTPException: 归属不符返回 404，重复任务返回 409，参数错误返回 422，
            视频服务未配置或不可用时返回 503 或 502。
    """
    task, payload = await video.admit_task(session, user, project_id, data, get_settings())
    if payload is not None:
        background_tasks.add_task(video.submit_saved_task, task.id, payload, get_settings())
    return video.task_data(task)


@router.post("/projects/{project_id}/video-generations/{task_id}/retry-download")
def retry_video_download(
    project_id: UUID,
    task_id: UUID,
    user: CurrentUserDependency,
    session: SessionDependency,
) -> dict[str, object]:
    """只重试已有任务的结果入库，不重新创建或扣费生成。"""
    service.project_for(session, user.id, project_id)
    task = session.get(VideoGeneration, task_id)
    if task is None or task.owner_id != user.id or task.project_id != project_id:
        raise HTTPException(404, "视频任务不存在")
    if task.status != "download_failed":
        raise HTTPException(409, "当前任务无需重试保存")
    task.status = "downloading"
    task.error = ""
    session.commit()
    return video.task_data(task)


@router.get("/video-references/{task_id}/{asset_id}")
def video_reference(
    task_id: UUID,
    asset_id: str,
    session: SessionDependency,
    token: str = Query(max_length=2000),
) -> FileResponse:
    """只允许任务授权的素材短期读取，不改变私有素材的登录鉴权。

    Args:
        task_id: 创建参考链接的本地任务标识。
        asset_id: 素材 UUID，可带与媒体类型一致的后缀；兼容旧无后缀链接。
        session: 再次检查任务、作品和素材归属的会话。
        token: 带有效期、受众和任务范围的签名，不写入访问日志。

    Returns:
        不缓存的原始媒体响应，保留真实媒体类型。

    Raises:
        HTTPException: 授权过期、范围不符或文件不可用时统一返回 404。
    """
    raw_id, separator, extension = asset_id.partition(".")
    try:
        asset_uuid = UUID(raw_id)
    except ValueError:
        raise HTTPException(404, "素材授权无效或已过期") from None
    try:
        claims = jwt.decode(
            token,
            get_settings().agent_action_secret.get_secret_value(),
            algorithms=["HS256"],
            audience="video-reference",
            options={"require": ["exp", "sub", "task", "aud"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(404, "素材授权无效或已过期") from exc
    task = session.get(VideoGeneration, task_id)
    if (
        task is None
        or claims["sub"] != str(asset_uuid)
        or claims["task"] != str(task_id)
        or str(asset_uuid) not in task.reference_ids
    ):
        raise HTTPException(404, "素材授权无效或已过期")
    service.project_for(session, task.owner_id, task.project_id)
    asset = service.asset_for(session, task.owner_id, asset_uuid)
    if separator and f".{extension.lower()}" != media_suffix(asset.mime_type):
        raise HTTPException(404, "素材授权无效或已过期")
    path = service.STORAGE_ROOT / str(asset_uuid)
    if not path.is_file():
        raise HTTPException(404, "素材文件不可用")
    return FileResponse(
        path,
        media_type=asset.mime_type,
        filename=media_filename(asset.name, asset.mime_type),
        content_disposition_type="inline",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )
