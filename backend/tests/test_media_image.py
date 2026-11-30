"""隔离数据库与上游传输，验证图片生成、编辑、恢复和私有素材入库。"""

import asyncio
import base64
import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event, get_ident
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from genesis_api.agent.context import agent_invocation_context
from genesis_api.api.dependencies import get_current_user
from genesis_api.api.routes import media_image
from genesis_api.api.routes.media import router
from genesis_api.billing.models import BillingOperation, UpstreamCharge
from genesis_api.core.config import Settings
from genesis_api.database.base import Base
from genesis_api.database.session import get_session
from genesis_api.identity.models import User, UserRole
from genesis_api.llm.catalog import model_catalog
from genesis_api.media import gemini_image, image, service
from genesis_api.media.agent import tools as media_tools
from genesis_api.media.models import ImageGeneration, MediaAsset, MediaProject, ProjectAsset

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jbcQAAAAASUVORK5CYII="
)


@dataclass
class ImageFixture:
    """只持有合成测试身份、请求记录及可切换的供应商响应。"""

    client: httpx.AsyncClient
    session: Session
    settings: Settings
    app: FastAPI
    project_id: str = ""
    node_id: str = ""
    requests: list[httpx.Request] = field(default_factory=list)
    models: list[str] = field(default_factory=lambda: ["gpt-image-2", "new-image-model"])
    status: int = 200
    timeout: bool = False
    cancel: bool = False
    result: dict[str, object] = field(
        default_factory=lambda: {"data": [{"b64_json": base64.b64encode(PNG).decode()}]}
    )


@pytest.fixture
async def fixture(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[ImageFixture]:
    """复用真实路由与模型，不读取真实 Key，不创建付费请求。"""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    settings = Settings(
        image_api_key=SecretStr("synthetic-image-test-key"),
        yyapi_access_token=None,
        yyapi_user_id=None,
    )
    model_catalog.entries.clear()
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    with Session(engine, expire_on_commit=False) as session:
        user = User(id=uuid4(), handle="image-review", display_name="图片测试", role=UserRole.OWNER)
        session.add(user)
        session.commit()
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_session] = lambda: session
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1/media/"
        ) as client:
            state = ImageFixture(client=client, session=session, settings=settings, app=app)

            async def respond(request: httpx.Request) -> httpx.Response:
                await request.aread()
                state.requests.append(request)
                if request.url.path == "/v1/models":
                    return httpx.Response(
                        200, json={"data": [{"id": name} for name in state.models]}
                    )
                if state.timeout:
                    raise httpx.ReadTimeout("测试超时")
                if state.cancel:
                    raise asyncio.CancelledError
                return httpx.Response(state.status, json=state.result)

            real_client = httpx.AsyncClient

            def upstream_client(**kwargs: Any) -> httpx.AsyncClient:
                return real_client(transport=httpx.MockTransport(respond), **kwargs)

            monkeypatch.setattr(service, "STORAGE_ROOT", tmp_path)
            monkeypatch.setattr(media_image, "get_settings", lambda: settings)
            sessions = sessionmaker(engine, expire_on_commit=False)
            monkeypatch.setattr(image, "SessionLocal", sessions)
            monkeypatch.setattr(media_tools, "SessionLocal", sessions)
            monkeypatch.setattr(httpx, "AsyncClient", upstream_client)
            state.project_id = (await client.post("projects", json={"name": "图片验收"})).json()[
                "id"
            ]
            state.node_id = str(uuid4())
            await save_node(state)
            yield state
    engine.dispose()


@pytest.mark.anyio
async def test_text_reference_submission_freezes_latest_source(fixture: ImageFixture) -> None:
    """真实保存和提交入口展开最新源文字，保留画布标签与任务快照。"""
    state = fixture
    snapshot = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    doc = snapshot["document"]
    source = str(uuid4())
    token = f"@[文字](ref:{source})"
    doc["nodes"][0]["text"] = f"开场：{token}"
    doc["nodes"].append(
        {
            "id": source,
            "type": "text",
            "text": "旧设定",
            "name": "人物设定",
            "x": 0,
            "y": 0,
            "width": 300,
            "height": 180,
        }
    )
    doc["edges"] = [{"id": str(uuid4()), "source": source, "target": state.node_id}]
    for content in ("旧设定", "最新设定"):
        doc["nodes"][-1]["text"] = content
        saved = await state.client.put(
            f"projects/{state.project_id}/canvas",
            json={"version": snapshot["version"], "document": doc},
        )
        assert saved.status_code == 200
        snapshot = saved.json()
    response = await submit(state)
    assert response.status_code == 202
    task = state.session.get(ImageGeneration, UUID(response.json()["id"]))
    assert task is not None
    frozen = task.snapshot
    assert frozen["text"] == "开场：最新设定"
    post = next(request for request in state.requests if request.method == "POST")
    assert json.loads(post.content)["prompt"] == "开场：最新设定"
    current = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    assert current["document"]["nodes"][0]["text"] == f"开场：{token}"
    next(node for node in current["document"]["nodes"] if node["id"] == source)["text"] = (
        "提交后继续修改"
    )
    assert (
        await state.client.put(
            f"projects/{state.project_id}/canvas",
            json=current,
        )
    ).status_code == 200
    state.session.refresh(task)
    assert task.snapshot["text"] == "开场：最新设定"


async def save_node(state: ImageFixture, **patch: object) -> None:
    """保存服务端实际节点，测试不能用请求体绕过画布快照。"""
    current = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    node = {
        "id": state.node_id,
        "type": "image_generation",
        "x": 0,
        "y": 0,
        "width": 640,
        "height": 402,
        "text": "雨夜街道，电影感光影",
        "generation": {"model": "gpt-image-2"},
        **patch,
    }
    result = await state.client.put(
        f"projects/{state.project_id}/canvas",
        json={"version": current["version"], "document": {"nodes": [node]}},
    )
    assert result.status_code == 200


async def submit(
    state: ImageFixture, request_id: UUID | None = None, acknowledge: bool = False
) -> httpx.Response:
    """通过产品入口提交，后台步骤由 ASGI 等待执行，随后单独回读状态。"""
    return await state.client.post(
        f"projects/{state.project_id}/image-generations",
        json={
            "request_id": str(request_id or uuid4()),
            "node_id": state.node_id,
            "acknowledge_unknown": acknowledge,
        },
    )


async def latest(state: ImageFixture) -> dict[str, Any]:
    """刷新任务状态，不再次请求供应商生成。"""
    response = await state.client.get(
        f"projects/{state.project_id}/image-generations?node_id={state.node_id}"
    )
    return dict(response.json()[0])


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("model", "settings"),
    [
        ("seedream-5-lite", {}),
        ("seedream-5-pro", {}),
        ("new-image-model", {}),
        ("gemini-3.1-flash-image", {"count": 4}),
        ("gemini-3-pro-image-preview", {"image_ratio": "9:21"}),
        ("gpt-image-2", {"image_size": "4096x4096"}),
    ],
)
async def test_invalid_family_request_stops_before_billing_and_post(
    fixture: ImageFixture, model: str, settings: dict[str, object]
) -> None:
    fixture.models.append(model)
    await save_node(fixture, generation={"model": model, **settings})
    assert (await submit(fixture)).status_code == 422
    assert not any(req.method == "POST" for req in fixture.requests)
    assert not fixture.session.scalars(select(BillingOperation)).all()
    assert not fixture.session.scalars(select(ImageGeneration)).all()


