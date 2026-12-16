"""sync_jobs / sync_job_chunks 的模型与仓储测试。

覆盖：分片计算、参数校验、排序、唯一约束、级联删除、
外键 RESTRICT / SET NULL、状态 CHECK。
"""

from __future__ import annotations

from collections.abc import Iterator
from uuid import uuid4

import pytest
from app.enums import ChunkStatus, JobStatus
from app.models import Base, Shop, ShopTaskQueue
from app.models.job import SyncJob, SyncJobChunk
from app.repositories.jobs import create_job, get_job, list_chunks
from app.repositories.tasks import enqueue
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def schema(engine: Engine) -> Iterator[None]:
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


def _make_shop(engine: Engine) -> int:
    with Session(engine) as session:
        shop = Shop(platform="shopline", domain=f"j-{uuid4().hex[:10]}.com")
        session.add(shop)
        session.commit()
        return shop.id


def test_create_job_computes_chunks(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    with Session(engine) as session:
        job = create_job(
            session,
            shop_id,
            job_type="inventory_sync",
            total_items=4500,
            chunk_size=2000,
            payload={"source": "shopify"},
        )
        session.commit()

        assert job.id is not None
        assert job.status == JobStatus.RUNNING
        assert job.total_chunks == 3
        assert job.finished_chunks == 0

        chunks = list_chunks(session, job.id)
        assert [chunk.idx for chunk in chunks] == [0, 1, 2]
        assert [chunk.payload["offset"] for chunk in chunks] == [0, 2000, 4000]
        assert all(chunk.status == ChunkStatus.PENDING for chunk in chunks)


def test_create_job_rejects_invalid_args(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    with Session(engine) as session:
        with pytest.raises(ValueError):
            create_job(session, shop_id, job_type="x", total_items=0, chunk_size=100)
        with pytest.raises(ValueError):
            create_job(session, shop_id, job_type="x", total_items=100, chunk_size=0)


def test_get_job(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    with Session(engine) as session:
        job = create_job(session, shop_id, job_type="inventory_sync", total_items=10, chunk_size=5)
        session.commit()

        assert get_job(session, job.id) is not None
        assert get_job(session, job.id + 999999) is None


def test_duplicate_chunk_index_rejected(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    with Session(engine) as session:
        job = create_job(session, shop_id, job_type="inventory_sync", total_items=10, chunk_size=5)
        session.commit()
        job_id = job.id

    with Session(engine) as session:
        session.add(SyncJobChunk(job_id=job_id, idx=0))
        with pytest.raises(IntegrityError):
            session.flush()


def test_delete_job_cascades_chunks(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    with Session(engine) as session:
        job = create_job(session, shop_id, job_type="inventory_sync", total_items=10, chunk_size=2)
        session.commit()
        job_id = job.id

    with Session(engine) as session:
        session.delete(session.get(SyncJob, job_id))
        session.commit()

        remaining = session.scalar(
            select(func.count()).select_from(SyncJobChunk).where(SyncJobChunk.job_id == job_id)
        )
        assert remaining == 0


def test_delete_shop_with_job_rejected(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    with Session(engine) as session:
        create_job(session, shop_id, job_type="inventory_sync", total_items=10, chunk_size=5)
        session.commit()

    with Session(engine) as session, pytest.raises(IntegrityError):
        session.delete(session.get(Shop, shop_id))
        session.flush()


def test_delete_queue_task_sets_job_queue_id_null(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    with Session(engine) as session:
        task = enqueue(session, shop_id, "sync_inventory")
        session.flush()
        job = create_job(
            session,
            shop_id,
            job_type="inventory_sync",
            total_items=10,
            chunk_size=5,
            queue_id=task.id,
        )
        session.commit()
        job_id = job.id
        task_id = task.id

    with Session(engine) as session:
        session.delete(session.get(ShopTaskQueue, task_id))
        session.commit()

    with Session(engine) as session:
        assert get_job(session, job_id).queue_id is None


def test_invalid_job_status_rejected(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    with Session(engine) as session, pytest.raises(DBAPIError) as excinfo:
        session.add(
            SyncJob(
                shop_id=shop_id,
                job_type="x",
                status="BOGUS",
                total_chunks=1,
            )
        )
        session.flush()

    assert "ck_sync_jobs_status" in str(excinfo.value)


def test_invalid_chunk_status_rejected(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    with Session(engine) as session:
        job = create_job(session, shop_id, job_type="inventory_sync", total_items=10, chunk_size=5)
        session.commit()
        job_id = job.id

    with Session(engine) as session, pytest.raises(DBAPIError) as excinfo:
        session.add(SyncJobChunk(job_id=job_id, idx=99, status="BOGUS"))
        session.flush()

    assert "ck_sync_job_chunks_status" in str(excinfo.value)
