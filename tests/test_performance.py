import asyncio
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.session import create_database_engine
from app.models import Comment, Task, Workspace
from app.models.enums import WorkspaceRole
from app.repositories.comment import CommentRepository
from app.repositories.task import TaskRepository
from app.repositories.user import UserRepository
from app.repositories.workspace import WorkspaceRepository
from app.schemas.comment import CommentQuery
from app.schemas.task import TaskQuery


def test_pagination_skips_count_query_on_partial_pages(database_url: str) -> None:
    async def check() -> None:
        engine = create_database_engine(database_url)
        executed_sql: list[str] = []

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def record_sql(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _params: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            executed_sql.append(statement)

        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory.begin() as session:
                session.add_all(
                    [
                        Task(project_id=1, title=f"Task {i}", created_by=1)
                        for i in range(1, 4)
                    ]
                )
                await session.flush()

                task_repo = TaskRepository(session)
                comment_repo = CommentRepository(session)
                workspace_repo = WorkspaceRepository(session)

                # Page 1 with limit 10 has 3 items (< limit) -> 1 SELECT, no COUNT(*)
                executed_sql.clear()
                items, total = await task_repo.search(
                    TaskQuery(page=1, limit=10), user_id=1
                )
                assert len(items) == 3
                assert total == 3
                assert len(executed_sql) == 1
                assert "count(" not in executed_sql[0].lower()

                # Page 2 with limit 2 returns 1 item (< limit) -> skips COUNT(*)
                executed_sql.clear()
                items_p2, total_p2 = await task_repo.search(
                    TaskQuery(page=2, limit=2), user_id=1
                )
                assert len(items_p2) == 1
                assert total_p2 == 3
                assert len(executed_sql) == 1

                # Page 1 with limit 2 returns full page (2 == limit) -> runs COUNT(*)
                executed_sql.clear()
                items_full, total_full = await task_repo.search(
                    TaskQuery(page=1, limit=2), user_id=1
                )
                assert len(items_full) == 2
                assert total_full == 3
                assert len(executed_sql) == 2

                # Empty page > 1 must still query COUNT(*) to report real total
                executed_sql.clear()
                items_empty, total_empty = await task_repo.search(
                    TaskQuery(page=4, limit=2), user_id=1
                )
                assert items_empty == []
                assert total_empty == 3
                assert len(executed_sql) == 2

                # CommentRepository and WorkspaceRepository also skip COUNT(*)
                task_id = items[0].id
                session.add(Comment(task_id=task_id, author_id=1, content="Ping"))
                await session.flush()

                executed_sql.clear()
                comments, c_total = await comment_repo.list_by_task(
                    task_id, CommentQuery(page=1, limit=10)
                )
                assert len(comments) == 1
                assert c_total == 1
                assert len(executed_sql) == 1

                executed_sql.clear()
                workspaces, w_total = await workspace_repo.search_for_user(
                    user_id=1, page=1, limit=10
                )
                assert len(workspaces) == 1
                assert w_total == 1
                assert len(executed_sql) == 1
        finally:
            await engine.dispose()

    asyncio.run(check())


def test_get_effective_role_executes_single_query(database_url: str) -> None:
    async def check() -> None:
        engine = create_database_engine(database_url)
        executed_sql: list[str] = []

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def record_sql(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _params: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            executed_sql.append(statement)

        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory.begin() as session:
                owner_only_ws = Workspace(name="Direct Owner", owner_id=1)
                session.add(owner_only_ws)
                await session.flush()

                repo = WorkspaceRepository(session)
                user_repo = UserRepository(session)

                for uid, ws_id, expected in (
                    (1, 1, WorkspaceRole.OWNER),
                    (1, owner_only_ws.id, WorkspaceRole.OWNER),
                    (2, 1, None),
                    (1, 99999, None),
                ):
                    executed_sql.clear()
                    role = await repo.get_effective_role(ws_id, uid)
                    assert role == expected
                    assert len(executed_sql) == 1

                # Passing known owner_id avoids extra query for owner and skips join
                executed_sql.clear()
                assert (
                    await repo.get_effective_role(1, 1, owner_id=1)
                    == WorkspaceRole.OWNER
                )
                assert len(executed_sql) == 0

                executed_sql.clear()
                assert await repo.get_effective_role(1, 2, owner_id=1) is None
                assert len(executed_sql) == 1
                assert "workspaces" not in executed_sql[0].lower()

                executed_sql.clear()
                assert await user_repo.exists(1) is True
                assert len(executed_sql) == 1
                assert await user_repo.exists(99999) is False
        finally:
            await engine.dispose()

    asyncio.run(check())