@pytest.mark.anyio
@pytest.mark.parametrize("issue", ["format", "size"])
@pytest.mark.parametrize("mentioned", [False, True])
async def test_reference_file_validation_only_checks_authorized_inputs(
    fixture: ImageFixture,
    monkeypatch: pytest.MonkeyPatch,
    issue: str,
    mentioned: bool,
) -> None:
    """已引用的格式和体积问题先返回，不让未引用的素材阻塞普通文生图。"""
    state = fixture
    asset = (
        await state.client.post(
            f"projects/{state.project_id}/assets",
            files={"file": ("参考.png", PNG, "image/png")},
        )
    ).json()
    if issue == "format":
        row = state.session.get(MediaAsset, UUID(asset["id"]))
        assert row is not None
        row.mime_type = "image/gif"
        state.session.commit()
    else:
        monkeypatch.setattr(image, "MAX_IMAGE_BYTES", 4)
    current = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    source_id = str(uuid4())
    current["document"]["nodes"].append(
        {
            "id": source_id,
            "type": "image",
            "asset_id": asset["id"],
            "x": -400,
            "y": 0,
            "width": 360,
            "height": 280,
        }
    )
    current["document"]["edges"] = [
        {"id": str(uuid4()), "source": source_id, "target": state.node_id}
    ]
    if mentioned:
        current["document"]["nodes"][0]["text"] = f"参考@[图片](ref:{source_id})"
    assert (
        await state.client.put(
            f"projects/{state.project_id}/canvas",
            json=current,
        )
    ).status_code == 200
    response = await submit(state)
    assert response.status_code == (422 if mentioned else 202)
    if mentioned:
        assert not any(req.method == "POST" for req in state.requests)
        assert not state.session.scalars(select(BillingOperation)).all()
    else:
        assert any(req.url.path == "/v1/images/generations" for req in state.requests)


