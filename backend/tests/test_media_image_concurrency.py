"""使用现有 PostgreSQL 的临时 schema 验证图片保存行锁，不接触业务数据。"""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from genesis_api.database.base import Base
from genesis_api.database.session import engine
from genesis_api.identity.models import User, UserRole
from genesis_api.media import image, service
from genesis_api.media.models import ImageGeneration, MediaAsset, MediaProject, ProjectAsset


@pytest.mark.anyio
async def test_concurrent_image_saves_keep_single_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """保存线程下载期间仍持有行锁，第二次保存跳过且不重复下载或入库。"""
    if engine.dialect.name != "postgresql":
        pytest.skip("此保存竞争测试要求现有 PostgreSQL 服务")
    schema = "image_save_test_" + uuid4().hex
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    isolated = engine.execution_options(schema_translate_map={None: schema})
    factory = sessionmaker(isolated, expire_on_commit=False)
    downloading, release = asyncio.Event(), asyncio.Event()
    downloads: list[str] = []
    task_id = uuid4()
    saving: asyncio.Task[None] | None = None

    async def download(url: str) -> bytes:
        downloads.append(url)
        downloading.set()
        await release.wait()
        return b"\x89PNG\r\n\x1a\nsynthetic-image"

    try:
        Base.metadata.create_all(isolated)
        with factory() as session:
            owner = User(handle="image-save-owner", display_name="合成用户", role=UserRole.OWNER)
            session.add(owner)
            session.flush()
            project = MediaProject(owner_id=owner.id, name="并发保存")
            session.add(project)
            session.flush()
            session.add(
                ImageGeneration(
                    id=task_id,
                    owner_id=owner.id,
                    project_id=project.id,
                    node_id=uuid4(),
                    snapshot={},
                    status="downloading",
                )
            )
            session.commit()
        monkeypatch.setattr(image, "SessionLocal", factory)
        monkeypatch.setattr(service, "STORAGE_ROOT", tmp_path)
        monkeypatch.setattr(image, "public_image", download)
        image.result_cache(task_id).write_text(
            json.dumps([{"url": "https://images.example.test/result.png"}]), encoding="utf-8"
        )
        saving = asyncio.create_task(image.save_task(task_id))
        await asyncio.wait_for(downloading.wait(), 5)
        await asyncio.wait_for(image.save_task(task_id), 3)
        assert not saving.done() and len(downloads) == 1
        release.set()
        await asyncio.wait_for(saving, 5)
        # 完成后的重复保存也不读取已删除的缓存或创建新素材。
        await image.save_task(task_id)
        with factory() as session:
            task = session.get(ImageGeneration, task_id)
            assert task is not None and task.status == "completed"
            assets = session.scalars(select(MediaAsset)).all()
            links = session.scalars(select(ProjectAsset)).all()
            assert len(assets) == len(links) == len(task.asset_ids) == 1
            assert task.asset_ids == [str(assets[0].id)]
            assert (tmp_path / task.asset_ids[0]).is_file()
        assert not image.result_cache(task_id).exists()
        assert len(downloads) == 1
    finally:
        release.set()
        if saving is not None and not saving.done():
            saving.cancel()
            await asyncio.gather(saving, return_exceptions=True)
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
