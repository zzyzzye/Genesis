"""后台文本任务与输出快照；模型执行状态的恢复由 LangGraph checkpoint 负责。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Protocol, cast
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from ag_ui.core import (
    BaseEvent,
    CustomEvent,
    EventType,
    MessagesSnapshotEvent,
    TextMessageContentEvent,
)
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from genesis_api.agent.contracts import AgentActionProposal
from genesis_api.agent.metrics import GenerationMetrics
from genesis_api.agent.tool_history import AgentToolCall, ToolCallHistory
from genesis_api.ai.conversations import conversation_detail, prepare_conversation_run
from genesis_api.ai.models import AiChatRun, AiChatRunEvent, AiChatRunStatus, AiConversation
from genesis_api.ai.schemas import (
    AiChatRequest,
    AiChatRunCreated,
    AiChatRunSnapshot,
    AiConversationTitle,
    AiGenerationMetrics,
)
from genesis_api.ai.service import AgentService
from genesis_api.billing import service as billing
from genesis_api.billing.models import BillingOperation, UpstreamCharge
from genesis_api.billing.transport import execution_context
from genesis_api.blog.agent.attachments import prepare_attachments
from genesis_api.core.config import Settings
from genesis_api.database.session import SessionLocal
from genesis_api.identity.models import User

logger = logging.getLogger(__name__)
SessionFactory = Callable[[], Session]


class ChatStreamer(Protocol):
    """后台管理器依赖的最小流式服务协议，便于注入实现与测试替身。"""

    def stream(
        self, request: AiChatRequest, *, thread_id: str
    ) -> AsyncGenerator[BaseEvent | AgentActionProposal, None]:
        """提供后台管理器所需的流式调用接口。

        Args:
            request: 已完成身份注入的对话请求。
            thread_id: 本次执行对应的 checkpoint 线程标识。

        Returns:
            产出官方公开事件或操作提议的异步生成器；调用方须在提前退出时关闭。
        """
        ...


ChatServiceFactory = Callable[[Settings], ChatStreamer]


def _configured_model(settings: Settings, provider: str) -> str | None:
    """读取供应商的默认模型。

    Args:
        settings: 应用配置，允许某些供应商未设置默认模型。
        provider: 已通过请求或配置字面量校验的供应商名称；此处不做合法性校验。

    Returns:
        默认模型名称或 None；末尾分支处理 claude，不是未知供应商的容错策略。
    """
    if provider == "openai":
        return settings.text_openai_model
    if provider == "grok":
        return settings.text_grok_model
    if provider == "gemini":
        return settings.text_gemini_model
    if provider == "mimo":
        return settings.text_mimo_model
    return settings.text_claude_model


def create_ai_chat_run(
    session: Session,
    *,
    user_id: UUID,
    request: AiChatRequest,
    settings: Settings,
) -> AiChatRunCreated:
    """先提交任务记录，再由调用方启动生成。

    Args:
        session: 创建记录的数据库会话，此处提交并刷新实体。
        user_id: 任务所属用户，查询快照时用于隔离访问。
        request: 已注入可信身份的请求，包含恢复所需消息与模型选项。
        settings: 未指定供应商或模型时使用的默认配置。

    Returns:
        已持久化的任务 ID 与初始状态，不负责启动后台协程。
    """
    provider = request.provider or settings.text_provider
    source_id = request.request_id or uuid4()
    existing = session.get(AiChatRun, source_id)
    if existing is not None:
        if existing.user_id != user_id:
            raise HTTPException(409, "请求标识已被使用")
        # 请求标识重放只恢复同一任务，不重复发起上游调用。
        expected = request.model_dump(mode="json", exclude={"billing_source_id"})
        old = {
            k: v for k, v in existing.request_payload.items() if k not in {"actor_id", "actor_role"}
        }
        if expected != old:
            raise HTTPException(409, "请求标识已用于不同的消息")
        request.billing_source_id = existing.id
        return AiChatRunCreated(id=existing.id, status=existing.status)
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(404, "账户不存在")
    model = request.model or _configured_model(settings, provider) or ""
    billing.admit(
        session,
        user,
        source_id=source_id,
        kind="agent",
        provider=provider,
        model=model,
        quote_id=request.quote_id,
        settings=settings,
    )
    request.billing_source_id = source_id
    # 调用方随后用此请求启动任务，持久化、执行与历史展示必须使用同一份资料。
    request.messages = prepare_attachments(session, user_id, request, settings).messages
    if request.conversation_id is not None:
        prepare_conversation_run(session, user_id, request.conversation_id, request.surface)
        if len(request.messages) != 1 or request.messages[0].role != "user":
            raise HTTPException(422, "历史会话每次只提交一条新的用户消息")
    run = AiChatRun(
        id=source_id,
        user_id=user_id,
        surface=request.surface,
        provider=provider,
        model=request.model or _configured_model(settings, provider),
        conversation_id=request.conversation_id,
        thread_id=str(uuid4()),
        request_payload=_request_payload(request),
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    return AiChatRunCreated(id=run.id, status=run.status)


def get_ai_chat_run_snapshot(
    session: Session,
    *,
    run_id: UUID,
    user_id: UUID,
    include_history: bool = False,
) -> AiChatRunSnapshot | None:
    """按用户与任务 ID 读取输出快照，不返回内部请求载荷。

    Args:
        session: 查询使用的数据库会话。
        run_id: 目标任务 UUID。
        user_id: 服务端认证的用户 UUID。
        include_history: 为旧任务的静态兼容快照读取历史；事件日志订阅不需要它。

    Returns:
        任务文本、状态与修订序号；不存在或不属于该用户时返回 None。
    """
    # 同时按任务和用户筛选，不能仅凭客户端提供的 run_id 读取其他用户输出。
    run = session.scalar(
        select(AiChatRun).where(AiChatRun.id == run_id, AiChatRun.user_id == user_id)
    )
    if run is None:
        return None
    history = []
    if include_history and run.conversation_id is not None:
        conversation = session.scalar(
            select(AiConversation).where(
                AiConversation.id == run.conversation_id,
                AiConversation.user_id == user_id,
            )
        )
        if conversation is not None:
            history = conversation_detail(session, conversation).messages
    return AiChatRunSnapshot(
        id=run.id,
        conversation_id=run.conversation_id,
        status=run.status,
        content=run.content,
        sequence=run.sequence,
        error=run.error,
        proposals=run.proposals or [],
        tool_calls=run.tool_calls or [],
        metrics=AiGenerationMetrics.model_validate(run.generation_metrics)
        if run.generation_metrics is not None
        else None,
        billing=billing.source_billing(session, run.id),
        history=history,
    )


class AiChatRunManager:
    """在服务端独立执行模型流，并将可恢复快照持久化到数据库。"""

    def __init__(
        self,
        session_factory: SessionFactory = SessionLocal,
        chat_service_factory: ChatServiceFactory | None = None,
        *,
        flush_interval: float = 0.08,
        flush_size: int = 160,
    ) -> None:
        """配置后台服务与快照批量写入策略，不在构造时启动任务。

        Args:
            session_factory: 每次持久化使用的独立数据库会话工厂。
            chat_service_factory: 流式服务工厂；None 时构建 AgentService。
            flush_interval: 待写文本达到该时间间隔时提交，单位为秒。
            flush_size: 待写文本达到该字符数时提交，不是模型 token 数。
        """
        self._session_factory = session_factory
        self._chat_service_factory = chat_service_factory or (
            lambda settings: AgentService(settings)
        )
        self._flush_interval = flush_interval
        self._flush_size = flush_size
        self._tasks: dict[UUID, asyncio.Task[None]] = {}
        self._title_tasks: dict[UUID, asyncio.Task[None]] = {}
        self._semaphore: asyncio.Semaphore | None = None
        self._max_concurrent_runs: int | None = None

    def start(self, run_id: UUID, request: AiChatRequest, settings: Settings) -> None:
        """在当前进程启动任务，同一任务的重复调用直接返回。

        Args:
            run_id: 调用方已经持久化的任务 ID，也作为实际执行的线程标识。
            request: 已准备好的消息、身份和恢复标记。
            settings: 服务配置，其中并发上限用于构建执行信号量。
        """
        if run_id in self._tasks:
            return
        if (
            self._semaphore is None
            or self._max_concurrent_runs != settings.agent_max_concurrent_runs
        ):
            self._semaphore = asyncio.Semaphore(settings.agent_max_concurrent_runs)
            self._max_concurrent_runs = settings.agent_max_concurrent_runs
        task = asyncio.create_task(
            self._generate(run_id, request, settings),
            name=f"ai-chat-run-{run_id}",
        )
        self._tasks[run_id] = task
        # 保留任务引用直至结束；记录持久化在数据库，内存只保存当前进程的执行句柄。
        task.add_done_callback(lambda _: self._tasks.pop(run_id, None))
        if request.conversation_id is not None:
            self._start_title(request, settings)

    async def shutdown(self) -> None:
        """取消并等待后台任务退出，保留未完成状态供下次启动恢复。"""
        tasks = [*self._tasks.values(), *self._title_tasks.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def cancel(self, run_id: UUID) -> None:
        """停止用户主动取消的任务，并标记为终态以阻止重启恢复。

        Args:
            run_id: 已由 API 检查归属的任务 ID；此方法不重复做权限查询。
        """
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(self._cancel_sync, run_id)

    def _cancel_sync(self, run_id: UUID) -> None:
        """在独立会话中将未完成任务标记为失败，保留已生成内容。"""
        with self._session_factory() as session:
            run = session.scalar(select(AiChatRun).where(AiChatRun.id == run_id).with_for_update())
            if run is None or run.status not in (
                AiChatRunStatus.PENDING,
                AiChatRunStatus.RUNNING,
            ):
                return
            run.status = AiChatRunStatus.FAILED
            run.error = "生成已由用户停止。"
            run.tool_calls = _interrupt_tool_calls(run.tool_calls)
            run.completed_at = datetime.now(UTC)
            billing.finish_operation(session, run_id)
            session.commit()

    async def recover_interrupted_runs(self, settings: Settings) -> None:
        """恢复未完成任务，应在应用初始化 checkpoint 后调用。

        Args:
            settings: 重启后的应用配置，用于重新构建流式服务。
        """
        recovered = await asyncio.to_thread(self._recover_interrupted_runs_sync)
        for run_id, request in recovered:
            self.start(run_id, request, settings)
        for request in await asyncio.to_thread(self._pending_titles_sync):
            self._start_title(request, settings)

    async def _generate(
        self,
        run_id: UUID,
        request: AiChatRequest,
        settings: Settings,
    ) -> None:
        """受并发上限约束执行模型流，并按批次保存结果。

        Args:
            run_id: 已持久化的任务 ID。
            request: 本次执行的可信请求，恢复任务含 checkpoint 恢复标记。
            settings: 流式服务使用的应用配置。

        Raises:
            RuntimeError: 管理器尚未初始化执行信号量。
            CancelledError: 服务关闭或用户停止时取消执行；取消本身不写失败终态。
                用户主动停止的终态由 cancel 单独保存，其他生成异常记录为失败。
        """
        semaphore = self._semaphore
        if semaphore is None:
            raise RuntimeError("AI 运行管理器尚未初始化")
        async with semaphore:
            # 状态在获得执行名额后才改为 running，排队期间仍保持 pending。
            await self._persist(run_id, status=AiChatRunStatus.RUNNING)
            pending = ""
            pending_events: list[BaseEvent] = []
            question_content = ""
            last_flush = asyncio.get_running_loop().time()
            metrics = GenerationMetrics()
            try:
                streamer = self._chat_service_factory(settings)
                history = getattr(streamer, "tool_history", None)
                if isinstance(history, ToolCallHistory):
                    if request.resume_from_checkpoint:
                        await asyncio.to_thread(self._restore_tool_history_sync, run_id, history)

                    async def save_tool_call(call: AgentToolCall) -> None:
                        """接收原生回调的安全投影，不接触原始工具载荷。"""
                        await asyncio.to_thread(self._persist_tool_call_sync, run_id, call)

                    history.on_change = save_tool_call
                service_metrics = getattr(streamer, "metrics", None)
                if isinstance(service_metrics, GenerationMetrics):
                    metrics = service_metrics
                token_stream = streamer.stream(
                    request, thread_id=str(request.conversation_id or run_id)
                )
                # 必须在创建流的任务中逐层关闭，避免 GC 在另一个 Context 中清理绑定。
                async with aclosing(token_stream):
                    async for token in token_stream:
                        if isinstance(token, AgentActionProposal):
                            await asyncio.to_thread(self._persist_proposal_sync, run_id, token)
                            continue
                        pending_events.append(token)
                        if token.type == EventType.RUN_FINISHED:
                            # 图完成不等于账务收尾完成，终态与最终任务状态原子提交。
                            continue
                        if isinstance(token, TextMessageContentEvent):
                            pending += token.delta
                        elif isinstance(token, MessagesSnapshotEvent):
                            # 快照可能含前几轮对话。本轮正文已包含此前的文本增量，须整段替换；
                            # 澄清问题来自独立事件，重建正文时要单独补回。
                            content = (
                                "".join(
                                    message.content or ""
                                    for message in token.messages
                                    if message.role == "assistant"
                                    and (message.metadata or {})
                                    .get(
                                        "genesis",
                                        {},
                                    )
                                    .get("run_id")
                                    == str(run_id)
                                )
                                + question_content
                            )
                            await self._persist(
                                run_id,
                                replace_content=content,
                                events=pending_events,
                                metrics=metrics.snapshot(),
                            )
                            pending, pending_events = "", []
                            continue
                        elif isinstance(token, CustomEvent) and token.name == "genesis.question":
                            question_content = str(token.value["content"])
                            pending += question_content
                        elif token.type == EventType.RUN_ERROR:
                            raise RuntimeError("AI 生成失败，请稍后重试。")
                        # 按长度或间隔批量写入快照，避免每个文本片段都产生数据库提交。
                        now = asyncio.get_running_loop().time()
                        if (
                            len(pending) >= self._flush_size
                            or len(pending_events) >= 64
                            or now - last_flush >= self._flush_interval
                            or token.type == EventType.RUN_STARTED
                        ):
                            await self._persist(
                                run_id,
                                append_content=pending,
                                metrics=metrics.snapshot(),
                                events=pending_events,
                            )
                            pending = ""
                            pending_events = []
                            last_flush = now
                await self._persist(
                    run_id,
                    append_content=pending,
                    status=AiChatRunStatus.COMPLETED,
                    metrics=metrics.snapshot(),
                    events=pending_events,
                )
                if request.conversation_id is not None:
                    self._start_title(request, settings)
            except asyncio.CancelledError:
                # 保留已到达的正文与统计；用户取消后的终态仍由 cancel 保存。
                await self._persist(
                    run_id,
                    append_content=pending,
                    metrics=metrics.snapshot(),
                    events=pending_events,
                )
                raise
            except RuntimeError as exc:
                await self._persist(
                    run_id,
                    append_content=pending,
                    status=AiChatRunStatus.FAILED,
                    error=str(exc),
                    metrics=metrics.snapshot(),
                    events=pending_events,
                )
            except Exception as exc:
                logger.exception("AI 后台生成任务失败：run_id=%s", run_id)
                error = "AI 生成失败，请稍后重试。"
                if "PermissionDenied" in type(exc).__name__ or "blocked" in str(exc).lower():
                    error = "模型服务拒绝了请求，请检查当前模型的 API Key、模型名称和服务商配置。"
                await self._persist(
                    run_id,
                    append_content=pending,
                    status=AiChatRunStatus.FAILED,
                    error=error,
                    metrics=metrics.snapshot(),
                    events=pending_events,
                )

    def _restore_tool_history_sync(self, run_id: UUID, history: ToolCallHistory) -> None:
        """复用已保存的协议 ID 与安全摘要，使 checkpoint 恢复后的工具状态完整。"""
        with self._session_factory() as session:
            run = session.get(AiChatRun, run_id)
            if run is not None:
                history.restore(
                    [AgentToolCall.model_validate(item) for item in run.tool_calls or []]
                )

    def _persist_tool_call_sync(self, run_id: UUID, call: AgentToolCall) -> None:
        """按回调 ID 更新单项快照，行锁避免并行工具覆盖彼此的记录。"""
        with self._session_factory() as session:
            run = session.scalar(select(AiChatRun).where(AiChatRun.id == run_id).with_for_update())
            if run is None:
                return
            item = call.model_dump(mode="json")
            if (
                run.status in (AiChatRunStatus.COMPLETED, AiChatRunStatus.FAILED)
                and item["status"] == "running"
            ):
                item.update(status="interrupted", result_summary="调用已中断")
            calls = run.tool_calls or []
            if any(entry.get("id") == item["id"] for entry in calls):
                run.tool_calls = [
                    item if entry.get("id") == item["id"] else entry for entry in calls
                ]
            else:
                run.tool_calls = [*calls, item]
            # 并行回调的数据库提交顺序可能不同，展示顺序以真实开始时间为准。
            run.tool_calls = sorted(
                run.tool_calls,
                key=lambda entry: (str(entry.get("started_at", "")), str(entry.get("id", ""))),
            )
            run.sequence += 1
            session.commit()

    def _persist_proposal_sync(self, run_id: UUID, proposal: AgentActionProposal) -> None:
        """保存可信工具提议并递增修订号，恢复重放时按提议 ID 去重。"""
        with self._session_factory() as session:
            run = session.scalar(select(AiChatRun).where(AiChatRun.id == run_id).with_for_update())
            if run is None:
                return
            proposals = run.proposals or []
            if any(item.get("proposal_id") == str(proposal.proposal_id) for item in proposals):
                return
            run.proposals = [*proposals, proposal.model_dump(mode="json")]
            run.sequence += 1
            session.commit()

    async def _persist(
        self,
        run_id: UUID,
        *,
        append_content: str = "",
        status: AiChatRunStatus | None = None,
        error: str | None = None,
        metrics: AiGenerationMetrics | None = None,
        events: list[BaseEvent] | None = None,
        replace_content: str | None = None,
    ) -> None:
        """将快照写入交给工作线程，避免同步数据库提交阻塞事件循环。

        Args:
            run_id: 待更新任务 ID。
            append_content: 追加文本；空值不递增内容序号。
            status: 新状态；None 表示保留现有状态。
            error: 要保存的错误文本；None 表示不修改错误字段。
        """
        await asyncio.to_thread(
            self._persist_sync,
            run_id,
            append_content,
            status,
            error,
            metrics,
            events,
            replace_content,
        )

    def _start_title(self, request: AiChatRequest, settings: Settings) -> None:
        """独立生成标题，避免占用正文并发名额；同会话只启动一次。"""
        conversation_id = request.conversation_id
        if conversation_id is None or conversation_id in self._title_tasks:
            return
        task = asyncio.create_task(self._generate_title(request, settings))
        self._title_tasks[conversation_id] = task
        task.add_done_callback(lambda _: self._title_tasks.pop(conversation_id, None))

    def _pending_titles_sync(self) -> list[AiChatRequest]:
        """修正旧的无效自动标题，再恢复待命名会话；不改变正文或用户改名。"""
        requests: dict[UUID, AiChatRequest] = {}
        with self._session_factory() as session:
            for conversation in session.scalars(
                select(AiConversation).where(
                    AiConversation.title_source == "model",
                )
            ):
                try:
                    AiConversationTitle(title=conversation.title)
                except ValidationError:
                    first_run = session.scalar(
                        select(AiChatRun)
                        .where(
                            AiChatRun.conversation_id == conversation.id,
                        )
                        .order_by(AiChatRun.created_at, AiChatRun.id)
                        .limit(1)
                    )
                    if first_run is None:
                        continue
                    try:
                        first_request = _request_from_payload(first_run.request_payload)
                    except ValidationError:
                        # 旧请求无法按当前协议恢复时，保留记录，不让标题修复阻止服务启动。
                        continue
                    first = first_request.messages[0]
                    topic = first.content.strip() or "、".join(
                        item.name for item in first.attachments
                    )
                    # 条件更新避免修复过程覆盖用户刚刚手动指定的标题。
                    session.execute(
                        update(AiConversation)
                        .where(
                            AiConversation.id == conversation.id,
                            AiConversation.title_source == "model",
                            AiConversation.title == conversation.title,
                        )
                        .values(
                            title=topic.replace("\n", " ")[:32] or "新对话",
                            title_source="fallback",
                        )
                    )
            session.commit()
            runs = session.scalars(
                select(AiChatRun)
                .join(
                    AiConversation,
                    AiChatRun.conversation_id == AiConversation.id,
                )
                .where(
                    AiConversation.title_source == "pending",
                    AiChatRun.status.in_([AiChatRunStatus.COMPLETED, AiChatRunStatus.FAILED]),
                )
                .order_by(AiChatRun.created_at, AiChatRun.id)
            )
            for run in runs:
                if run.conversation_id is not None and run.conversation_id not in requests:
                    requests[run.conversation_id] = _request_from_payload(run.request_payload)
        return list(requests.values())

    async def _generate_title(self, request: AiChatRequest, settings: Settings) -> None:
        """根据首条消息生成标题，失败不影响正文，条件更新防止覆盖用户改名。"""
        conversation_id = request.conversation_id
        with self._session_factory() as session:
            conversation = session.get(AiConversation, conversation_id)
            if conversation is None or conversation.title_source != "pending":
                return
        first = request.messages[0]
        topic = first.content.strip() or "、".join(item.name for item in first.attachments)
        fallback = topic.replace("\n", " ")[:32] or "新对话"
        source = "fallback"
        title = fallback
        title_source_id = uuid5(NAMESPACE_URL, f"genesis-title:{conversation_id}")
        try:
            with self._session_factory() as session:
                if (
                    session.scalar(
                        select(BillingOperation.id).where(
                            BillingOperation.source_id == title_source_id
                        )
                    )
                    is not None
                ):
                    raise RuntimeError("标题调用已提交，使用已有摘要避免重复请求")
                user = session.get(User, conversation.user_id)
                if user is None:
                    raise RuntimeError("标题所属账户不存在")
                provider = request.provider or settings.text_provider
                row = billing.create_quote(
                    session,
                    user,
                    kind="agent",
                    provider=provider,
                    model=request.model or _configured_model(settings, provider) or "",
                    settings=settings,
                    funded_by_platform=True,
                )
                row.source_id, row.status = title_source_id, "running"
                session.commit()
            with execution_context(title_source_id, settings, self._session_factory):
                title = AiConversationTitle(
                    title=await asyncio.wait_for(
                        AgentService(settings).generate_title(request),
                        timeout=60,
                    )
                ).title
            source = "model"
        except asyncio.CancelledError:
            with self._session_factory() as session:
                billing.finish_operation(session, title_source_id)
                session.commit()
            raise
        except Exception:
            # 不记录模型异常正文，避免上游响应携带敏感信息。
            logger.warning("会话标题生成失败，使用首句摘要：conversation_id=%s", conversation_id)
        with self._session_factory() as session:
            billing.finish_operation(session, title_source_id)
            session.execute(
                update(AiConversation)
                .where(
                    AiConversation.id == conversation_id,
                    AiConversation.title_source == "pending",
                )
                .values(title=title, title_source=source)
            )
            session.commit()

    def _persist_sync(
        self,
        run_id: UUID,
        append_content: str,
        status: AiChatRunStatus | None,
        error: str | None,
        metrics: AiGenerationMetrics | None = None,
        events: list[BaseEvent] | None = None,
        replace_content: str | None = None,
    ) -> None:
        """在独立事务中追加文本并更新状态，任务已不存在时直接返回。

        Args:
            run_id: 待更新任务 ID。
            append_content: 追加文本，非空时内容修订序号增加一次。
            status: 可选新状态；进入完成或失败状态时记录结束时间。
            error: 可选错误文本；None 不清除已有错误。
        """
        with self._session_factory() as session:
            run = session.scalar(select(AiChatRun).where(AiChatRun.id == run_id).with_for_update())
            if run is None:
                return
            session.add_all(
                [
                    AiChatRunEvent(
                        run_id=run_id,
                        payload=event.model_dump(
                            mode="json",
                            by_alias=True,
                            exclude_none=True,
                        ),
                    )
                    for event in events or []
                    if event.type != EventType.RUN_FINISHED or status == AiChatRunStatus.COMPLETED
                ]
            )
            if replace_content is not None:
                run.content = replace_content
                run.sequence += 1
            if append_content:
                run.content += append_content
                # 序号随内容提交递增；SSE 仍单独检查状态，终态可没有新增文本。
                run.sequence += 1
            if status is not None:
                run.status = status
                if status in (AiChatRunStatus.COMPLETED, AiChatRunStatus.FAILED):
                    run.completed_at = datetime.now(UTC)
                    run.tool_calls = _interrupt_tool_calls(run.tool_calls)
                    billing.finish_operation(session, run_id)
            if error is not None:
                run.error = error
            if metrics is not None:
                run.generation_metrics = metrics.model_dump(mode="json")
            session.commit()

    def _recover_interrupted_runs_sync(self) -> list[tuple[UUID, AiChatRequest]]:
        """准备未完成任务的恢复请求，并重置可重放的展示快照。

        请求无法还原的旧任务会标记为失败；有效任务清空文本并增加序号，
        后续由 LangGraph checkpoint 恢复执行，不继续拼接旧文本快照。

        Returns:
            任务 ID 与附带恢复标记的请求列表，数据库修改已提交。
        """
        recovered: list[tuple[UUID, AiChatRequest]] = []
        with self._session_factory() as session:
            runs = session.scalars(
                select(AiChatRun).where(
                    AiChatRun.status.in_([AiChatRunStatus.PENDING, AiChatRunStatus.RUNNING])
                )
            )
            for run in runs:
                run.tool_calls = _interrupt_tool_calls(run.tool_calls)
                operation = session.scalar(
                    select(BillingOperation).where(BillingOperation.source_id == run.id)
                )
                if operation is not None and operation.mode != "free":
                    unresolved = session.scalar(
                        select(UpstreamCharge.id)
                        .where(
                            UpstreamCharge.operation_id == operation.id,
                            UpstreamCharge.status != "settled",
                        )
                        .limit(1)
                    )
                    if unresolved is not None:
                        run.status = AiChatRunStatus.FAILED
                        run.error = "上次模型请求状态待核对，未自动重放。请稍后查看账单。"
                        run.completed_at = datetime.now(UTC)
                        billing.finish_operation(session, run.id)
                        continue
                try:
                    request = _request_from_payload(run.request_payload)
                except ValueError:
                    run.status = AiChatRunStatus.FAILED
                    run.error = "任务缺少可恢复的请求数据，请重新发起。"
                    run.completed_at = datetime.now(UTC)
                    continue
                run.status = AiChatRunStatus.PENDING
                # 清空展示文本并递增序号，恢复时由图重新输出，不把旧快照重复拼接。
                run.content = ""
                session.execute(delete(AiChatRunEvent).where(AiChatRunEvent.run_id == run.id))
                run.sequence += 1
                run.error = None
                run.completed_at = None
                run.generation_metrics = None
                recovered.append(
                    (
                        run.id,
                        request.model_copy(
                            update={"resume_from_checkpoint": True, "billing_source_id": run.id}
                        ),
                    )
                )
            session.commit()
        return recovered


def _interrupt_tool_calls(
    calls: list[dict[str, object]] | None,
) -> list[dict[str, object]] | None:
    """保留已结束调用，只将未收到结束回调的记录标为中断，不伪造耗时。"""
    if calls is None:
        return None
    return [
        {**call, "status": "interrupted", "result_summary": "调用已中断"}
        if call.get("status") == "running"
        else call
        for call in calls
    ]


def _request_payload(request: AiChatRequest) -> dict[str, object]:
    """序列化恢复请求，并显式补入普通序列化排除的身份字段。

    Args:
        request: 已由 API 准备的请求，不包含需要持久化的上游 API Key。

    Returns:
        JSON 兼容的请求字典，保留消息、模型选项与可信调用身份。
    """
    payload = request.model_dump(mode="json")
    payload["actor_id"] = str(request.actor_id) if request.actor_id else None
    payload["actor_role"] = request.actor_role
    return cast(dict[str, object], payload)


def _request_from_payload(payload: dict[str, object]) -> AiChatRequest:
    """从数据库载荷还原恢复请求，继续使用 Pydantic 校验契约。

    Args:
        payload: 服务端此前持久化的请求，不是客户端重新提交的身份声明。

    Returns:
        校验通过的对话请求，恢复标记由任务管理器另行设置。

    Raises:
        ValueError: 载荷为空或不符合请求契约，包含 Pydantic ValidationError。
    """
    if not payload:
        raise ValueError("请求载荷不能为空")
    return AiChatRequest.model_validate(payload)


ai_chat_run_manager = AiChatRunManager()
