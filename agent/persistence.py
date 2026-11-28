"""Persistence and State Management Engine for Nexus AI Assistant.

Coordinates:
1. LangGraph Thread Checkpointing:
   - PostgreSQL checkpointer (`langgraph-checkpoint-postgres` `PostgresSaver`) when DATABASE_URL is configured
   - Isolated SQLite checkpointer ONLY during pytest unit tests
2. Multi-Store State Synchronization:
   - Chat history, sessions, tasks, memory facts, and traces in PostgreSQL + Redis
   - Redis health check & session bundle export
"""

from __future__ import annotations

import logging
import os
import queue
import sqlite3
import threading
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver

from agent.redis_store import get_redis_client, redis_health_check
from db.models import (
    db_get_session_turns,
    db_list_traces,
    get_db_connection,
    get_postgres_url,
    is_postgres_active,
    list_database_tables,
)

logger = logging.getLogger("nexus.persistence")


class _FastHybridPostgresSaver(BaseCheckpointSaver):
    """Low-latency checkpointer: instant RAM reads/writes with async durable Neon PostgresSaver sync."""

    def __init__(self, pg_saver: Any) -> None:
        self._mem = InMemorySaver()
        super().__init__(serde=self._mem.serde)
        self._pg = pg_saver
        self._hydrated_threads: set[str] = set()
        self._lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue(maxsize=1000)
        self._worker = threading.Thread(target=self._flush_loop, daemon=True, name="nexus-pg-checkpoint-sync")
        self._worker.start()

    def _flush_loop(self) -> None:
        while True:
            item = self._queue.get()
            op = item[0]
            try:
                if op == "put":
                    _, config, checkpoint, metadata, new_versions = item
                    self._pg.put(config, checkpoint, metadata, new_versions)
                    tid = (config.get("configurable") or {}).get("thread_id")
                    if tid:
                        try:
                            get_redis_client().sadd("nexus:pg_threads", tid)
                        except Exception:
                            pass
                elif op == "put_writes":
                    _, config, writes, task_id, task_path = item
                    self._pg.put_writes(config, writes, task_id, task_path)
                elif op == "delete":
                    _, thread_id = item
                    self._pg.delete_thread(thread_id)
                    try:
                        get_redis_client().srem("nexus:pg_threads", thread_id)
                    except Exception:
                        pass
            except Exception as exc:
                logger.debug(f"Background PostgresSaver sync warning ({op}): {exc}")
            finally:
                self._queue.task_done()

    def _ensure_hydrated(self, config: RunnableConfig) -> None:
        tid = (config.get("configurable") or {}).get("thread_id")
        if not tid:
            return
        with self._lock:
            if tid in self._hydrated_threads:
                return
            self._hydrated_threads.add(tid)
        # Skip remote Neon roundtrip if Redis knows this thread has no prior remote checkpoint
        try:
            if not get_redis_client().sismember("nexus:pg_threads", tid):
                return
        except Exception:
            pass
        try:
            ct = self._pg.get_tuple(config)
            if ct is not None:
                self._mem.put(ct.config, ct.checkpoint, ct.metadata, ct.checkpoint.get("channel_versions", {}))
        except Exception as exc:
            logger.debug(f"Could not hydrate thread {tid} from PostgreSQL: {exc}")

    def get_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        self._ensure_hydrated(config)
        return self._mem.get_tuple(config)

    def list(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> Iterator[CheckpointTuple]:
        if config:
            self._ensure_hydrated(config)
        return self._mem.list(config, filter=filter, before=before, limit=limit)

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        tid = (config.get("configurable") or {}).get("thread_id")
        if tid:
            with self._lock:
                self._hydrated_threads.add(tid)
        out_cfg = self._mem.put(config, checkpoint, metadata, new_versions)
        try:
            self._queue.put_nowait(("put", out_cfg, checkpoint, metadata, new_versions))
        except queue.Full:
            pass
        return out_cfg

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        self._mem.put_writes(config, writes, task_id, task_path)
        try:
            self._queue.put_nowait(("put_writes", config, list(writes), task_id, task_path))
        except queue.Full:
            pass

    def delete_thread(self, thread_id: str) -> None:
        with self._lock:
            self._hydrated_threads.discard(thread_id)
        self._mem.delete_thread(thread_id)
        try:
            self._queue.put_nowait(("delete", thread_id))
        except queue.Full:
            pass

    def get_next_version(self, current: Optional[str], channel: Any) -> str:
        return self._mem.get_next_version(current, channel)

    async def aget_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        return self.get_tuple(config)

    async def alist(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ):
        for item in self.list(config, filter=filter, before=before, limit=limit):
            yield item

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return self.put(config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[Tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        self.put_writes(config, writes, task_id, task_path)

CHECKPOINTS_DB_PATH = os.environ.get(
    "NEXUS_TEST_CHECKPOINTS_DB_PATH",
    os.environ.get(
        "CHECKPOINTS_DB_PATH",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "db", "checkpoints.sqlite"),
    ),
)

_GLOBAL_CHECKPOINTER: Optional[BaseCheckpointSaver] = None
_GLOBAL_CHECKPOINTER_KEY: Optional[str] = None
_GLOBAL_CHECKPOINTER_CONN: Optional[Any] = None


def _resolve_checkpoints_db_path(explicit_path: Optional[str] = None) -> str:
    """Resolve isolated test SQLite checkpoints path when running unit tests."""
    if explicit_path:
        return explicit_path
    return (
        os.environ.get("NEXUS_TEST_CHECKPOINTS_DB_PATH")
        or os.environ.get("CHECKPOINTS_DB_PATH")
        or CHECKPOINTS_DB_PATH
    )


def _is_test_checkpoint_allowed() -> bool:
    return bool(
        os.environ.get("NEXUS_TEST_CHECKPOINTS_DB_PATH")
        or os.environ.get("PYTEST_CURRENT_TEST")
    )


def reset_checkpointer() -> None:
    """Close and reset any cached singleton checkpointer connection/pool."""
    global _GLOBAL_CHECKPOINTER, _GLOBAL_CHECKPOINTER_KEY, _GLOBAL_CHECKPOINTER_CONN
    if _GLOBAL_CHECKPOINTER_CONN is not None:
        try:
            _GLOBAL_CHECKPOINTER_CONN.close()
        except Exception:
            pass
    _GLOBAL_CHECKPOINTER = None
    _GLOBAL_CHECKPOINTER_KEY = None
    _GLOBAL_CHECKPOINTER_CONN = None


def get_checkpointer(db_path: Optional[str] = None) -> BaseCheckpointSaver:
    """Get or create persistent LangGraph checkpointer (PostgresSaver in prod, test SQLite in pytest)."""
    global _GLOBAL_CHECKPOINTER, _GLOBAL_CHECKPOINTER_KEY, _GLOBAL_CHECKPOINTER_CONN

    pg_url = get_postgres_url()
    if pg_url and db_path is None:
        if _GLOBAL_CHECKPOINTER is not None and _GLOBAL_CHECKPOINTER_KEY == pg_url:
            return _GLOBAL_CHECKPOINTER
        try:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
            from langgraph.checkpoint.postgres import PostgresSaver

            pool = ConnectionPool(
                conninfo=pg_url,
                min_size=1,
                max_size=8,
                kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
            )
            saver = _FastHybridPostgresSaver(PostgresSaver(pool))
            saver._pg.setup()
            reset_checkpointer()
            _GLOBAL_CHECKPOINTER = saver
            _GLOBAL_CHECKPOINTER_KEY = pg_url
            _GLOBAL_CHECKPOINTER_CONN = pool
            logger.info("Initialized LangGraph hybrid PostgresSaver checkpointer.")
            return saver
        except Exception as exc:
            logger.error(f"Failed to initialize PostgresSaver ({exc}); using InMemorySaver fallback.")
            return InMemorySaver()

    target_path = _resolve_checkpoints_db_path(db_path)
    if (
        _GLOBAL_CHECKPOINTER is not None
        and db_path is None
        and _GLOBAL_CHECKPOINTER_KEY == target_path
    ):
        return _GLOBAL_CHECKPOINTER

    if not _is_test_checkpoint_allowed() and db_path is None:
        logger.warning("DATABASE_URL is not set; using InMemorySaver for checkpointer until PostgreSQL is configured.")
        return InMemorySaver()

    try:
        os.makedirs(os.path.dirname(os.path.abspath(target_path)), exist_ok=True)
        conn = sqlite3.connect(target_path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        saver = SqliteSaver(conn)
        saver.setup()
        if db_path is None:
            reset_checkpointer()
            _GLOBAL_CHECKPOINTER = saver
            _GLOBAL_CHECKPOINTER_KEY = target_path
            _GLOBAL_CHECKPOINTER_CONN = conn
        return saver
    except Exception as exc:
        logger.warning(f"Failed to initialize checkpointer at {target_path} ({exc}); falling back to InMemorySaver")
        return InMemorySaver()


def get_checkpoint_state(thread_id: str, graph_instance: Any = None) -> Dict[str, Any]:
    """Inspect state of a LangGraph thread checkpoint."""
    if graph_instance is None:
        from agent.lc_agent import graph
        graph_instance = graph

    cfg = {"configurable": {"thread_id": thread_id}}
    try:
        state = graph_instance.get_state(cfg)
        interrupts = []
        if state and state.tasks:
            for t in state.tasks:
                if t.interrupts:
                    for intr in t.interrupts:
                        interrupts.append(intr.value if hasattr(intr, "value") else str(intr))

        msg_count = len(state.values.get("messages", [])) if state and state.values else 0
        return {
            "thread_id": thread_id,
            "exists": bool(state and state.values),
            "message_count": msg_count,
            "next": list(state.next) if state and state.next else [],
            "has_interrupt": len(interrupts) > 0,
            "interrupts": interrupts,
            "status": "pending_approval" if interrupts else ("active" if state and state.next else "idle"),
        }
    except Exception as exc:
        logger.error(f"Error fetching checkpoint state for {thread_id}: {exc}")
        return {
            "thread_id": thread_id,
            "exists": False,
            "error": str(exc),
            "has_interrupt": False,
            "status": "error",
        }


def list_saved_threads(limit: int = 50) -> List[Dict[str, Any]]:
    """Query thread IDs stored in PostgreSQL (or test SQLite) checkpoints table."""
    pg_url = get_postgres_url()
    if pg_url:
        try:
            with get_db_connection() as conn:
                cur = conn.execute(
                    "SELECT DISTINCT ON (thread_id) thread_id, checkpoint_id, checkpoint_ns "
                    "FROM checkpoints ORDER BY thread_id, checkpoint_id DESC LIMIT ?",
                    (limit,),
                )
                return [
                    {
                        "thread_id": r["thread_id"],
                        "latest_checkpoint_id": r["checkpoint_id"],
                        "namespace": r["checkpoint_ns"],
                    }
                    for r in cur.fetchall()
                ]
        except Exception as exc:
            logger.debug(f"Could not query PostgreSQL checkpoints table: {exc}")
            return []

    target_path = _resolve_checkpoints_db_path()
    if not os.path.exists(target_path):
        return []

    conn = None
    try:
        conn = sqlite3.connect(target_path, check_same_thread=False)
        cur = conn.cursor()
        cur.execute(
            "SELECT thread_id, checkpoint_id, checkpoint_ns FROM checkpoints "
            "GROUP BY thread_id ORDER BY rowid DESC LIMIT ?",
            (limit,),
        )
        rows = cur.fetchall()
        return [
            {
                "thread_id": r[0],
                "latest_checkpoint_id": r[1],
                "namespace": r[2],
            }
            for r in rows
        ]
    except Exception as exc:
        logger.debug(f"Could not query checkpoints table directly: {exc}")
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def delete_thread_checkpoint(thread_id: str) -> bool:
    """Delete checkpoint records for a specific thread."""
    pg_url = get_postgres_url()
    if pg_url:
        try:
            with get_db_connection() as conn:
                conn.execute("DELETE FROM checkpoints WHERE thread_id = ?", (thread_id,))
                conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id = ?", (thread_id,))
                conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = ?", (thread_id,))
                conn.commit()
            return True
        except Exception as exc:
            logger.error(f"Error deleting PostgreSQL checkpoint for {thread_id}: {exc}")
            return False

    target_path = _resolve_checkpoints_db_path()
    if not os.path.exists(target_path):
        return False

    conn = None
    try:
        conn = sqlite3.connect(target_path, check_same_thread=False)
        conn.execute("DELETE FROM checkpoints WHERE thread_id = ?", (thread_id,))
        conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id = ?", (thread_id,))
        conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = ?", (thread_id,))
        conn.commit()
        return True
    except Exception as exc:
        logger.error(f"Error deleting checkpoint for {thread_id}: {exc}")
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def export_session_bundle(session_id: str, user_id: str = "guest") -> Dict[str, Any]:
    """Export complete persistent session state (chat turns, traces, checkpoint status)."""
    turns = db_get_session_turns(user_id=user_id, session_id=session_id)
    traces = db_list_traces(limit=25, session_id=session_id)
    ckpt = get_checkpoint_state(thread_id=session_id)

    return {
        "session_id": session_id,
        "user_id": user_id,
        "turns": turns,
        "traces": traces,
        "checkpoint": ckpt,
        "turn_count": len(turns),
        "trace_count": len(traces),
    }


def health_check_persistence() -> Dict[str, Any]:
    """Validate persistence layers: PostgreSQL/test DB, Redis, and LangGraph checkpointer."""
    db_ok = False
    wal_mode = False
    pg_active = is_postgres_active()
    counts: Dict[str, int] = {}

    try:
        with get_db_connection() as conn:
            if pg_active:
                conn.execute("SELECT 1").fetchone()
                wal_mode = True
            else:
                mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
                wal_mode = bool(mode_row and str(mode_row[0]).lower() == "wal")
            tables = set(list_database_tables())
            for table in ["tasks", "memory_facts", "chat_history", "execution_traces", "users"]:
                if table in tables:
                    cur = conn.execute(f"SELECT COUNT(*) FROM {table}")
                    counts[table] = cur.fetchone()[0]
                else:
                    counts[table] = 0
        db_ok = True
    except Exception as e:
        logger.error(f"Database health check error: {e}")

    ckpt_ok = False
    ckpt_backend = "none"
    try:
        saver = get_checkpointer()
        ckpt_ok = saver is not None
        ckpt_backend = type(saver).__name__
    except Exception as e:
        logger.error(f"Checkpointer health check error: {e}")

    redis_status = redis_health_check()

    return {
        "database_connected": db_ok,
        "database_backend": "postgresql" if pg_active else "test_sqlite",
        "wal_mode_active": wal_mode,
        "redis_connected": bool(redis_status.get("connected")),
        "redis_backend": redis_status.get("backend"),
        "checkpointer_connected": ckpt_ok,
        "checkpointer_backend": ckpt_backend,
        "record_counts": counts,
        "status": "healthy" if db_ok and ckpt_ok and redis_status.get("connected") else "degraded",
    }