@pytest.mark.anyio
async def test_quote_snapshot_and_sent_size_share_model_conversion(
    fixture: ImageFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """画布 4K 意图转换后，报价、任务快照和上游尺寸必须一致，原始草稿不被改写。"""
    from genesis_api.api.routes import billing as billing_routes
    from genesis_api.billing import service as billing_service
    from genesis_api.media.schemas import CanvasNode

    state = fixture
    state.app.include_router(billing_routes.router, prefix="/api/v1")
    monkeypatch.setattr(billing_routes, "get_settings", lambda: state.settings)
    await save_node(
        state,
        generation={
            "model": "gpt-image-2",
            "image_size": "4096x2304",
            "image_ratio": "16:9",
            "image_resolution": "4K",
        },
    )
    response = await state.client.post(
        "http://test/api/v1/billing/quotes",
        json={
            "kind": "image",
            "project_id": state.project_id,
            "node_id": state.node_id,
        },
    )
    assert response.status_code == 201
    quote_id = response.json()["id"]
    request_id = uuid4()
    submitted = await state.client.post(
        f"projects/{state.project_id}/image-generations",
        json={
            "request_id": str(request_id),
            "node_id": state.node_id,
            "quote_id": quote_id,
        },
    )
    assert submitted.status_code == 202
    task = state.session.get(ImageGeneration, request_id)
    quote = state.session.get(BillingOperation, UUID(quote_id))
    assert task is not None and quote is not None
    snapshot = CanvasNode.model_validate(task.snapshot)
    assert snapshot.generation.image_size == "3840x2160"
    assert quote.fingerprint == billing_service.fingerprint(
        "image",
        "image",
        "gpt-image-2",
        billing_service.media_parameters(snapshot),
    )
    payload = json.loads(next(req for req in state.requests if req.method == "POST").content)
    assert payload["size"] == "3840x2160"
    current = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    assert current["document"]["nodes"][0]["generation"]["image_size"] == "4096x2304"


@pytest.mark.anyio
async def test_agent_submits_once_and_native_artifact_links_real_task(
    fixture: ImageFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实工具与按钮共用计费/参考校验；重放只读取同一任务。"""
    from langchain_core.messages import ToolMessage

    state = fixture
    tool = next(
        t
        for t in media_tools.build_media_tools(state.settings, review=False)
        if t.name == "submit_image_generation"
    )
    user = state.session.scalar(select(User))
    assert user is not None
    version = (await state.client.get(f"projects/{state.project_id}/canvas")).json()["version"]
    args = {"project_id": state.project_id, "node_id": state.node_id, "expected_version": version}
    config: RunnableConfig = {"configurable": {"genesis_run_id": str(uuid4())}}
    with agent_invocation_context(user.id, "owner", "media"):
        message = await tool.ainvoke(
            {"type": "tool_call", "name": tool.name, "id": "first", "args": args},
            config=config,
        )
        assert isinstance(message, ToolMessage)
        result = json.loads(str(message.content))
        assert result["node_id"] == state.node_id
        assert result["reused"] is False
        assert message.artifact["resource"] == {
            "module": "media",
            "kind": "image_generation",
            "id": result["id"],
            "scope_id": state.project_id,
            "parent_id": state.node_id,
        }
        await asyncio.gather(*image._agent_tasks)
        replay = await tool.ainvoke(
            {"type": "tool_call", "name": tool.name, "id": "repeated", "args": args},
            config=config,
        )
    repeated = json.loads(str(replay.content))
    assert repeated["id"] == result["id"]
    assert repeated["status"] == "completed"
    assert repeated["reused"] is True
    assert repeated["generation"]["model"] == "gpt-image-2"
    assert sum(req.method == "POST" for req in state.requests) == 1
    assert len(state.session.scalars(select(ImageGeneration)).all()) == 1
    schema = tool.tool_call_schema
    assert isinstance(schema, type) and issubclass(schema, BaseModel)
    assert "config" not in schema.model_json_schema()["properties"]


@pytest.mark.anyio
async def test_agent_rejects_stale_canvas_and_unready_reference(
    fixture: ImageFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工具不能用过期版本、未就绪参考或别人的身份绕过按钮校验。"""
    state = fixture
    tool = next(
        t
        for t in media_tools.build_media_tools(state.settings, review=False)
        if t.name == "submit_image_generation"
    )
    user = state.session.scalar(select(User))
    assert user is not None
    version = (await state.client.get(f"projects/{state.project_id}/canvas")).json()["version"]
    args = {
        "project_id": state.project_id,
        "node_id": state.node_id,
        "expected_version": version - 1,
    }
    config: RunnableConfig = {"configurable": {"genesis_run_id": str(uuid4())}}
    with agent_invocation_context(user.id, "owner", "media"):
        assert "画布已更新" in await tool.ainvoke(args, config=config)
        snapshot = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
        source = str(uuid4())
        snapshot["document"]["nodes"][0]["text"] = f"参考@[图片](ref:{source})"
        snapshot["document"]["nodes"].append(
            {
                **snapshot["document"]["nodes"][0],
                "id": source,
                "type": "image",
                "asset_id": None,
            }
        )
        snapshot["document"]["edges"].append(
            {"id": str(uuid4()), "source": source, "target": state.node_id}
        )
        saved = (
            await state.client.put(f"projects/{state.project_id}/canvas", json=snapshot)
        ).json()
        assert "参考图片尚未就绪" in await tool.ainvoke(
            {**args, "expected_version": saved["version"]}, config=config
        )
        assert "执行上下文" in await tool.ainvoke(args)
    with agent_invocation_context(uuid4(), "owner", "media"):
        assert "账户不存在" in await tool.ainvoke(args, config=config)
    assert not any(req.method == "POST" for req in state.requests)
    assert not state.session.scalars(select(ImageGeneration)).all()


@pytest.mark.anyio
async def test_agent_reuses_active_and_unknown_tasks_in_new_turns(
    fixture: ImageFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """另一轮生成请求也不能绕过正在执行或待核实的任务再次消费。"""
    state = fixture
    queued: list[UUID] = []
    monkeypatch.setattr(image, "start_agent_task", lambda task_id, _: queued.append(task_id))
    tool = next(
        t
        for t in media_tools.build_media_tools(state.settings, review=False)
        if t.name == "submit_image_generation"
    )
    actor_id = state.session.scalar(select(User.id))
    assert actor_id is not None
    snapshot = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    args = {
        "project_id": state.project_id,
        "node_id": state.node_id,
        "expected_version": snapshot["version"],
    }
    with agent_invocation_context(actor_id, "owner", "media"):
        first = await tool.ainvoke(args, config={"configurable": {"genesis_run_id": str(uuid4())}})
        second = await tool.ainvoke(args, config={"configurable": {"genesis_run_id": str(uuid4())}})
        assert first["id"] == second["id"]
        assert second["reused"] is True
        task = state.session.get(ImageGeneration, UUID(str(first["id"])))
        assert task is not None
        task.status = "unknown"
        state.session.commit()
        unknown = await tool.ainvoke(
            args,
            config={"configurable": {"genesis_run_id": str(uuid4())}},
        )
        assert unknown["id"] == first["id"]
        assert unknown["status"] == "unknown"
        assert unknown["reused"] is True
    assert len(queued) == 1
    assert not any(req.method == "POST" for req in state.requests)


@pytest.mark.anyio
async def test_canvas_result_restores_exact_task_without_generating(fixture: ImageFixture) -> None:
    """结果关联随画布往返，按标识查询旧任务不会再次调用上游。"""
    state = fixture
    response = await submit(state)
    assert response.status_code == 202
    task = await latest(state)
    before = len(state.requests)
    current = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    source = current["document"]["nodes"][0]
    result_id = str(uuid4())
    metadata = {"task_id": task["id"], "index": 0, "status": "processing", "error": ""}
    current["document"]["nodes"].append(
        {**source, "id": result_id, "type": "image", "asset_id": None, "image_result": metadata}
    )
    current["document"]["edges"].append(
        {"id": str(uuid4()), "source": source["id"], "target": result_id}
    )
    saved = await state.client.put(f"projects/{state.project_id}/canvas", json=current)
    assert saved.status_code == 200
    restored = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    assert restored["document"]["nodes"][-1]["image_result"] == metadata
    exact = await state.client.get(f"projects/{state.project_id}/image-generations/{task['id']}")
    assert exact.status_code == 200
    assert exact.json()["status"] == "completed"
    assert exact.json()["asset_ids"] == task["asset_ids"]
    assert len(state.requests) == before
    assert (
        await state.client.get(f"projects/{state.project_id}/image-generations/{uuid4()}")
    ).status_code == 404


@pytest.mark.anyio
async def test_member_can_generate_without_model_maximum_price_review(
    fixture: ImageFixture,
) -> None:
    """普通用户有余额即可提交实时目录中的生图模型，无须预先审核最高费用。"""
    from genesis_api.billing import service as billing

    state = fixture
    user = state.session.scalar(select(User))
    assert user is not None
    user.role = UserRole.MEMBER
    billing.post_entry(
        state.session,
        billing.lock_wallet(state.session, user.id),
        key="synthetic-image-credit",
        kind="credit",
        available=Decimal("1"),
        reason="合成测试充值",
    )
    state.session.commit()
    result = await submit(state)
    assert result.status_code == 202
    assert len([request for request in state.requests if request.method == "POST"]) == 1
    assert billing.wallet_data(state.session, user.id)["frozen"] == "0.00000000"


@pytest.mark.anyio
async def test_models_configuration_and_generation(fixture: ImageFixture) -> None:
    state = fixture
    models = (await state.client.get("image-models")).json()
    assert models["references_ready"] is True
    assert [item["id"] for item in models["models"]] == ["gpt-image-2", "new-image-model"]
    assert "image_edit" not in models["models"][1]
    assert models["models"][1]["pricing"]["status"] == "unavailable"
    request_id = uuid4()
    assert (await submit(state, request_id)).status_code == 202
    task = await latest(state)
    assert task["status"] == "completed"
    assert len(task["asset_ids"]) == 1
    assert "url" not in task and "b64_json" not in task
    post = next(req for req in state.requests if req.method == "POST")
    assert post.headers["idempotency-key"] == str(request_id)
    assert json.loads(post.content) == {
        "model": "gpt-image-2",
        "prompt": "雨夜街道，电影感光影",
        "n": 1,
    }
    assert (await submit(state, request_id)).json() == task
    assert len([req for req in state.requests if req.method == "POST"]) == 1
    asset = state.session.get(MediaAsset, UUID(task["asset_id"]))
    assert asset is not None and asset.kind == "image" and not asset.in_library
    assert state.session.get(ProjectAsset, (UUID(state.project_id), asset.id)) is not None
    assert (service.STORAGE_ROOT / str(asset.id)).read_bytes() == PNG
    assert not image.result_cache(request_id).exists()
    assert (await state.client.get(f"assets/{asset.id}/file")).content == PNG
    state.settings.image_api_key = None
    assert (await state.client.get("image-models")).json()["configured"] is False
    assert (await submit(state)).status_code == 503


@pytest.mark.anyio
async def test_result_name_is_stored_and_shared_with_canvas(fixture: ImageFixture) -> None:
    """成品名入库，多个画布引用改名后仍与下载和素材接口一致。"""
    state = fixture
    await save_node(state, name="炭火烧烤")
    assert (await submit(state)).status_code == 202
    task = await latest(state)
    asset_id = task["asset_id"]
    metadata = (await state.client.get(f"assets/{asset_id}")).json()
    assert metadata["name"] == "炭火烧烤 · 图片 1"
    assert metadata["download_name"] == "炭火烧烤 · 图片 1.png"
    current = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    result = {
        "id": str(uuid4()),
        "type": "image",
        "asset_id": asset_id,
        "name": "占位旧名",
        "text": "",
        "x": 800,
        "y": 0,
        "width": 360,
        "height": 360,
    }
    duplicate = {**result, "id": str(uuid4()), "y": 500}
    current["document"]["nodes"].extend([result, duplicate])
    response = await state.client.put(f"projects/{state.project_id}/canvas", json=current)
    assert response.status_code == 200
    saved = response.json()
    assert [n["name"] for n in saved["document"]["nodes"][1:]] == ["炭火烧烤 · 图片 1"] * 2
    saved["document"]["nodes"][1]["name"] = "开场烧烤成品"
    response = await state.client.put(f"projects/{state.project_id}/canvas", json=saved)
    assert response.status_code == 200
    assert [n["name"] for n in response.json()["document"]["nodes"][1:]] == ["开场烧烤成品"] * 2
    assert (await state.client.get(f"assets/{asset_id}")).json()["name"] == "开场烧烤成品"

    download = await state.client.get(f"assets/{asset_id}/file")
    assert download.content == PNG
    assert "%E5%BC%80%E5%9C%BA" in download.headers["content-disposition"]
    conflicting = response.json()
    conflicting["document"]["nodes"][1]["name"] = "名称甲"
    conflicting["document"]["nodes"][2]["name"] = "名称乙"
    assert (
        await state.client.put(f"projects/{state.project_id}/canvas", json=conflicting)
    ).status_code == 422
    assert (await state.client.get(f"assets/{asset_id}")).json()["name"] == "开场烧烤成品"

    asset = state.session.get(MediaAsset, UUID(asset_id))
    assert asset is not None
    service.rename_node(
        state.session,
        asset.owner_id,
        UUID(state.project_id),
        UUID(result["id"]),
        "助手改名后的成品",
        response.json()["version"],
    )
    state.session.commit()
    assert (await state.client.get(f"assets/{asset_id}")).json()["name"] == "助手改名后的成品"


@pytest.mark.anyio
async def test_shared_asset_position_save_does_not_revert_another_project_name(
    fixture: ImageFixture,
) -> None:
    """校准旧别名后，仅移动节点不能覆盖另一作品后续修改的素材名。"""
    state = fixture
    await save_node(state, name="烧烤镜头")
    assert (await submit(state)).status_code == 202
    asset = state.session.get(MediaAsset, UUID((await latest(state))["asset_id"]))
    assert asset is not None
    node = {
        "id": str(uuid4()),
        "type": "image",
        "asset_id": str(asset.id),
        "name": "历史画布别名",
        "text": "",
        "x": 0,
        "y": 0,
        "width": 360,
        "height": 280,
    }
    project = MediaProject(owner_id=asset.owner_id, name="复用作品", canvas={"nodes": [node]})
    state.session.add(project)
    state.session.flush()
    state.session.add(ProjectAsset(project_id=project.id, asset_id=asset.id))
    state.session.commit()
    snapshot = (await state.client.get(f"projects/{project.id}/canvas")).json()
    assert snapshot["document"]["nodes"][0]["name"] == asset.name
    assert cast(list[dict[str, object]], project.canvas["nodes"])[0]["name"] == asset.name
    asset.name = "另一作品的新名称"
    state.session.commit()
    snapshot["document"]["nodes"][0]["x"] = 100
    saved = await state.client.put(f"projects/{project.id}/canvas", json=snapshot)
    assert saved.status_code == 200
    assert saved.json()["document"]["nodes"][0]["name"] == "另一作品的新名称"
    assert asset.name == "另一作品的新名称"


@pytest.mark.anyio
async def test_multi_image_and_explicit_size(fixture: ImageFixture) -> None:
    state = fixture
    state.models.append("[超分] gpt-image-2.5-flare")
    state.result = {"data": [{"b64_json": base64.b64encode(PNG).decode()}] * 4}
    await save_node(
        state,
        generation={
            "model": "[超分] gpt-image-2.5-flare",
            "image_size": "1536x1024",
            "count": 4,
            "image_quality": "standard",
            "image_background": "transparent",
        },
    )
    assert (await submit(state)).status_code == 202
    task = await latest(state)
    assert len(task["asset_ids"]) == 4
    assert len(set(task["asset_ids"])) == 4
    payload = json.loads(next(req for req in state.requests if req.method == "POST").content)
    assert payload["size"] == "1536x1024" and payload["n"] == 4
    assert "quality" not in payload and payload["background"] == "transparent"
    assert "resolution" not in payload and "aspect_ratio" not in payload


@pytest.mark.parametrize(
    ("model", "native"),
    [
        ("[AS专线] nano-banana-2.1", True),
        ("gemini-nano-banana-2.1", True),
        ("[专线] gemini-3.1-flash-image", True),
        ("[原生] gpt-image-2", False),
        ("imagen-4.0-generate-001", False),
        ("gemini-3.1-pro", False),
    ],
)
def test_image_protocol_routes_known_families(model: str, native: bool) -> None:
    """仅识别原生图片协议，不将 Gemini 文本模型或 Imagen 错送原生生图。"""
    assert gemini_image.uses_generate_content(model) is native


def native_result(parts: list[dict[str, object]] | None = None) -> dict[str, object]:
    """提供合成原生响应，不依赖真实服务或付费图片。"""
    return {
        "candidates": [
            {
                "content": {
                    "parts": parts
                    if parts is not None
                    else [
                        {"text": "已生成"},
                        {
                            "thought": True,
                            "inlineData": {"mimeType": "image/png", "data": "不得保存思考图"},
                        },
                        {
                            "inlineData": {
                                "mimeType": "image/png",
                                "data": base64.b64encode(PNG).decode(),
                            }
                        },
                    ]
                }
            }
        ]
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("settings", "expected_config"),
    [
        ({}, {}),
        (
            {"image_ratio": "16:9", "image_resolution": "2K", "image_size": "2048x1152"},
            {"aspectRatio": "16:9", "imageSize": "2K"},
        ),
        ({"image_size": "1536x1024"}, {"aspectRatio": "3:2", "imageSize": "2K"}),
    ],
)
async def test_nano_banana_uses_native_protocol_and_existing_task_lifecycle(
    fixture: ImageFixture, settings: dict[str, str], expected_config: dict[str, str]
) -> None:
    """完整专线别名走原生接口，最终图片入库，幂等和账务调用次数仍只有一次。"""
    state = fixture
    model = "[AS专线] nano-banana-2.1"
    state.models.append(model)
    state.result = native_result()
    await save_node(state, generation={"model": model, **settings})
    request_id = uuid4()
    assert (await submit(state, request_id)).status_code == 202
    task = await latest(state)
    assert task["status"] == "completed"
    assert len(task["asset_ids"]) == 1
    assert (service.STORAGE_ROOT / task["asset_id"]).read_bytes() == PNG
    posts = [req for req in state.requests if req.method == "POST"]
    assert len(posts) == 1
    post = posts[0]
    assert post.url.path == f"/v1beta/models/{model}:generateContent"
    assert b"%5BAS%E4%B8%93%E7%BA%BF%5D%20nano-banana-2.1" in post.url.raw_path
    assert post.headers["idempotency-key"] == str(request_id)
    payload = json.loads(post.content)
    assert payload["contents"] == [{"role": "user", "parts": [{"text": "雨夜街道，电影感光影"}]}]
    assert payload["generationConfig"] == {
        "responseModalities": ["TEXT", "IMAGE"],
        "candidateCount": 1,
        **({"imageConfig": expected_config} if expected_config else {}),
    }
    assert "model" not in payload and "size" not in payload and "n" not in payload
    assert (await submit(state, request_id)).json() == task
    assert sum(req.method == "POST" for req in state.requests) == 1
    operation = state.session.scalar(
        select(BillingOperation).where(BillingOperation.source_id == request_id)
    )
    assert operation is not None and operation.call_count == 1
    assert operation.model == model
    charges = state.session.scalars(
        select(UpstreamCharge).where(UpstreamCharge.operation_id == operation.id)
    ).all()
    assert len(charges) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("mentioned", [False, True])
@pytest.mark.parametrize("gateway", [False, True])
@pytest.mark.parametrize("model", ["[AS专线] nano-banana-2.1", "grok-imagine-image-2.0"])
async def test_native_protocol_only_sends_connected_and_mentioned_local_images(
    fixture: ImageFixture, mentioned: bool, gateway: bool, model: str
) -> None:
    """原生图生图也必须同时连线和艾特，未引用节点不会被自动发送。"""
    state = fixture
    state.settings.image_api_base_url = "https://zl.yyapi.cloud" if gateway else "https://api.x.ai"
    state.models.append(model)
    if "nano-banana" in model:
        state.result = native_result()
    await save_node(state, generation={"model": model})
    asset = (
        await state.client.post(
            f"projects/{state.project_id}/assets",
            files={"file": ("人物参考.png", PNG, "image/png")},
        )
    ).json()
    current = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    source_id, unused_id = str(uuid4()), str(uuid4())
    for node_id in (source_id, unused_id):
        current["document"]["nodes"].append(
            {
                "id": node_id,
                "type": "image",
                **({"asset_id": asset["id"]} if node_id == source_id else {}),
                "x": -400,
                "y": 0,
                "width": 360,
                "height": 280,
            }
        )
    current["document"]["edges"] = [
        {"id": str(uuid4()), "source": node_id, "target": state.node_id}
        for node_id in (source_id, unused_id)
    ]
    if mentioned:
        current["document"]["nodes"][0]["text"] = f"保留@[图片](ref:{source_id})的服装"
    assert (
        await state.client.put(f"projects/{state.project_id}/canvas", json=current)
    ).status_code == 200
    assert (await submit(state)).status_code == 202
    post = next(req for req in state.requests if req.method == "POST")
    if model.startswith("grok"):
        assert post.url.path == f"/v1/images/{'edits' if mentioned else 'generations'}"
        if gateway and mentioned:
            assert post.headers["content-type"].startswith("multipart/form-data")
            assert post.content.count(b'name="image";') == 1
            assert PNG in post.content
            assert model.encode() in post.content
            assert (await latest(state))["status"] == "completed"
            return
        assert post.headers["content-type"] == "application/json"
        payload = json.loads(post.content)
        assert "images" not in payload
        assert payload.get("image") == (
            {"type": "image_url", "url": f"data:image/png;base64,{base64.b64encode(PNG).decode()}"}
            if mentioned
            else None
        )
        assert (await latest(state))["status"] == "completed"
        return
    assert post.url.path.endswith(":generateContent")
    assert post.headers["content-type"] == "application/json"
    parts = json.loads(post.content)["contents"][0]["parts"]
    if mentioned:
        assert parts == [
            {"text": "参考图片按实际上传顺序编号，图片1对应第一张，依次类推。\n保留图片1的服装"},
            {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(PNG).decode()}},
        ]
    else:
        assert parts == [{"text": "雨夜街道，电影感光影"}]
    assert b"ref:" not in post.content and source_id.encode() not in post.content
    assert (await latest(state))["status"] == "completed"


@pytest.mark.anyio
@pytest.mark.parametrize("status", [400, 500])
@pytest.mark.parametrize("model", ["[AS专线] nano-banana-2.1", "grok-imagine-image-2.0"])
async def test_native_protocol_never_falls_back_to_another_paid_request(
    fixture: ImageFixture, status: int, model: str
) -> None:
    """原生接口被拒绝或结果未知时，不切换协议再次生成或重复记账。"""
    fixture.models.append(model)
    fixture.status = status
    await save_node(fixture, generation={"model": model})
    assert (await submit(fixture)).status_code == 202
    task = await latest(fixture)
    assert task["status"] == ("failed" if status == 400 else "unknown")
    assert sum(req.method == "POST" for req in fixture.requests) == 1
    if status == 500:
        assert (await submit(fixture)).status_code == 409
        assert sum(req.method == "POST" for req in fixture.requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("model", "count", "limit"),
    [
        ("grok-imagine-image-2.0", 2, 5),
        ("grok-imagine-image-2.0", 5, 5),
        ("grok-imagine-image-2.0", 6, 5),
        ("gemini-3.1-flash-image", 14, 14),
        ("gemini-3.1-flash-image", 15, 14),
        ("gemini-2.5-flash-image", 3, 3),
        ("gemini-2.5-flash-image", 4, 3),
        ("gpt-image-2", 16, 16),
        ("gpt-image-2", 17, 16),
    ],
)
async def test_multiple_references_deduplicate_and_validate_before_billing(
    fixture: ImageFixture, model: str, count: int, limit: int
) -> None:
    """各协议只上传已引用的去重素材；超限在计费前拒绝。"""
    state = fixture
    state.settings.image_api_base_url = "https://api.x.ai"
    state.models.append(model)
    if model.startswith("gemini"):
        state.result = native_result()
    await save_node(state, generation={"model": model})
    current = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    document = current["document"]
    source_ids = []
    for index in range(count):
        asset = (
            await state.client.post(
                f"projects/{state.project_id}/assets",
                files={"file": (f"参考{index}.png", PNG, "image/png")},
            )
        ).json()
        source_id = str(uuid4())
        source_ids.append(source_id)
        document["nodes"].append(
            {
                "id": source_id,
                "type": "image",
                "asset_id": asset["id"],
                "x": -400,
                "y": index * 300,
                "width": 360,
                "height": 280,
            }
        )
    duplicate_id, disconnected_id = str(uuid4()), str(uuid4())
    document["nodes"].extend(
        [
            {**document["nodes"][1], "id": duplicate_id},
            {**document["nodes"][1], "id": disconnected_id, "asset_id": None},
        ]
    )
    source_ids.append(duplicate_id)
    document["edges"] = [
        {"id": str(uuid4()), "source": source_id, "target": state.node_id}
        for source_id in source_ids
    ]
    document["nodes"][0]["text"] = "组合" + " ".join(
        f"@[图片](ref:{source_id})" for source_id in source_ids
    )
    assert (
        await state.client.put(f"projects/{state.project_id}/canvas", json=current)
    ).status_code == 200
    request_id = uuid4()
    response = await submit(state, request_id)
    if count > limit:
        assert response.status_code == 422
        assert f"{limit} 张" in response.json()["detail"]
        assert not any(req.method == "POST" for req in state.requests)
        assert not state.session.scalars(select(BillingOperation)).all()
        return
    assert response.status_code == 202
    task = await latest(state)
    assert task["status"] == "completed"
    assert (service.STORAGE_ROOT / task["asset_id"]).read_bytes() == PNG
    post = next(req for req in state.requests if req.method == "POST")
    if model.startswith("gpt"):
        assert post.url.path == "/v1/images/edits"
        assert post.headers["content-type"].startswith("multipart/form-data")
        assert post.content.count(b'name="image";') == count
    else:
        assert post.headers["content-type"] == "application/json"
        payload = json.loads(post.content)
        if model.startswith("gemini"):
            assert post.url.path.endswith(":generateContent")
            parts = payload["contents"][0]["parts"]
            assert len(parts) == count + 1
            assert f"图片{count}" in parts[0]["text"]
        else:
            assert post.url.path == "/v1/images/edits"
            assert "image" not in payload
            assert (
                payload["images"]
                == [
                    {
                        "type": "image_url",
                        "url": f"data:image/png;base64,{base64.b64encode(PNG).decode()}",
                    }
                ]
                * count
            )
            assert f"图片{count}" in payload["prompt"]
    assert b"ref:" not in post.content
    assert (await submit(state, request_id)).json() == task
    assert sum(req.method == "POST" for req in state.requests) == 1
    operation = state.session.scalar(select(BillingOperation))
    assert operation is not None and operation.call_count == 1
    assert len(state.session.scalars(select(UpstreamCharge)).all()) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, {}),
        ({"image_size": "auto"}, {}),
        ({"image_size": "1536x1024"}, {"aspect_ratio": "3:2", "resolution": "2k"}),
        ({"image_size": "1024x576"}, {"aspect_ratio": "16:9", "resolution": "1k"}),
        (
            {"image_ratio": "16:9", "image_resolution": "2K", "image_size": "2048x1152"},
            {"aspect_ratio": "16:9", "resolution": "2k"},
        ),
    ],
)
async def test_grok_generation_maps_parameters_and_keeps_alias(
    fixture: ImageFixture, settings: dict[str, str], expected: dict[str, str]
) -> None:
    """保留渠道别名，尺寸转为原生字段，不把 GPT 背景、画质和 size 透传给 Grok。"""
    model = "[专线] grok-imagine-image-2.0"
    fixture.models.append(model)
    await save_node(
        fixture,
        generation={
            "model": model,
            "count": 2,
            "image_background": "opaque",
            "image_quality": "high",
            **settings,
        },
    )
    assert (await submit(fixture)).status_code == 202
    post = next(req for req in fixture.requests if req.method == "POST")
    assert post.url.path == "/v1/images/generations"
    assert json.loads(post.content) == {
        "model": model,
        "prompt": "雨夜街道，电影感光影",
        "n": 2,
        "response_format": "b64_json",
        **expected,
    }
    assert (await latest(fixture))["status"] == "completed"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "settings",
    [
        {"image_resolution": "4K"},
        {"image_background": "transparent"},
        {"image_ratio": "5:4"},
        {"image_size": "1250x1000"},
        {"image_size": "4096x4096"},
    ],
)
async def test_grok_invalid_parameters_do_not_start_paid_request(
    fixture: ImageFixture, settings: dict[str, str]
) -> None:
    """不支持的参数在计费和上游请求之前返回可操作的错误。"""
    await save_node(fixture, generation={"model": "grok-imagine-image-2.0", **settings})
    assert (await submit(fixture)).status_code == 422
    assert not any(req.method == "POST" for req in fixture.requests)
    assert not fixture.session.scalars(select(BillingOperation)).all()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "parts",
    [
        [],
        [{"text": "没有生成图片"}],
        [{"thought": True, "inlineData": {"mimeType": "image/png", "data": "不能作为成品"}}],
        [{"inlineData": {"mimeType": "audio/wav", "data": "不是图片"}}],
    ],
)
async def test_native_response_without_final_image_is_not_completed(
    fixture: ImageFixture, parts: list[dict[str, object]]
) -> None:
    """没有最终图片不能误报完成，沿用未知结果保护，不自动重放。"""
    fixture.models.append("[AS专线] nano-banana-2.1")
    fixture.result = native_result(parts)
    await save_node(fixture, generation={"model": "[AS专线] nano-banana-2.1"})
    assert (await submit(fixture)).status_code == 202
    assert (await latest(fixture))["status"] == "unknown"
    assert not fixture.session.scalars(select(MediaAsset)).all()
    assert sum(req.method == "POST" for req in fixture.requests) == 1


