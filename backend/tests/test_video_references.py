"""验证视频标签与真实参考请求的一致性，不访问上游生成服务。"""

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from genesis_api.core.config import Settings
from genesis_api.database.base import Base
from genesis_api.identity.models import User
from genesis_api.media import image, service, video
from genesis_api.media.models import (
    ImageGeneration,
    MediaAsset,
    MediaProject,
    ProjectAsset,
    VideoGeneration,
)
from genesis_api.media.schemas import CanvasDocument, CanvasEdge, CanvasNode, GenerationSettings


@pytest.fixture
def references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Session, CanvasDocument, VideoGeneration, Settings]]:
    """构造同一作品中的两段视频及其直接连线。"""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(service, "STORAGE_ROOT", tmp_path)
    with Session(engine) as session:
        owner = User(handle="video-mentions", display_name="合成账户")
        session.add(owner)
        session.flush()
        project = MediaProject(owner_id=owner.id, name="引用验收")
        session.add(project)
        session.flush()
        sources = []
        for index in range(2):
            asset = MediaAsset(
                owner_id=owner.id,
                name=f"参考视频{index + 1}",
                kind="video",
                mime_type="video/mp4",
                size=9,
            )
            session.add(asset)
            session.flush()
            session.add(ProjectAsset(project_id=project.id, asset_id=asset.id))
            (tmp_path / str(asset.id)).write_bytes(b"synthetic")
            sources.append(
                CanvasNode(
                    id=uuid4(),
                    type="video_asset",
                    asset_id=asset.id,
                    x=0,
                    y=index * 300,
                    width=360,
                    height=240,
                )
            )
        session.commit()
        target = CanvasNode(
            id=uuid4(),
            type="video",
            x=500,
            y=0,
            width=600,
            height=378,
            text=f"参考@[视频](ref:{sources[1].id})，延续@[视频](ref:{sources[0].id})。",
            generation=GenerationSettings(model="synthetic", mode="reference"),
        )
        document = CanvasDocument(
            nodes=[*sources, target],
            edges=[CanvasEdge(id=uuid4(), source=node.id, target=target.id) for node in sources],
        )
        task = VideoGeneration(
            id=uuid4(), owner_id=owner.id, project_id=project.id, node_id=target.id, snapshot={}
        )
        yield session, document, task, Settings(video_public_base_url="https://media.example.test")
    engine.dispose()


def test_video_mentions_follow_submitted_order_and_preserve_canvas(
    references: tuple[Session, CanvasDocument, VideoGeneration, Settings],
) -> None:
    """编号按视频实际提交顺序，复制来源复用编号且不重复传文件。"""
    session, document, task, settings = references
    first, second, target = document.nodes
    alias = first.model_copy(update={"id": uuid4()})
    document.nodes.append(alias)
    document.edges.append(CanvasEdge(id=uuid4(), source=alias.id, target=target.id))
    target.text += f"再看@[视频](ref:{alias.id})。"
    original = target.text
    payload = video.build_payload(task, document, session, settings)
    assert str(payload["prompt"]).endswith("参考视频2，延续视频1。再看视频1。")
    urls = payload["reference_videos"]
    assert isinstance(urls, list) and len(urls) == 2
    assert str(first.asset_id) in urls[0] and str(second.asset_id) in urls[1]
    assert task.reference_ids == [str(first.asset_id), str(second.asset_id)]
    assert "ref:" not in str(payload["prompt"])
    assert target.text == original
    # 老画布没有标签时仍按既有连线提交参考。
    target.text = "保持既有运镜"
    assert video.build_payload(task, document, session, settings)["prompt"] == target.text


def test_single_video_uses_existing_singular_payload(
    references: tuple[Session, CanvasDocument, VideoGeneration, Settings],
) -> None:
    session, document, task, settings = references
    source, _, target = document.nodes
    document.edges = document.edges[:1]
    target.text = f"参考@[视频](ref:{source.id})"
    payload = video.build_payload(task, document, session, settings)
    assert isinstance(payload["reference_video"], str)
    assert "reference_videos" not in payload
    assert str(payload["prompt"]).endswith("参考视频1")


@pytest.mark.parametrize(
    "failure", ["disconnected", "pending", "wrong_type", "invalid", "file", "first_last"]
)
def test_invalid_video_reference_blocks_submission(
    references: tuple[Session, CanvasDocument, VideoGeneration, Settings], failure: str
) -> None:
    session, document, task, settings = references
    source, _, target = document.nodes
    target.text = f"参考@[视频](ref:{source.id})"
    if failure == "disconnected":
        document.edges = []
    elif failure == "pending":
        source.asset_id = None
    elif failure == "wrong_type":
        source.type = "image"
        asset = session.get(MediaAsset, source.asset_id)
        assert asset is not None
        asset.kind = "image"
        session.flush()
    elif failure == "invalid":
        target.text = "参考@[视频](ref:not-a-uuid)"
    elif failure == "file":
        (service.STORAGE_ROOT / str(source.asset_id)).unlink()
    else:
        target.generation.mode = "first_last"
    with pytest.raises(HTTPException) as caught:
        video.build_payload(task, document, session, settings)
    assert caught.value.status_code == 422


def test_image_generation_rejects_pasted_video_token(
    references: tuple[Session, CanvasDocument, VideoGeneration, Settings],
) -> None:
    session, document, task, _ = references
    document.nodes[2].type = "image_generation"
    with pytest.raises(HTTPException, match="生图暂不支持视频引用"):
        image.prepare(ImageGeneration(node_id=task.node_id), document, session)
