"""执行期间的后台心跳：保持 MySQL 租约，不代替 Celery ack。"""

from __future__ import annotations

import logging
import threading
from types import TracebackType
from typing import Literal

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.config import get_settings
from app.repositories.errors import LeaseLostError
from app.repositories.jobs import renew_chunk
from app.repositories.tasks import renew

logger = logging.getLogger(__name__)


class LeaseHeartbeat:
    """在独立线程中使用独立 Session 续租。"""

    def __init__(
        self,
        engine: Engine,
        *,
        kind: Literal["task", "chunk"],
        work_id: int,
        lease_token: str,
        run_epoch: int,
        interval_seconds: float | None = None,
    ) -> None:
        self._engine = engine
        self._kind = kind
        self._work_id = work_id
        self._lease_token = lease_token
        self._run_epoch = run_epoch
        if interval_seconds is None:
            interval_seconds = max(0.05, get_settings().lease_seconds / 3)
        self._interval = interval_seconds
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=f"lease-heartbeat-{kind}-{work_id}",
            daemon=True,
        )

    @property
    def lost(self) -> bool:
        return self._lost.is_set()

    def __enter__(self) -> LeaseHeartbeat:
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._stop.set()
        self._thread.join(timeout=self._interval * 2 + 1)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                with Session(self._engine) as session:
                    if self._kind == "task":
                        renew(
                            session,
                            self._work_id,
                            self._lease_token,
                            self._run_epoch,
                        )
                    else:
                        renew_chunk(
                            session,
                            self._work_id,
                            self._lease_token,
                            self._run_epoch,
                        )
                    session.commit()
            except LeaseLostError:
                self._lost.set()
                return
            except Exception:
                logger.exception(
                    "lease heartbeat failed",
                    extra={
                        "work_kind": self._kind,
                        "work_id": self._work_id,
                        "run_epoch": self._run_epoch,
                    },
                )