@pytest.mark.anyio
async def test_native_transparent_background_is_rejected_before_billing(
    fixture: ImageFixture,
) -> None:
    """原生协议没有透明背景字段，不能静默忽略用户选项并发起计费。"""
    await save_node(
        fixture,
        generation={"model": "[AS专线] nano-banana-2.1", "image_background": "transparent"},
    )
    response = await submit(fixture)
    assert response.status_code == 422
    assert "透明背景" in response.json()["detail"]
    assert not any(req.method == "POST" for req in fixture.requests)
    assert not fixture.session.scalars(select(BillingOperation)).all()


@pytest.mark.anyio
async def test_native_multiple_candidates_are_rejected_before_billing(
    fixture: ImageFixture,
) -> None:
    """原生候选数只支持 1，不拆分为多次付费请求，也不假造多张成品。"""
    model = "gemini-nano-banana-2.1"
    fixture.models.append(model)
    fixture.result = native_result(
        [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(PNG).decode()}}] * 2
    )
    await save_node(fixture, generation={"model": model, "count": 2})
    assert (await submit(fixture)).status_code == 422
    posts = [req for req in fixture.requests if req.method == "POST"]
    assert not posts
    assert not fixture.session.scalars(select(BillingOperation)).all()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "expected"),
    [("reference.png", "reference.png"), ("人物参考", "人物参考.png"), ("wrong.jpg", "wrong.png")],
)
@pytest.mark.parametrize("mode", ["text", "reference"])
async def test_image_edit_uses_local_multipart_without_public_base(
    fixture: ImageFixture, name: str, expected: str, mode: str
) -> None:
    state = fixture
    asset = (
        await state.client.post(
            f"projects/{state.project_id}/assets",
            files={"file": (name, PNG, "image/png")},
        )
    ).json()
    await save_node(
        state,
        generation={
            "model": "gpt-image-2",
            "mode": mode,
            "image_quality": "high",
            "image_background": "opaque",
        },
    )
    current = (await state.client.get(f"projects/{state.project_id}/canvas")).json()
    node_id = str(uuid4())
    current["document"]["nodes"].append(
        {
            "id": node_id,
            "type": "image",
            "asset_id": asset["id"],
            "x": -400,
            "y": 0,
            "width": 360,
            "height": 280,
        }
    )
    current["document"]["edges"] = [
        {"id": str(uuid4()), "source": node_id, "target": state.node_id}
    ]
    current["document"]["nodes"][0]["text"] = f"保留@[图片](ref:{node_id})中的人物服装"
    unused = str(uuid4())
    current["document"]["nodes"].append(
        {"id": unused, "type": "image", "x": 0, "y": 0, "width": 360, "height": 280}
    )
    current["document"]["edges"].append(
        {"id": str(uuid4()), "source": unused, "target": state.node_id}
    )
    assert (
        await state.client.put(f"projects/{state.project_id}/canvas", json=current)
    ).status_code == 200
    assert not state.settings.video_public_base_url
    assert (await submit(state)).status_code == 202
    post = next(req for req in state.requests if req.method == "POST")
    assert post.url.path == "/v1/images/edits"
    assert post.headers["content-type"].startswith("multipart/form-data;")
    assert b'name="image"' in post.content and PNG in post.content
    assert f'filename="{expected}"'.encode() in post.content
    assert b'name="quality"' not in post.content
    assert b'name="background"\r\n\r\nopaque' in post.content
    assert b"image_urls" not in post.content
    assert "保留图片1中的人物服装".encode() in post.content
    assert b"ref:" not in post.content and node_id.encode() not in post.content
    assert (await latest(state))["status"] == "completed"


