"""AI API：注入登录身份、创建后台任务、传递快照和确认签名业务操作。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from ag_ui.core import (
    BaseEvent,
    Event,
    EventType,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateSnapshotEvent,
)
from ag_ui.encoder import EventEncoder
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from jwt import InvalidTokenError, decode
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.orm import load_only

from genesis_api.agent.capabilities import agent_capabilities
from genesis_api.agent.contracts import AgentActionConfirmation
from genesis_api.ai.ag_ui import legacy_snapshot
from genesis_api.ai.conversations import (
    conversation_detail,
    delete_conversations,
    owned_conversation,
)
from genesis_api.ai.models import AiChatRun, AiChatRunEvent, AiChatRunStatus, AiConversation
from genesis_api.ai.runs import (
    ai_chat_run_manager,
    create_ai_chat_run,
    get_ai_chat_run_snapshot,
)
from genesis_api.ai.schemas import (
    AiChatRequest,
    AiChatRunCreated,
    AiChatRunSnapshot,
    AiChatRunState,
    AiContext,
    AiConversationDelete,
    AiConversationDeleteResult,
    AiConversationDetail,
    AiConversationRename,
    AiConversationSummary,
)
from genesis_api.api.dependencies import CurrentUserDependency, SessionDependency
from genesis_api.billing.models import BillingOperation
from genesis_api.billing.service import operation_data
from genesis_api.blog.agent.context import build_blog_agent_context
from genesis_api.core.config import Settings, get_settings
from genesis_api.database.session import SessionLocal
from genesis_api.identity.models import User, UserRole

router = APIRouter(prefix="/ai", tags=["ai"])
SettingsDependency = Annotated[Settings, Depends(get_settings)]
logger = logging.getLogger(__name__)
ConversationSurface = Literal["studio", "media"]
_event_adapter: TypeAdapter[Event] = TypeAdapter(Event)


def _check_conversation_access(user: User, surface: ConversationSurface) -> None:
    """影音历史属于当前用户，博客后台继续仅允许所有者。"""
    if surface == "studio" and user.role is not UserRole.OWNER:
        raise HTTPException(403, "博客后台 AI 仅限站点所有者使用")


@router.post("/chat/conversations", response_model=AiConversationSummary, status_code=201)
def create_conversation(
    current_user: CurrentUserDependency,
    session: SessionDependency,
    surface: ConversationSurface = "studio",
) -> AiConversationSummary:
    """在指定模块创建私有会话，复用现有生成任务。"""
    _check_conversation_access(current_user, surface)
    conversation = AiConversation(user_id=current_user.id, surface=surface)
    session.add(conversation)
    session.commit()
    session.refresh(conversation)
    return AiConversationSummary.model_validate(conversation)


@router.get("/chat/conversations", response_model=list[AiConversationSummary])
def list_conversations(
    current_user: CurrentUserDependency,
    session: SessionDependency,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=30, ge=1, le=100),
    surface: ConversationSurface = "studio",
) -> list[AiConversationSummary]:
    """分页列出当前用户在指定模块的会话。"""
    _check_conversation_access(current_user, surface)
    conversations = session.scalars(
        select(AiConversation)
        .where(
            AiConversation.user_id == current_user.id,
            AiConversation.surface == surface,
        )
        .order_by(AiConversation.updated_at.desc(), AiConversation.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return [AiConversationSummary.model_validate(item) for item in conversations]


@router.post("/chat/conversations/bulk-delete", response_model=AiConversationDeleteResult)
def bulk_delete_conversations(
    payload: AiConversationDelete,
    current_user: CurrentUserDependency,
    session: SessionDependency,
    surface: ConversationSurface = "studio",
) -> AiConversationDeleteResult:
    """只删除当前模块的私有历史，全选包括尚未加载的分页。"""
    _check_conversation_access(current_user, surface)
    return AiConversationDeleteResult(
        deleted_count=delete_conversations(session, current_user.id, payload, surface),
    )


@router.get("/chat/conversations/{conversation_id}", response_model=AiConversationDetail)
def get_conversation(
    conversation_id: UUID,
    current_user: CurrentUserDependency,
    session: SessionDependency,
    surface: ConversationSurface = "studio",
) -> AiConversationDetail:
    """读取会话正文及任务状态，以便刷新后继续订阅未完成回答。"""
    _check_conversation_access(current_user, surface)
    conversation = owned_conversation(session, current_user.id, conversation_id, surface)
    return conversation_detail(session, conversation)


@router.patch("/chat/conversations/{conversation_id}", response_model=AiConversationSummary)
def rename_conversation(
    conversation_id: UUID,
    payload: AiConversationRename,
    current_user: CurrentUserDependency,
    session: SessionDependency,
    surface: ConversationSurface = "studio",
) -> AiConversationSummary:
    """手动命名后标记来源，后台自动标题不能覆盖用户选择。"""
    _check_conversation_access(current_user, surface)
    title = payload.title.strip()
    if not title:
        raise HTTPException(422, "请输入对话标题")
    conversation = owned_conversation(session, current_user.id, conversation_id, surface)
    conversation.title = title
    conversation.title_source = "manual"
    session.commit()
    session.refresh(conversation)
    return AiConversationSummary.model_validate(conversation)


def _prepare_request(
    request: AiChatRequest,
    *,
    current_user: User,
    current_user_role: UserRole,
    session: SessionDependency,
) -> AiChatRequest:
    """覆盖客户端身份字段，为博客后台补充数据库参考上下文。

    Args:
        request: 客户端对话请求，页面数据仅是编辑参考。
        current_user: 已认证的数据库用户，作为可信身份来源。
        current_user_role: 调用方传入的当前角色，用于检查后台访问权限。
        session: 当前请求会话，用于读取博客记录。

    Returns:
        注入可信身份后的请求副本，原请求不被原地修改。

    Raises:
        HTTPException: 非所有者访问 studio 返回 403，后台模块或栏目不支持返回 422。
    """
    if request.purpose == "svg":
        if (
            request.surface != "toolbox"
            or request.conversation_id is not None
            or len(request.messages) != 1
        ):
            raise HTTPException(422, "SVG 生成必须使用工具箱的独立描述请求")
        settings = get_settings()
        request = request.model_copy(
            update={
                "provider": "mimo",
                "model": settings.text_mimo_model,
                "billing_source_id": None,
            }
        )
    else:
        request = request.model_copy(update={"billing_source_id": None})
    if request.surface == "studio" and current_user_role is not UserRole.OWNER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="博客后台 AI 仅限站点所有者使用",
        )

    if request.surface != "studio":
        # 其他页面上下文仍是客户端参考数据，不代表数据库事实或业务访问权限。
        return request.model_copy(
            update={
                "actor_id": current_user.id,
                "actor_role": current_user.role.value,
            }
        )

    context = request.context or AiContext()
    if context.module not in (None, "blog"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="当前后台模块尚未提供 Agent 能力",
        )
    agent_context = build_blog_agent_context(
        session,
        route=context.route,
        section=context.section,
        page_type=context.page_type,
        post_id=context.post_id,
        title=context.title,
        excerpt=context.excerpt,
        content_markdown=context.content_markdown,
        editor_status=context.editor_status,
    )
    # 执行回执只来自当前用户和会话的数据库记录，不接受客户端自报成功。
    agent_context["action_results"] = []
    if request.conversation_id is not None:
        agent_context["action_results"] = [
            item["execution_result"]
            for run in session.scalars(
                select(AiChatRun).where(
                    AiChatRun.user_id == current_user.id,
                    AiChatRun.conversation_id == request.conversation_id,
                    AiChatRun.proposals.is_not(None),
                )
            )
            for item in run.proposals or []
            if item.get("executed") and isinstance(item.get("execution_result"), dict)
        ]
    return request.model_copy(
        update={
            "context": context.model_copy(update=agent_context),
            "actor_id": current_user.id,
            "actor_role": current_user.role.value,
        }
    )


def _load_snapshot(
    run_id: UUID,
    user_id: UUID,
    include_history: bool = False,
) -> AiChatRunSnapshot | None:
    """为订阅轮询创建独立会话，返回当前用户的任务快照或 None。"""
    with SessionLocal() as session:
        return get_ai_chat_run_snapshot(
            session,
            run_id=run_id,
            user_id=user_id,
            include_history=include_history,
        )


def _load_stream_batch(
    run_id: UUID, user_id: UUID, after: int
) -> tuple[AiChatRunState | None, list[tuple[int, BaseEvent]]]:
    """在同一会话读取轻量状态与有界事件，省去全文读取及单独的账务查询。

    Args:
        run_id: 已由路由校验的任务标识，轮询时仍检查归属。
        user_id: 当前登录用户，不接受事件游标替代鉴权。
        after: 已重放的最后一个事件序号；首次订阅从零开始。

    Returns:
        当前状态与最多 512 条公开事件；任务不存在或无权读取时返回空。
        先查状态再查事件，避免终态已可见时漏掉同事务提交的末尾事件。
    """
    with SessionLocal() as session:
        row = session.execute(
            select(AiChatRun, BillingOperation)
            .outerjoin(BillingOperation, BillingOperation.source_id == AiChatRun.id)
            .where(AiChatRun.id == run_id, AiChatRun.user_id == user_id)
            .options(
                load_only(
                    AiChatRun.id,
                    AiChatRun.conversation_id,
                    AiChatRun.status,
                    AiChatRun.sequence,
                    AiChatRun.error,
                    AiChatRun.generation_metrics,
                    AiChatRun.proposals,
                    raiseload=True,
                ),
                load_only(
                    BillingOperation.id,
                    BillingOperation.kind,
                    BillingOperation.provider,
                    BillingOperation.model,
                    BillingOperation.mode,
                    BillingOperation.status,
                    BillingOperation.reserved,
                    BillingOperation.charged,
                    BillingOperation.cost,
                    BillingOperation.note,
                    BillingOperation.created_at,
                    raiseload=True,
                ),
            )
        ).one_or_none()
        if row is None:
            return None, []
        run, operation = row
        state = AiChatRunState(
            id=run.id,
            conversation_id=run.conversation_id,
            status=run.status,
            sequence=run.sequence,
            error=run.error,
            metrics=run.generation_metrics,
            proposals=run.proposals or [],
            billing=operation_data(operation) if operation is not None else None,
        )
        rows = session.scalars(
            select(AiChatRunEvent)
            .join(AiChatRun)
            .where(
                AiChatRun.id == run_id,
                AiChatRun.user_id == user_id,
                AiChatRunEvent.id > after,
            )
            .order_by(AiChatRunEvent.id)
            .limit(512)
        ).all()
        return state, [(row.id, _event_adapter.validate_python(row.payload)) for row in rows]


def _stream_response(run_id: UUID, user_id: UUID, request: Request) -> StreamingResponse:
    """重放已持久化的官方公开事件，连接断开不取消后台生成。

    Args:
        run_id: 已由路由检查访问权限的任务 UUID。
        user_id: 当前用户 UUID，后续轮询仍按归属过滤。
        request: HTTP 请求，用于检测客户端是否断开连接。

    Returns:
        禁用响应缓存与代理缓冲的 AG-UI SSE 响应，最终业务状态先于终态。
    """

    async def events() -> AsyncIterator[str]:
        """产出完整快照、文本及工具记录更新、终态和心跳。

        Yields:
            已编码的 SSE 事件或心跳注释，终态与断开连接后停止轮询。
        """
        encoder = EventEncoder()
        last_heartbeat = monotonic()
        cursor = 0
        started = False
        terminal: BaseEvent | None = None
        previous_state: dict[str, object] | None = None

        while True:
            snapshot, records = await asyncio.to_thread(_load_stream_batch, run_id, user_id, cursor)
            if snapshot is None:
                yield str(
                    encoder.encode(
                        RunErrorEvent(
                            type=EventType.RUN_ERROR,
                            message="AI 生成任务不存在",
                        )
                    )
                )
                return
            for event_id, event in records:
                cursor = event_id
                if event.type in (EventType.RUN_FINISHED, EventType.RUN_ERROR):
                    terminal = event
                    continue
                started = started or event.type == EventType.RUN_STARTED
                yield str(encoder.encode(event))
            if len(records) == 512:
                if await request.is_disconnected():
                    return
                continue
            finished = snapshot.status in (AiChatRunStatus.COMPLETED, AiChatRunStatus.FAILED)
            thread_id = str(snapshot.conversation_id or run_id)
            if not started and finished:
                # 仅兼容接入前没有事件日志的历史终态任务，不重建实时生命周期。
                yield str(
                    encoder.encode(
                        RunStartedEvent(
                            type=EventType.RUN_STARTED,
                            thread_id=thread_id,
                            run_id=str(run_id),
                        )
                    )
                )
                legacy = await asyncio.to_thread(_load_snapshot, run_id, user_id, True)
                if legacy is not None:
                    yield str(encoder.encode(legacy_snapshot(legacy)))
                started = True
            state: dict[str, object] = {
                "sequence": snapshot.sequence,
                "status": snapshot.status.value,
                "metrics": snapshot.metrics.model_dump(mode="json") if snapshot.metrics else None,
                "billing": snapshot.billing,
                "proposals": [item.model_dump(mode="json") for item in snapshot.proposals],
            }
            if started and state != previous_state:
                yield str(
                    encoder.encode(
                        StateSnapshotEvent(
                            type=EventType.STATE_SNAPSHOT,
                            snapshot={"genesis": state},
                        )
                    )
                )
                previous_state = state
            if finished:
                # 最终账务与展示状态先于终态发出，官方终态事件本身保持原样。
                terminal = terminal or (
                    RunErrorEvent(
                        type=EventType.RUN_ERROR,
                        message=snapshot.error or "AI 生成失败",
                    )
                    if snapshot.status == AiChatRunStatus.FAILED
                    else RunFinishedEvent(
                        type=EventType.RUN_FINISHED,
                        thread_id=thread_id,
                        run_id=str(run_id),
                    )
                )
                yield str(encoder.encode(terminal))
                return
            if await request.is_disconnected():
                # 用户主动停止使用独立取消接口，离开页面仍可稍后重新订阅。
                return

            now = monotonic()
            if now - last_heartbeat >= 10:
                yield ": keep-alive\n\n"
                last_heartbeat = now
            await asyncio.sleep(0.12)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def _start_run(
    request: AiChatRequest,
    *,
    current_user: CurrentUserDependency,
    session: SessionDependency,
    settings: Settings,
) -> AiChatRunCreated:
    """准备可信请求、提交任务记录，再启动与 HTTP 连接独立的生成。

    Args:
        request: 客户端对话消息及模型选项。
        current_user: 已认证的当前用户。
        session: 当前请求会话，用于上下文查询与任务创建。
        settings: 创建和执行任务使用的应用配置。

    Returns:
        已持久化的任务创建回执。

    Raises:
        HTTPException: 请求不符合后台权限或模块范围。
    """
    prepared_request = _prepare_request(
        request,
        current_user=current_user,
        current_user_role=current_user.role,
        session=session,
    )
    run = create_ai_chat_run(
        session,
        user_id=current_user.id,
        request=prepared_request,
        settings=settings,
    )
    # 数据库记录已提交后再启动独立任务，SSE 的生命周期不拥有生成任务。
    if run.status is AiChatRunStatus.PENDING:
        ai_chat_run_manager.start(run.id, prepared_request, settings)
    return run


@router.post(
    "/chat/runs",
    response_model=AiChatRunCreated,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_chat_run(
    request: AiChatRequest,
    current_user: CurrentUserDependency,
    session: SessionDependency,
    settings: SettingsDependency,
) -> AiChatRunCreated:
    """创建后台生成任务并返回 202 回执，客户端随后按任务 ID 订阅输出。

    Args:
        request: 已通过请求字段校验的对话输入。
        current_user: 身份依赖认证的用户。
        session: 当前请求会话。
        settings: 应用配置依赖。

    Returns:
        任务 ID 与初始状态，不等待模型生成完成。

    Raises:
        HTTPException: 博客后台权限不足或上下文模块不受支持。
    """
    return _start_run(
        request,
        current_user=current_user,
        session=session,
        settings=settings,
    )


@router.get("/chat/runs/{run_id}", response_model=AiChatRunSnapshot)
async def get_chat_run(
    run_id: UUID,
    current_user: CurrentUserDependency,
    session: SessionDependency,
) -> AiChatRunSnapshot:
    """读取当前用户的任务快照，隐藏其他用户的任务是否存在。

    Args:
        run_id: 目标任务 UUID。
        current_user: 已认证用户，作为任务归属筛选条件。
        session: 当前请求会话。

    Returns:
        完整文本、状态及修订序号。

    Raises:
        HTTPException: 任务不存在或不属于当前用户，返回 404。
    """
    snapshot = get_ai_chat_run_snapshot(session, run_id=run_id, user_id=current_user.id)
    if snapshot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="AI 生成任务不存在")
    return snapshot


@router.delete("/chat/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_chat_run(
    run_id: UUID,
    current_user: CurrentUserDependency,
    session: SessionDependency,
) -> None:
    """停止当前用户的未完成任务，已进入终态的任务不重复取消。

    Args:
        run_id: 待停止的任务 UUID。
        current_user: 已认证用户，取消前检查任务归属。
        session: 归属查询使用的会话，取消状态由管理器独立保存。

    Raises:
        HTTPException: 任务不存在或不属于当前用户，返回 404。
    """
    snapshot = get_ai_chat_run_snapshot(session, run_id=run_id, user_id=current_user.id)
    if snapshot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="AI 生成任务不存在")
    if snapshot.status in (AiChatRunStatus.PENDING, AiChatRunStatus.RUNNING):
        await ai_chat_run_manager.cancel(run_id)


@router.get("/chat/runs/{run_id}/stream")
async def stream_chat_run(
    run_id: UUID,
    request: Request,
    current_user: CurrentUserDependency,
    session: SessionDependency,
) -> StreamingResponse:
    """订阅当前用户的任务，重连先重放快照，再发送后续增量。

    Args:
        run_id: 已创建的任务 UUID。
        request: 当前连接请求，用于检测断开。
        current_user: 身份依赖认证的用户。
        session: 首次检查任务归属的数据库会话。

    Returns:
        SSE 响应，不拥有后台任务的生命周期。

    Raises:
        HTTPException: 任务不存在或不属于当前用户，返回 404。
    """
    snapshot = get_ai_chat_run_snapshot(session, run_id=run_id, user_id=current_user.id)
    if snapshot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="AI 生成任务不存在")
    return _stream_response(run_id, current_user.id, request)


@router.post("/chat/stream")
async def stream_chat(
    chat_request: AiChatRequest,
    request: Request,
    current_user: CurrentUserDependency,
    session: SessionDependency,
    settings: SettingsDependency,
) -> StreamingResponse:
    """为旧客户端创建任务并直接返回订阅响应。

    Args:
        chat_request: 客户端对话输入，身份仍由服务端覆盖。
        request: 当前 HTTP 连接，用于订阅断开检测。
        current_user: 已认证用户。
        session: 上下文查询及任务创建使用的会话。
        settings: 应用配置依赖。

    Returns:
        后台任务的 SSE 响应；新客户端应使用 runs 接口保存任务 ID。
    """
    run = _start_run(
        chat_request,
        current_user=current_user,
        session=session,
        settings=settings,
    )
    return _stream_response(run.id, current_user.id, request)


@router.post("/actions/confirm", response_model=object)
def confirm_agent_action(
    confirmation: AgentActionConfirmation,
    current_user: CurrentUserDependency,
    session: SessionDependency,
    settings: SettingsDependency,
) -> object:
    """验证签名提议后分派业务写入，仅接受令牌中的操作与载荷。

    Args:
        confirmation: 用户确认的提议令牌，不接受另外提交的可替换载荷。
        current_user: 已登录用户；博客另校验所有者角色，影音逐项校验作品归属。
        session: 业务写操作使用的数据库会话。
        settings: 提议验签所需配置，不得输出相关凭据。

    Returns:
        业务模块执行操作后返回的结果。

    Raises:
        HTTPException: 令牌无效、过期或操作结构无效返回 422，
            提议不属于当前用户返回 403；业务层的 HTTP 错误原样传播。
        ValidationError: 业务载荷不符合对应写入契约。
    """
    # 使用验签后的操作载荷，并绑定当前用户；显示文本不是执行依据。
    try:
        proposal = decode(
            confirmation.proposal_token,
            settings.agent_action_secret.get_secret_value(),
            algorithms=["HS256"],
        )
    except InvalidTokenError as exc:
        raise HTTPException(status_code=422, detail="操作提议无效或已过期") from exc
    if proposal.get("actor_id") != str(current_user.id):
        raise HTTPException(status_code=403, detail="操作提议不属于当前用户")
    module = proposal.get("module", "blog")
    if module != "media" and current_user.role != UserRole.OWNER:
        raise HTTPException(403, "博客操作仅限站点所有者执行")
    action = proposal.get("action")
    payload = proposal.get("payload")
    if not isinstance(module, str) or not isinstance(action, str):
        raise HTTPException(status_code=422, detail="操作类型无效")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="操作参数无效")
    # 仅查当前用户的结构化提议；执行记录供历史卡片恢复，避免刷新后再次确认。
    proposal_id = str(proposal.get("proposal_id"))
    stored_run = None
    for run in session.scalars(
        select(AiChatRun)
        .where(
            AiChatRun.user_id == current_user.id,
            AiChatRun.proposals.is_not(None),
        )
        .with_for_update()
    ):
        matching = next(
            (item for item in run.proposals or [] if item.get("proposal_id") == proposal_id), None
        )
        if matching is not None:
            if matching.get("executed"):
                raise HTTPException(status_code=409, detail="此操作已经执行，请刷新对话查看结果")
            stored_run = run
            break
    if module == "media" and stored_run is None:
        raise HTTPException(409, "操作提议尚未保存，请刷新对话后确认")
    try:
        result = agent_capabilities.confirm_action(
            module, action, payload, current_user=current_user, session=session, settings=settings
        )
        if stored_run is not None:
            stored_run.proposals = [
                {**item, "executed": True, "execution_result": result}
                if item.get("proposal_id") == proposal_id
                else item
                for item in stored_run.proposals or []
            ]
            session.commit()
        return result
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
