"""仅为接入官方事件日志前的历史终态任务构建静态消息快照。"""

from __future__ import annotations

from ag_ui.core import (
    AssistantMessage,
    EventType,
    FunctionCall,
    Message,
    MessagesSnapshotEvent,
    ToolCall,
    ToolMessage,
    UserMessage,
)

from genesis_api.ai.schemas import AiChatRunSnapshot


def legacy_snapshot(snapshot: AiChatRunSnapshot) -> MessagesSnapshotEvent:
    """将旧任务的公开展示记录转换为一条 AG-UI 消息快照。

    Args:
        snapshot: 缺少事件日志的终态任务快照，可附带同一会话的历史消息。

    Returns:
        供客户端一次性展示历史对话、当前回复及其工具调用的消息快照事件。
    """
    messages: list[Message] = []
    current = str(snapshot.id)
    # 会话历史可能已包含本轮回复，留到下方用任务正文和工具记录组装，避免重复展示。
    for index, item in enumerate(snapshot.history):
        if item.role == "user":
            messages.append(UserMessage(id=f"{item.run_id}:user:{index}", content=item.content))
        elif str(item.run_id) != current:
            messages.append(AssistantMessage(id=f"{item.run_id}:assistant", content=item.content))
    calls = snapshot.tool_calls
    messages.append(
        AssistantMessage(
            id=f"{current}:assistant",
            content=snapshot.content,
            metadata={"genesis": {"run_id": current}},
            tool_calls=[
                ToolCall(
                    id=str(call.id),
                    # 展示记录只保留参数摘要，协议中的 arguments 使用空 JSON 对象占位。
                    function=FunctionCall(name=call.name, arguments="{}"),
                    metadata={
                        "genesis": call.model_dump(
                            mode="json",
                            exclude={"id", "protocol_id", "name", "result_summary"},
                        )
                    },
                )
                for call in calls
            ],
        )
    )
    # ToolMessage 表示已有结果，仍标记为 running 的调用只保留上面的调用记录。
    messages.extend(
        ToolMessage(
            id=f"{current}:tool:{call.id}",
            tool_call_id=str(call.id),
            content=call.result_summary or call.label,
        )
        for call in calls
        if call.status != "running"
    )
    return MessagesSnapshotEvent(type=EventType.MESSAGES_SNAPSHOT, messages=messages)