@pytest.mark.anyio
async def test_disconnected_image_mention_never_submits(fixture: ImageFixture) -> None:
    """断线标签不能按普通提示词发送给上游，更不能创建付费生成请求。"""
    await save_node(fixture, text=f"使用@[图片](ref:{uuid4()})中的人物")
    result = await submit(fixture)
    assert result.status_code == 422
    assert "引用已断开" in result.json()["detail"]
    assert not any(request.method == "POST" for request in fixture.requests)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "patch",
    [
        {"text": ""},
        {"generation": {"model": "missing-model"}},
    ],
)
async def test_invalid_input_never_generates(
    fixture: ImageFixture, patch: dict[str, object]
) -> None:
    await save_node(fixture, **patch)
    assert (await submit(fixture)).status_code == 422
    assert not any(req.method == "POST" for req in fixture.requests)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["reference", "first_last"])
async def test_without_image_reference_ignores_legacy_mode(
    fixture: ImageFixture, mode: str
) -> None:
    await save_node(fixture, generation={"model": "gpt-image-2", "mode": mode})
    assert (await submit(fixture)).status_code == 202
    post = next(req for req in fixture.requests if req.method == "POST")
    assert post.url.path == "/v1/images/generations"
    assert post.headers["content-type"].startswith("application/json")


