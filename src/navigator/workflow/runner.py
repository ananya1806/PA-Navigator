"""Run or resume one case's graph, durably and one-at-a-time.

- One active run per case: a session-level `pg_try_advisory_lock` on a dedicated connection. A second
  worker that gets the same case backs off (CaseBusy -> outbox retry) instead of running it twice.
- Durable: LangGraph's PostgresSaver checkpoints after every node, keyed by thread_id = case id. If a
  worker dies mid-node, the next run resumes from the last completed node (the half-done node
  re-runs, which is safe because nodes are idempotent). We run with durability="sync": LangGraph's
  default writes checkpoints asynchronously while the next node starts, and the worker-kill test
  showed a hard kill can lose that write (the run then restarted from START; idempotent nodes made
  it correct, but it is not the resume we promise).
- `graph_version` is pinned on the case the first time it runs. A case started on another version is
  not resumed on this one (node names may have changed); it is escalated for an explicit migration.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from sqlalchemy import text

from navigator.errors import CaseBusy
from navigator.workflow import nodes as n
from navigator.workflow.graph import GRAPH_VERSION, build_graph

log = logging.getLogger(__name__)


def psycopg_url(sqlalchemy_url: str) -> str:
    return sqlalchemy_url.replace("postgresql+psycopg://", "postgresql://", 1)


class CaseRunner:
    def __init__(self, deps: n.Deps, database_url: str) -> None:
        self.deps = deps
        self.pool = ConnectionPool(psycopg_url(database_url), min_size=1, max_size=4, open=True,
                                   kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
        self.saver = PostgresSaver(self.pool)  # type: ignore[arg-type]
        self.saver.setup()
        self.graph = build_graph(deps, self.saver)

    def close(self) -> None:
        self.pool.close()

    def run(self, case_id: uuid.UUID, reason: str = "run") -> dict[str, Any]:
        engine = self.deps.factory.kw["bind"]
        with engine.connect() as lock_conn:
            got = lock_conn.execute(text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))"),
                                    {"k": f"case:{case_id}"}).scalar()
            lock_conn.commit()
            if not got:
                raise CaseBusy(f"case {case_id} is being run by another worker", retry_after_seconds=2)
            try:
                return self._run_locked(case_id, reason)
            finally:
                lock_conn.execute(text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"), {"k": f"case:{case_id}"})
                lock_conn.commit()

    def _pin_version(self, case_id: uuid.UUID) -> bool:
        with self.deps.factory() as s, s.begin():
            pinned = s.execute(text("UPDATE cases SET graph_version = COALESCE(graph_version, :v) WHERE id = :id "
                                    "RETURNING graph_version"), {"v": GRAPH_VERSION, "id": case_id}).scalar()
        return pinned == GRAPH_VERSION

    def _run_locked(self, case_id: uuid.UUID, reason: str) -> dict[str, Any]:
        if not self._pin_version(case_id):
            n.escalate(self.deps.factory, case_id,
                       f"case runs on another graph version; this worker is {GRAPH_VERSION}")
            return {"outcome": "version_mismatch"}
        config: Any = {"configurable": {"thread_id": str(case_id)}, "recursion_limit": 60}
        snapshot = self.graph.get_state(config)
        if snapshot.next:
            waiting = any(t.interrupts for t in snapshot.tasks)
            log.info("case %s: %s from checkpoint at %s", case_id, "resuming wait" if waiting else "recovering",
                     snapshot.next)
            self.graph.invoke(Command(resume=reason) if waiting else None, config, durability="sync")
        else:
            self.graph.invoke({"case_id": str(case_id)}, config, durability="sync")
        after = self.graph.get_state(config)
        waits = [i.value for t in after.tasks for i in t.interrupts]
        return {"outcome": "waiting" if waits else "finished", "waiting_for": waits,
                "status": n.status_of(self.deps.factory, case_id)}