@pytest.mark.anyio
@pytest.mark.parametrize("ready", [False, True])
@pytest.mark.parametrize("mentioned", [False, True])
async def test_image_reference_cannot_be_silently_ignored(
    fixture: ImageFixture, ready: bool, mentioned: bool
) -> None:
    current = (await fixture.client.get(f"projects/{fixture.project_id}/canvas")).json()
    source_id = str(uuid4())
    source: dict[str, object] = {
        "id": source_id,
        "type": "image",
        "x": -400,
        "y": 0,
        "width": 360,
        "height": 280,
    }
    if ready:
        asset = (
            await fixture.client.post(
                f"projects/{fixture.project_id}/assets",
                files={"file": ("参考.png", PNG, "image/png")},
            )
        ).json()
        source["asset_id"] = asset["id"]
        current["document"]["nodes"][0]["generation"]["model"] = "gpt-image-2"
    current["document"]["nodes"].append(source)
    if mentioned:
        current["document"]["nodes"][0]["text"] = f"参考@[图片](ref:{source_id})"
    current["document"]["edges"] = [
        {"id": str(uuid4()), "source": source_id, "target": fixture.node_id}
    ]
    assert (
        await fixture.client.put(f"projects/{fixture.project_id}/canvas", json=current)
    ).status_code == 200
    response = await submit(fixture)
    if not mentioned:
        assert response.status_code == 202
        assert any(request.url.path.endswith("/images/generations") for request in fixture.requests)
    elif ready:
        assert response.status_code == 202
        assert any(request.url.path.endswith("/images/edits") for request in fixture.requests)
    else:
        assert response.status_code == 422
        assert "尚未就绪" in response.json()["detail"]
        assert not any(req.method == "POST" for req in fixture.requests)


@pytest.mark.anyio
@pytest.mark.parametrize("status", [400, 401, 402, 429])
async def test_provider_rejection(fixture: ImageFixture, status: int) -> None:
    fixture.status = status
    assert (await submit(fixture)).status_code == 202
    assert (await latest(fixture))["status"] == "failed"


@pytest.mark.anyio
async def test_unknown_requires_acknowledgement_and_never_replays(fixture: ImageFixture) -> None:
    state = fixture
    state.timeout = True
    assert (await submit(state)).status_code == 202
    task = await latest(state)
    assert task["status"] == "unknown"
    assert (await submit(state)).status_code == 409
    assert len([req for req in state.requests if req.method == "POST"]) == 1
    state.timeout = False
    assert (await submit(state, acknowledge=True)).status_code == 202
    assert (await latest(state))["status"] == "completed"


@pytest.mark.anyio
async def test_url_result_retry_only_saves_and_cleans_project(
    fixture: ImageFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = fixture
    state.result = {"data": [{"url": "https://media.example.test/result.png"}]}

    async def unavailable(url: str) -> bytes:
        raise httpx.ConnectError("测试下载失败")

    monkeypatch.setattr(image, "public_image", unavailable)
    assert (await submit(state)).status_code == 202
    task = await latest(state)
    assert task["status"] == "download_failed"

    async def available(url: str) -> bytes:
        return PNG

    monkeypatch.setattr(image, "public_image", available)
    assert (
        await state.client.post(
            f"projects/{state.project_id}/image-generations/{task['id']}/retry-download"
        )
    ).status_code == 200
    task = await latest(state)
    assert task["status"] == "completed"
    assert len([req for req in state.requests if req.method == "POST"]) == 1
    path = service.STORAGE_ROOT / task["asset_id"]
    assert (await state.client.delete(f"projects/{state.project_id}")).status_code == 204
    assert not path.exists()


@pytest.mark.anyio
async def test_cancelled_submit_is_unknown_not_replayed(fixture: ImageFixture) -> None:
    """进程取消不丢失付费提交记录，也不将未知结果误标为可自动重试。"""
    fixture.cancel = True
    with pytest.raises(asyncio.CancelledError):
        await submit(fixture)
    assert (await latest(fixture))["status"] == "unknown"
    assert (await submit(fixture)).status_code == 409
    assert len([req for req in fixture.requests if req.method == "POST"]) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("result", [{"data": []}, {"data": [{"unexpected": "invalid"}]}])
async def test_malformed_success_remains_unknown(
    fixture: ImageFixture, result: dict[str, object]
) -> None:
    fixture.result = result
    assert (await submit(fixture)).status_code == 202
    assert (await latest(fixture))["status"] == "unknown"


@pytest.mark.anyio
async def test_partial_results_roll_back_and_preserve_cache(fixture: ImageFixture) -> None:
    state = fixture
    state.result = {
        "data": [{"b64_json": base64.b64encode(PNG).decode()}, {"b64_json": "not-base64"}]
    }
    assert (await submit(state)).status_code == 202
    task = await latest(state)
    assert task["status"] == "download_failed"
    assert not state.session.scalars(select(MediaAsset)).all()
    assert image.result_cache(UUID(task["id"])).exists()
    assert list(service.STORAGE_ROOT.iterdir()) == [image.result_cache(UUID(task["id"]))]


def cached_task(state: ImageFixture, rows: list[dict[str, str]]) -> UUID:
    """构造已返回结果的合成任务，独立验证保存而不调用供应商。"""
    owner_id = state.session.scalar(select(User.id))
    assert owner_id is not None
    task = ImageGeneration(
        id=uuid4(),
        owner_id=owner_id,
        project_id=UUID(state.project_id),
        node_id=UUID(state.node_id),
        snapshot={},
        status="downloading",
    )
    state.session.add(task)
    state.session.commit()
    image.result_cache(task.id).write_text(json.dumps(rows), encoding="utf-8")
    return task.id


@pytest.mark.anyio
async def test_image_save_does_not_block_loop_and_cancellation_waits_for_cleanup(
    fixture: ImageFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """磁盘写入暂停时事件循环仍可运行；取消必须等待写入结束再清理。"""
    task_id = cached_task(fixture, [{"b64_json": base64.b64encode(PNG).decode()}])
    loop_thread = get_ident()
    started, release = Event(), Event()
    original_write = Path.write_bytes
    worker_threads: list[int] = []

    def slow_write(path: Path, data: Any) -> int:
        worker_threads.append(get_ident())
        started.set()
        assert release.wait(timeout=5), "磁盘写入阻塞了事件循环"
        return original_write(path, data)

    monkeypatch.setattr(Path, "write_bytes", slow_write)
    saving = asyncio.create_task(image.save_task(task_id))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        assert worker_threads and loop_thread not in worker_threads
        saving.cancel()
        await asyncio.sleep(0.02)
        assert not saving.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(saving, 3)
    fixture.session.expire_all()
    task = fixture.session.get(ImageGeneration, task_id)
    assert task is not None and task.status == "downloading"
    assert not fixture.session.scalars(select(MediaAsset)).all()
    assert not fixture.session.scalars(select(ProjectAsset)).all()
    assert list(service.STORAGE_ROOT.iterdir()) == [image.result_cache(task_id)]
    monkeypatch.setattr(Path, "write_bytes", original_write)
    await image.save_task(task_id)
    fixture.session.refresh(task)
    assert task.status == "completed" and len(task.asset_ids) == 1
    assert not image.result_cache(task_id).exists()
    assert not fixture.requests


@pytest.mark.anyio
async def test_cancelled_image_download_rolls_back_partial_files(
    fixture: ImageFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消第二张图片下载时清理首张素材，保留缓存供恢复且不重新生成。"""
    task_id = cached_task(
        fixture,
        [
            {"b64_json": base64.b64encode(PNG).decode()},
            {"url": "https://images.example.test/a.png"},
        ],
    )
    downloading = asyncio.Event()
    stopped = asyncio.Event()

    async def slow_download(_url: str) -> bytes:
        downloading.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return PNG

    monkeypatch.setattr(image, "public_image", slow_download)
    saving = asyncio.create_task(image.save_task(task_id))
    try:
        await asyncio.wait_for(downloading.wait(), 3)
    finally:
        saving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(saving, 3)
    assert stopped.is_set()
    fixture.session.expire_all()
    task = fixture.session.get(ImageGeneration, task_id)
    assert task is not None and task.status == "downloading"
    assert not fixture.session.scalars(select(MediaAsset)).all()
    assert list(service.STORAGE_ROOT.iterdir()) == [image.result_cache(task_id)]


@pytest.mark.anyio
async def test_cancel_after_image_commit_keeps_completed_result(
    fixture: ImageFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """提交成功后、缓存清理期间取消，不把已完成任务降级为未知结果。"""
    committed, release = Event(), Event()
    original_unlink = Path.unlink

    def slow_cleanup(path: Path, missing_ok: bool = False) -> None:
        committed.set()
        assert release.wait(timeout=5), "缓存清理阻塞了事件循环"
        original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", slow_cleanup)
    submitting = asyncio.create_task(submit(fixture))
    try:
        assert await asyncio.to_thread(committed.wait, 3)
        submitting.cancel()
        await asyncio.sleep(0.02)
        assert not submitting.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(submitting, 3)
    task = await latest(fixture)
    assert task["status"] == "completed"
    assert len(task["asset_ids"]) == 1
    assert (service.STORAGE_ROOT / task["asset_ids"][0]).read_bytes() == PNG
    assert not image.result_cache(UUID(task["id"])).exists()
    assert len([request for request in fixture.requests if request.method == "POST"]) == 1


@pytest.mark.anyio
async def test_recover_cached_response_and_stale_request(
    fixture: ImageFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = fixture
    owner_id = state.session.scalar(select(User.id))
    assert owner_id is not None
    task = ImageGeneration(
        id=uuid4(),
        owner_id=owner_id,
        project_id=UUID(state.project_id),
        node_id=UUID(state.node_id),
        snapshot={},
        status="processing",
        created_at=datetime.now(UTC) - timedelta(minutes=18),
    )
    state.session.add(task)
    state.session.commit()

    async def stop(_: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await image.recover_images()
    state.session.refresh(task)
    assert task.status == "unknown"
    image.result_cache(task.id).write_text(
        json.dumps([{"b64_json": base64.b64encode(PNG).decode()}])
    )
    task.status = "processing"
    state.session.commit()
    with pytest.raises(asyncio.CancelledError):
        await image.recover_images()
    state.session.refresh(task)
    assert task.status == "completed"
    assert not any(req.method == "POST" for req in state.requests)


@pytest.mark.anyio
async def test_cross_account_and_active_delete(fixture: ImageFixture) -> None:
    state = fixture
    owner_id = state.session.scalar(select(User.id))
    task = ImageGeneration(
        id=uuid4(),
        owner_id=owner_id,
        project_id=UUID(state.project_id),
        node_id=UUID(state.node_id),
        snapshot={},
        status="processing",
    )
    state.session.add(task)
    state.session.commit()
    assert (await state.client.delete(f"projects/{state.project_id}")).status_code == 409
    assert (await submit(state)).status_code == 409
    other = User(id=uuid4(), handle="other-image", display_name="其他用户", role=UserRole.MEMBER)
    state.session.add(other)
    state.session.commit()
    state.app.dependency_overrides[get_current_user] = lambda: other
    assert (
        await state.client.get(f"projects/{state.project_id}/image-generations/{task.id}")
    ).status_code == 404
    assert (
        await state.client.get(
            f"projects/{state.project_id}/image-generations?node_id={state.node_id}"
        )
    ).status_code == 404
    assert (await submit(state)).status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize(
    "url",
    [
        "http://media.example.test/a.png",
        "https://127.0.0.1/a.png",
        "https://[::1]/a.png",
        "https://user:pass@media.example.test/a.png",
    ],
)
async def test_result_url_rejects_private_or_authenticated_addresses(url: str) -> None:
    with pytest.raises(ValueError):
        await image.public_image(url)


@pytest.mark.anyio
async def test_public_download_pins_dns_checks_redirects_and_omits_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """每跳固定公网 IP，SNI/Host 保留真实域名，不传服务商 Bearer。"""
    requests: list[httpx.Request] = []
    private_redirect = False

    async def dns(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        return [(2, 1, 6, "", ("127.0.0.1" if host == "127.0.0.1" else "8.8.8.8", 443))]

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.host == "8.8.8.8"
        assert request.headers.get("authorization") is None
        assert request.extensions["sni_hostname"] == request.headers["host"]
        if request.headers["host"] == "images.example.test":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://127.0.0.1/a.png"
                    if private_redirect
                    else "https://cdn.example.test/a.png"
                },
            )
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=PNG)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    assert await image.public_image("https://images.example.test/result.png") == PNG
    assert len(requests) == 2
    private_redirect = True
    with pytest.raises(ValueError):
        await image.public_image("https://images.example.test/result.png")
